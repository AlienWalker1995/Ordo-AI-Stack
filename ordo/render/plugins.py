"""Plugin registry — plugins declare their hardware needs + config fragment (data, not code).

The renderer reads manifests and composes enabled plugins into the rendered config. A plugin
is enabled only if it's requested (auto/explicit), its hardware requirements are met, the site
keys it requires are set, AND its declared dependencies are also enabled. Media plugins
self-declare NVIDIA-only.
"""
from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import yaml

from . import backup_policy, operator_mounts
from .bind_configs import parse_config_mounts
from .buildspec import BuildSpec
from .compose import MODEL_GATEWAY_RESERVED_SECRET_NAMES
from .engines import Serves
from .gpu import GpuArbitration
from .hardware import HardwareProfile
from .secret_files import SecretFileRef, parse_secret_files

# The only address a local port binds to. Not manifest-configurable: a manifest names a port, and
# the renderer decides the address, so no manifest can publish a UI past this machine.
LOOPBACK = "127.0.0.1"


@dataclasses.dataclass(frozen=True)
class LocalPort:
    """A UI's host port for local access when the edge is off (`local_port: {host, container}`).

    Rendered as `127.0.0.1:<host>:<container>`, and only while the edge plugin is disabled: with
    the edge on, Caddy is the one front door and this port stays closed."""
    host: int
    container: int

    @classmethod
    def from_manifest(cls, raw: Any, where: str) -> LocalPort | None:
        if raw is None:
            return None
        if not isinstance(raw, dict) or set(raw) != {"host", "container"}:
            raise ValueError(f"{where}: local_port must be a mapping with exactly `host` and `container` "
                             f"port numbers (got {raw!r})")
        ports = {}
        for half in ("host", "container"):
            value = raw[half]
            if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 65536:
                raise ValueError(f"{where}: local_port.{half} must be a port number 1-65535 (got {value!r})")
            ports[half] = value
        return cls(host=ports["host"], container=ports["container"])

    def publish(self) -> str:
        return f"{LOOPBACK}:{self.host}:{self.container}"


def _port_number(value: Any, where: str, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 65536:
        raise ValueError(f"{where}: {field} must be a port number 1-65535 (got {value!r})")
    return value


@dataclasses.dataclass(frozen=True)
class EdgeSite:
    """A UI's own SSO-gated edge port (`edge_site: {port, upstream}`), declared once by the service
    that owns the UI.

    This is the ONE place the port is written down. The render publishes it on the edge listener
    while the owner is enabled, derives the URLs that point at it (LANGFUSE_PUBLIC_URL,
    PROXY_BASE_URL) and the dashboard card's `sso_port` from it, and the tests hold the Caddyfile
    site (`:<port>` proxying `upstream`) and the tailnet sidecar serve assets to it."""
    port: int
    upstream: str  # host:port the Caddyfile site proxies to

    @classmethod
    def from_manifest(cls, raw: Any, where: str) -> EdgeSite | None:
        if raw is None:
            return None
        if not isinstance(raw, dict) or set(raw) != {"port", "upstream"}:
            raise ValueError(f"{where}: edge_site must be a mapping with exactly `port` and `upstream` "
                             f"(got {raw!r})")
        port = _port_number(raw["port"], where, "edge_site.port")
        upstream = str(raw["upstream"] or "")
        host, _, upstream_port = upstream.rpartition(":")
        if not host or not upstream_port.isdigit():
            raise ValueError(f"{where}: edge_site.upstream must be `host:port` (got {upstream!r})")
        return cls(port=port, upstream=upstream)


@dataclasses.dataclass(frozen=True)
class EdgeListener:
    """The service every edge port is published on (`edge_listener: {bind, ports}`): the edge
    plugin's Caddy. `ports` are its own (the :443 front door); the render adds each enabled UI's
    `edge_site.port`, all on `bind`, so no UI port is listed here."""
    bind: str
    ports: tuple[int, ...]

    @classmethod
    def from_manifest(cls, raw: Any, where: str) -> EdgeListener | None:
        if raw is None:
            return None
        if not isinstance(raw, dict) or set(raw) != {"bind", "ports"}:
            raise ValueError(f"{where}: edge_listener must be a mapping with exactly `bind` and `ports` "
                             f"(got {raw!r})")
        bind = str(raw["bind"] or "")
        if not bind:
            raise ValueError(f"{where}: edge_listener.bind must name the host address to publish on")
        ports = tuple(_port_number(p, where, "edge_listener.ports[]") for p in (raw["ports"] or []))
        return cls(bind=bind, ports=ports)

    def publish(self, ui_ports: list[int]) -> list[str]:
        """Compose `ports:` for the listener: its own ports first, then each UI port, ascending."""
        return [f"{self.bind}:{port}:{port}" for port in [*self.ports, *sorted(ui_ports)]]


@dataclasses.dataclass(frozen=True)
class PluginService:
    """One compose service a kind=service plugin declares — data, not code. compose.py
    renders these directly instead of hardcoding per-plugin if-blocks."""
    name: str
    image: str
    gpu: bool = False               # request a GPU reservation for this service
    gpu_pin: str = ""               # ""|"secondary": pin to a specific card via CUDA_VISIBLE_DEVICES
    # How this service's GPU use is ARBITRATED (resident/lease/gated/exempt + its runtime VRAM
    # footprint and which card it contends for). `gpu`/`gpu_pin` above are compose WIRING — they
    # say the container gets a device; this says what the scheduler must do about it. REQUIRED
    # for any service that renders a GPU reservation (enforced by
    # tests/substrate/test_gpu_arbitration.py), so a new GPU service cannot ship unarbitrated.
    # See ordo/render/gpu.py.
    gpu_arbitration: GpuArbitration | None = None
    env: dict[str, str] = dataclasses.field(default_factory=dict)
    command: list[str] = dataclasses.field(default_factory=list)
    volumes: list[str] = dataclasses.field(default_factory=list)
    # Storage the operator owns, named by a `site:` key and mounted at a container path: a host
    # folder or a Docker volume the operator created (ordo/render/operator_mounts.py). The render
    # adds the resolved mounts to `volumes`.
    operator_mounts: tuple[operator_mounts.OperatorMount, ...] = ()
    # The container paths of the read-only checkout binds this service reads as config at start.
    # Each is labelled with its content digest, so an edit to the file recreates the service
    # (ordo/render/bind_configs.py). A bind it re-reads live (watched docs, a cert it re-reads on
    # every scrape) is not listed.
    config_mounts: tuple[str, ...] = ()
    healthcheck: dict[str, Any] = dataclasses.field(default_factory=dict)
    # Start-order peers. A LIST is plain ordering (compose's short form). A MAPPING
    # {peer: condition} renders the long form, so a service can wait for a peer to be READY
    # (`service_healthy`) rather than merely created - the shape agent.yaml already uses, and what
    # an application service needs when its datastores must finish migrating/starting first.
    depends_on: list[str] | dict[str, str] = dataclasses.field(default_factory=list)
    # The secret NAMES this service reads. Each renders as `KEY: ${KEY}` in its environment, and
    # compose interpolates the value from `--env-file secrets.env`, so a service holds only the
    # secrets it needs. Secret VALUES never live in the rendered config, only the reference.
    secrets: tuple[str, ...] = ()
    # The secret NAMES this service reads from a FILE instead (ordo/render/secret_files.py): each is
    # mounted read-only at /run/secrets/<key lowercased> and only its path is in the environment
    # (`<KEY>_FILE`, or the `env:` the image reads). Preferred wherever the software supports it.
    secret_files: tuple[SecretFileRef, ...] = ()
    # The DERIVED config NAMES (keys of the rendered out/.env) this service reads at runtime. Each
    # renders as `KEY: ${KEY?...}` and compose interpolates the value from `--env-file .env`. No
    # service loads the whole .env (no env_file), so a render that changes one derived key changes
    # the config of exactly the services that declare it, and nothing else is recreated.
    derived_env: tuple[str, ...] = ()
    # This service is the edge listener, the ONLY service that publishes non-loopback host ports:
    # the render publishes its own front-door ports plus every enabled UI's `edge_site.port` on it
    # (see EdgeListener). Opt-in behind the plugin's profile. None -> an ordinary service, which
    # publishes nothing (isolation) beyond an optional loopback `local_port`.
    edge_listener: EdgeListener | None = None
    # Loopback host port for a UI while the edge is off (see LocalPort). None -> no local access.
    local_port: LocalPort | None = None
    # /dev/shm size (compose `shm_size`, e.g. "1gb"). Docker defaults to 64MB, which starves
    # Electron/Chromium + Selkies-style streaming GUIs (frame buffers live in shared memory) and
    # drops the session mid-stream. Empty → omit the key (docker default). Data-driven like gpu.
    shm_size: str = ""
    # compose `network_mode` (e.g. "service:caddy" — share another service's network namespace).
    # Used by the tailnet-name sidecars, whose `tailscale serve` can only proxy to 127.0.0.1, so
    # they join Caddy's netns and hit its port listeners on loopback. Mutually exclusive with
    # `networks:` — the renderer omits the network attachment when this is set.
    network_mode: str = ""
    # The networks the service joins. `stack` is the stack network every service shares; any other
    # name is a network private to this plugin (`<project>-<plugin>-<name>`, internal: no egress),
    # joined only by the plugin's services that list the same name. A service that must be reachable
    # by one peer and nobody else (the log shipper's read-only Docker API proxy) lists only its
    # private network. Default: the stack network alone.
    networks: tuple[str, ...] = ("stack",)
    # compose `group_add`: extra groups for the container's user, e.g. "0" so a non-root image can
    # open Docker Desktop's root:root, mode-660 socket without running as root.
    group_add: tuple[str, ...] = ()
    # compose `entrypoint` - REPLACES the image's baked ENTRYPOINT (`command` only replaces CMD).
    # Exec form (a list) so there is no shell word-splitting ambiguity; a shell one-liner is
    # written explicitly as ["sh", "-c", "…"]. Needed by images that must run a setup step before
    # their server (langfuse-minio pre-creates its bucket). Empty -> the image's own entrypoint.
    entrypoint: list[str] = dataclasses.field(default_factory=list)
    # compose `security_opt` (e.g. ["no-new-privileges:true"]). The MCP services get this from the
    # renderer; a plugin service declares it here so an ordinary service can opt into the same
    # hardening without a per-plugin if-block in compose.py.
    security_opt: list[str] = dataclasses.field(default_factory=list)
    # `hardened: true` is the standard lockdown, rendered in one place (compose.py): every Linux
    # capability dropped, no-new-privileges, a process ceiling and a memory ceiling. A hardened
    # service must declare `pids_limit` and `resources.memory`, sized from what it was measured
    # using, so the ceilings are a decision and not a default. `cap_add` names the capabilities a
    # hardened service still needs, each with the reason in a comment beside it; it is refused on
    # a service that is not hardened, where every default capability is already present.
    hardened: bool = False
    cap_add: tuple[str, ...] = ()
    pids_limit: int = 0
    # compose `ulimits` - passed through verbatim (e.g. {"nofile": {"soft": 262144, "hard": 262144}}).
    # ClickHouse needs a raised file-descriptor ceiling; docker's default (1024) makes it log
    # "Too many open files" under load.
    ulimits: dict[str, Any] = dataclasses.field(default_factory=dict)
    # CPU / memory CEILINGS -> compose `deploy.resources.limits` (e.g. {"cpus": "2", "memory": "4g"}).
    # Same shape the renderer already gives every MCP service. Merged with (never replacing) a GPU
    # `reservations` block, so a limited GPU service keeps its device reservation.
    resources: dict[str, str] = dataclasses.field(default_factory=dict)
    # compose `restart` policy. Empty -> the renderer's default `unless-stopped` (a long-lived
    # service). A one-shot init step declares `on-failure`, so a transient error is retried but a
    # clean exit stays exited instead of being restarted forever (model-gateway-keys' policy).
    restart: str = ""
    # The model this service serves, if any (ordo/render/engines.py). The render stamps it on the
    # service as `ordo.serves.*` labels; the registry, metrics and dashboard read those labels.
    serves: Serves | None = None
    # The plugin IDS that must also be enabled for this service to be rendered
    # (`requires_plugins: [immich]`). For a service that exists only to front another plugin's
    # service, such as a tailnet sidecar: with that plugin off it is left out of the render, along
    # with the named volumes only it mounts. Empty -> rendered whenever its own plugin is enabled.
    requires_plugins: tuple[str, ...] = ()

    def compose_networks(self, stack_net: str, private_net: Callable[[str], str]) -> list[str] | None:
        """The compose networks this service joins, or None for the default (the stack network
        alone). `private_net(name)` names a plugin-private network."""
        if self.networks == (STACK_NETWORK,):
            return None
        return [stack_net if n == STACK_NETWORK else private_net(n) for n in self.networks]

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> PluginService:
        name = str(d["name"])
        where = f"service {name!r}"
        if "wants_secrets" in d:
            raise ValueError(
                f"{where}: `wants_secrets` was replaced by `secrets: [NAMES]`. A service now lists the "
                "secret names it reads, instead of receiving the whole secrets.env")
        if "ports" in d:
            raise ValueError(
                f"{where}: `ports` is not supported. The edge publishes host ports through "
                "`edge_listener: {bind, ports}`, a UI declares its edge port as the plugin's "
                "`edge_site: {port, upstream}`, and local access is `local_port`")
        gpu_pin = str(d.get("gpu_pin", ""))
        raw_depends = d.get("depends_on", []) or []
        depends_on: list[str] | dict[str, str] = (
            {str(k): str(v) for k, v in raw_depends.items()} if isinstance(raw_depends, dict)
            else [str(x) for x in raw_depends]
        )
        secrets = tuple(str(k) for k in (d.get("secrets", []) or []))
        return cls(
            name=name, image=str(d["image"]),
            gpu=bool(d.get("gpu", False)), gpu_pin=gpu_pin,
            # A pinned service defaults its contention device to the pin, so a manifest never
            # has to state the same fact twice (and the two can't disagree).
            gpu_arbitration=GpuArbitration.from_dict(
                d.get("gpu_arbitration"), service=name,
                default_device="secondary" if gpu_pin == "secondary" else "primary"),
            env={str(k): str(v) for k, v in (d.get("env", {}) or {}).items()},
            command=[str(c) for c in (d.get("command", []) or [])],
            volumes=[str(v) for v in (d.get("volumes", []) or [])],
            operator_mounts=operator_mounts.parse(where, d.get("operator_mounts")),
            config_mounts=parse_config_mounts(where, d.get("config_mounts"), d.get("volumes", []) or []),
            healthcheck=dict(d.get("healthcheck", {}) or {}),
            depends_on=depends_on,
            secrets=secrets,
            secret_files=parse_secret_files(where, d.get("secret_files"), env_secrets=secrets,
                                            explicit_env=d.get("env") or {}),
            derived_env=parse_derived_env(where, d),
            edge_listener=EdgeListener.from_manifest(d.get("edge_listener"), where),
            local_port=LocalPort.from_manifest(d.get("local_port"), where),
            shm_size=str(d.get("shm_size", "")),
            network_mode=str(d.get("network_mode", "")),
            networks=parse_networks(where, d.get("networks"), network_mode=str(d.get("network_mode", ""))),
            group_add=tuple(str(g) for g in (d.get("group_add", []) or [])),
            entrypoint=[str(e) for e in (d.get("entrypoint", []) or [])],
            security_opt=[str(o) for o in (d.get("security_opt", []) or [])],
            **_hardening(name, d),
            ulimits=dict(d.get("ulimits", {}) or {}),
            resources={str(k): str(v) for k, v in (d.get("resources", {}) or {}).items()},
            restart=_restart_policy(name, d.get("restart", "")),
            serves=Serves.from_manifest(d.get("serves"), where),
            requires_plugins=parse_requires_plugins(where, d.get("requires_plugins")),
        )


STACK_NETWORK = "stack"
_PRIVATE_NETWORK_NAME = re.compile(r"[a-z][a-z0-9-]{0,30}")


def parse_networks(where: str, raw: Any, *, network_mode: str) -> tuple[str, ...]:
    """Parse a service's `networks: [stack, <private name>, ...]` (default: the stack network)."""
    if raw is None:
        return (STACK_NETWORK,)
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{where}: `networks` must be a non-empty list of network names")
    names = tuple(str(n) for n in raw)
    if network_mode:
        raise ValueError(f"{where}: `networks` and `network_mode` cannot both be set")
    if len(set(names)) != len(names):
        raise ValueError(f"{where}: `networks` lists a network twice: {list(names)}")
    bad = [n for n in names if n != STACK_NETWORK and not _PRIVATE_NETWORK_NAME.fullmatch(n)]
    if bad:
        raise ValueError(f"{where}: private network names must be lowercase letters, digits and "
                         f"hyphens, starting with a letter: {bad}")
    return names


def parse_requires_plugins(where: str, raw: Any) -> tuple[str, ...]:
    """Parse a service's `requires_plugins: [PLUGIN IDS]` (default: none)."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or not raw or not all(isinstance(item, str) and item for item in raw):
        raise ValueError(f"{where}: `requires_plugins` must be a non-empty list of plugin ids (got {raw!r})")
    return tuple(raw)


def parse_derived_env(where: str, d: Mapping[str, Any]) -> tuple[str, ...]:
    """Parse a manifest's `derived_env: [NAMES]`. A name the manifest also sets in its own env block
    would be two sources for one variable, so it is refused rather than silently resolved."""
    if "env_file" in d:
        raise ValueError(
            f"{where}: `env_file` is not supported. List the derived keys the service reads in "
            "`derived_env: [NAMES]` instead of loading the whole rendered .env")
    names = tuple(str(k) for k in (d.get("derived_env", []) or []))
    explicit = set(d.get("env") or {}) | set(d.get("environment") or {})
    both = sorted(set(names) & explicit)
    if both:
        raise ValueError(f"{where}: {both} is set in the env block AND listed in derived_env; keep one")
    return names


# The compose restart policies a plugin service may declare. `always` is left out on purpose: it
# restarts a one-shot that exited cleanly, which is exactly the loop `on-failure` exists to avoid.
_RESTART_POLICIES = frozenset({"no", "on-failure", "unless-stopped"})


def _hardening(service: str, d: dict[str, Any]) -> dict[str, Any]:
    """The `hardened`, `cap_add` and `pids_limit` fields of a service manifest, validated."""
    hardened = d.get("hardened", False)
    if not isinstance(hardened, bool):
        raise ValueError(f"service '{service}': hardened must be true or false (got {hardened!r})")
    cap_add = tuple(str(c) for c in (d.get("cap_add", []) or []))
    raw_pids = d.get("pids_limit", 0) or 0
    if isinstance(raw_pids, bool) or not isinstance(raw_pids, int) or raw_pids < 0:
        raise ValueError(f"service '{service}': pids_limit must be a positive whole number (got {raw_pids!r})")
    if not hardened:
        if cap_add:
            raise ValueError(f"service '{service}': cap_add is only for a `hardened: true` service "
                             f"(a service that is not hardened already holds the default capabilities)")
        return {"hardened": False, "cap_add": (), "pids_limit": raw_pids}
    missing = [what for what, present in (
        ("pids_limit", raw_pids > 0),
        ("resources.memory", bool((d.get("resources", {}) or {}).get("memory"))),
    ) if not present]
    if missing:
        raise ValueError(f"service '{service}': a `hardened: true` service must declare {' and '.join(missing)}")
    return {"hardened": True, "cap_add": cap_add, "pids_limit": raw_pids}


def _restart_policy(service: str, raw: Any) -> str:
    """Validate a manifest `restart:` value ("" keeps the renderer default)."""
    # YAML reads a bare `no` as False; accept it as the policy it was meant to be.
    value = "no" if raw is False else str(raw or "")
    if value and value not in _RESTART_POLICIES:
        raise ValueError(f"service '{service}': restart must be one of {sorted(_RESTART_POLICIES)} (got {value!r})")
    return value


_MCP_ALLOWED_KEYS = frozenset({
    "server_id", "image", "url", "transport", "port", "path", "network", "command", "env", "volumes",
    "depends_on", "timeout", "auth", "allowed_tools", "tools", "healthcheck", "secret_files", "hardened",
})


@dataclasses.dataclass(frozen=True)
class McpSpec:
    """The validated `mcp:` block of a kind=mcp plugin: ONE streamable-HTTP MCP server, either a
    compose service built from `image` (needs `port`, joins the internal MCP network; `healthcheck`
    is an OPTIONAL override of the renderer's default HTTP probe)
    or a hosted `url` (no container). LiteLLM registers it by URL. stdio-only upstreams are bridged
    INSIDE their image (see services/memory-vault/Dockerfile), never spawned by the gateway."""
    server_id: str
    image: str = ""
    url: str = ""
    transport: str = "http"
    port: int = 0
    path: str = "/mcp"
    # internal: <project>-mcp-net only | stack: + <project>-net | isolated: a network of its own,
    # shared with model-gateway alone (no other MCP server on it)
    network: str = "internal"
    command: tuple[str, ...] = ()
    env: dict[str, str] = dataclasses.field(default_factory=dict)
    volumes: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    timeout: int = 60                # LiteLLM per-server tool timeout (seconds)
    auth_type: str = ""              # "" | bearer_token | api_key (LiteLLM auth_type presented upstream)
    auth_secret: str = ""            # env var NAME (secrets.env) whose value LiteLLM presents
    allowed_tools: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()      # informational: listed in out/mcp/servers.json, enforced nowhere
    healthcheck: dict[str, Any] = dataclasses.field(default_factory=dict)
    # Secrets the server reads from a file (see PluginService.secret_files).
    secret_files: tuple[SecretFileRef, ...] = ()
    # `hardened: true` adds the lockdown a server opts into, rendered in one place (compose.py): a
    # read-only root filesystem with a tmpfs at /tmp, every Linux capability dropped and a process
    # ceiling, on top of what every MCP service already gets (no-new-privileges, 1 CPU / 2 GB).
    # Opt-in because an image has to be built for it: it may write only to its declared volumes.
    hardened: bool = False

    @classmethod
    def from_dict(cls, d: dict[str, Any], plugin_id: str) -> McpSpec:
        prefix = f"mcp plugin '{plugin_id}'"
        unknown = sorted(set(d) - _MCP_ALLOWED_KEYS)
        if unknown:
            raise ValueError(f"{prefix}: unknown mcp keys {unknown} (longLived/disableNetwork/PLACEHOLDER_* "
                             "are gone: declare transport/port/network/healthcheck)")
        transport = str(d.get("transport", "") or "")
        if transport != "http":
            raise ValueError(f"{prefix}: `transport: http` is required (got {transport!r}); stdio servers "
                             "are bridged inside their image with mcp-proxy")
        image = str(d.get("image", "") or "")
        url = str(d.get("url", "") or "")
        if bool(image) == bool(url):
            raise ValueError(f"{prefix}: declare exactly one of `image` (compose service) or `url` (hosted)")
        port = int(d.get("port", 0) or 0)
        healthcheck = dict(d.get("healthcheck", {}) or {})
        if image and port <= 0:
            raise ValueError(f"{prefix}: `port` (the container port serving the MCP path) is required")
        # No `healthcheck:` required: the renderer emits compose.default_mcp_healthcheck(port, path)
        # for an image-backed server. A manifest healthcheck stays available as an OVERRIDE, for an
        # image that cannot run the default probe (searxng-mcp ships node, not python3).
        network = str(d.get("network", "internal") or "internal")
        if network not in ("internal", "stack", "isolated"):
            raise ValueError(f"{prefix}: `network` must be internal, stack or isolated (got {network!r})")
        auth = dict(d.get("auth", {}) or {})
        auth_type = str(auth.get("type", "") or "")
        auth_secret = str(auth.get("secret", "") or "")
        if auth_type not in ("", "bearer_token", "api_key"):
            raise ValueError(f"{prefix}: auth.type must be bearer_token or api_key (got {auth_type!r})")
        if auth_type and not auth_secret:
            raise ValueError(f"{prefix}: auth.secret (the secrets.env var NAME) is required with auth.type")
        # The name reaches model-gateway's entrypoint, which exports it from its file.
        if auth_secret and not re.fullmatch(r"[A-Z][A-Z0-9_]*", auth_secret):
            raise ValueError(f"{prefix}: auth.secret must be a secrets.env var NAME such as SOME_TOKEN "
                             f"(got {auth_secret!r})")
        if auth_secret in MODEL_GATEWAY_RESERVED_SECRET_NAMES:
            raise ValueError(f"{prefix}: auth.secret {auth_secret} collides with a secret the model gateway "
                             "reserves for itself; give the server's credential a dedicated name")
        if url and d.get("secret_files"):
            raise ValueError(f"{prefix}: a hosted (`url`) server has no container to mount `secret_files` into")
        hardened = d.get("hardened", False)
        if not isinstance(hardened, bool):
            raise ValueError(f"{prefix}: hardened must be true or false (got {hardened!r})")
        if url and hardened:
            raise ValueError(f"{prefix}: a hosted (`url`) server has no container to harden")
        timeout = int(d.get("timeout", 60) or 60)
        if timeout <= 0:
            raise ValueError(f"{prefix}: timeout must be a positive number of seconds")
        return cls(
            server_id=str(d.get("server_id") or plugin_id),
            image=image, url=url, transport=transport, port=port,
            path=str(d.get("path", "/mcp") or "/mcp"), network=network,
            command=tuple(str(c) for c in (d.get("command", []) or [])),
            env={str(k): str(v) for k, v in (d.get("env", {}) or {}).items()},
            volumes=tuple(str(v) for v in (d.get("volumes", []) or [])),
            depends_on=tuple(str(x) for x in (d.get("depends_on", []) or [])),
            timeout=timeout, auth_type=auth_type, auth_secret=auth_secret,
            allowed_tools=tuple(str(t) for t in (d.get("allowed_tools", []) or [])),
            tools=tuple(str(t) for t in (d.get("tools", []) or [])),
            healthcheck=healthcheck,
            secret_files=parse_secret_files(prefix, d.get("secret_files"), explicit_env=d.get("env") or {}),
            hardened=hardened,
        )

    @property
    def hosted(self) -> bool:
        return bool(self.url)

    @property
    def litellm_name(self) -> str:
        """The name LiteLLM knows this server by: `server_id` with hyphens turned into underscores.

        LiteLLM rejects any MCP server name containing MCP_TOOL_PREFIX_SEPARATOR (default `-`,
        validate_mcp_server_name), because it namespaces tools to clients as `<litellm_name>-<tool>`.
        The hyphenated `server_id` stays the stack-side identity (compose service `mcp-<server_id>`,
        compose labels, the dashboard's plugin map); this derived name is LiteLLM's only."""
        return self.server_id.replace("-", "_")

    @property
    def service_name(self) -> str:
        """Compose service name (`mcp-<server_id>`); empty for a hosted server."""
        return "" if self.hosted else f"mcp-{self.server_id}"

    def internal_url(self) -> str:
        """The URL LiteLLM dials: the hosted url, or the compose service on the internal network."""
        return self.url if self.hosted else f"http://{self.service_name}:{self.port}{self.path}"


@dataclasses.dataclass(frozen=True)
class Plugin:
    id: str
    name: str
    description: str
    nvidia: bool
    vram_gb: float
    ram_gb: float
    depends_on: tuple[str, ...]
    provides: tuple[str, ...]   # documentation-only: resolve() matches literal plugin ids;
                                # no capability-based resolution consumes this (audit P2-37)
    compose_profile: str
    env: dict[str, str]
    # Does `plugins: auto` enable this one? `default: false` makes the plugin OPT-IN: it runs only
    # when the source lists it by id. The hardware gate (`requires:`) is the wrong instrument for a
    # plugin whose real cost is a standing multi-container footprint rather than a GPU or RAM floor
    # - langfuse runs six containers on any hardware, so "the box can run it" must not mean "every
    # box should". Defaults to True, so every existing manifest keeps its current behaviour.
    default: bool = True
    kind: str = "service"          # "service" (compose service) | "mcp" (agent tool server)
    mcp: McpSpec | None = None     # the validated MCP server declaration for kind=mcp
    services: tuple[PluginService, ...] = ()  # compose services this plugin contributes (kind=service)
    # secret env KEYS this plugin's services need at runtime (names only, values operator-managed).
    # render emits these into secrets.env.example; the rendered compose reads them via a second
    # env_file `secrets.env` — derived (.env) config and operator secrets stay in separate files.
    secrets: tuple[str, ...] = ()
    # The subset of `secrets` this plugin runs without (e.g. HF_TOKEN, only for gated downloads).
    # Preflight blocks a bring-up on a blank required secret, never on one of these.
    optional_secrets: tuple[str, ...] = ()
    # Build-context identity (METADATA for preflight/tests; NEVER rendered into compose). Absent ->
    # the plugin's own `services/<id>/` + `Dockerfile`. Declared only when the context isn't the
    # plugin's own dir. See ordo/render/buildspec.py.
    build: BuildSpec = dataclasses.field(default_factory=BuildSpec)
    # Optional per-consumer LiteLLM virtual key: {models: [group,...], mcp_servers: all|[server_id,...]}.
    # render derives the env var LITELLM_KEY_<ID>, adds it to required secrets, and emits the grant
    # into out/model-gateway/keys.json for bootstrap_keys.py. Empty -> this plugin gets no key.
    litellm_key: dict[str, Any] = dataclasses.field(default_factory=dict)
    # `requires.site`: the operator `site:` keys this plugin cannot run without (its compose fails
    # loud, `${KEY:?}`, on an empty value). `plugins: auto` skips the plugin while any is missing;
    # an explicit `plugins:` list that names it is a render error.
    site_keys: tuple[str, ...] = ()
    # The UI's own SSO-gated edge port and the upstream it proxies (see EdgeSite). None -> no UI.
    edge_site: EdgeSite | None = None
    # How `ordo backup` saves each named volume this plugin's services write: {volume: method}
    # (ordo/render/backup_policy.py). Only volumes its own services mount.
    backup: dict[str, str] = dataclasses.field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Plugin:
        req = d.get("requires", {}) or {}
        secrets = tuple(str(s) for s in (d.get("secrets", []) or []))
        optional_secrets = tuple(str(s) for s in (d.get("optional_secrets", []) or []))
        undeclared = [key for key in optional_secrets if key not in secrets]
        if undeclared:
            raise ValueError(f"plugin '{d['id']}': optional_secrets {undeclared} are not in its `secrets:` list")
        kind = str(d.get("kind", "service"))
        mcp = McpSpec.from_dict(dict(d.get("mcp", {}) or {}), plugin_id=str(d["id"])) if kind == "mcp" else None
        services = tuple(PluginService.from_dict(s) for s in (d.get("services", []) or []))
        mounts = [*(v for s in services for v in s.volumes), *(mcp.volumes if mcp else ())]
        return cls(
            id=str(d["id"]), name=str(d.get("name", d["id"])),
            description=str(d.get("description", "")),
            nvidia=bool(req.get("nvidia", False)),
            vram_gb=float(req.get("vram_gb", 0)), ram_gb=float(req.get("ram_gb", 0)),
            depends_on=tuple(d.get("depends_on", []) or []),
            provides=tuple(d.get("provides", []) or []),
            compose_profile=str(d.get("compose_profile", "")),
            env={str(k): str(v) for k, v in (d.get("env", {}) or {}).items()},
            default=bool(d.get("default", True)),
            kind=kind,
            mcp=mcp,
            services=services,
            secrets=secrets,
            optional_secrets=optional_secrets,
            build=BuildSpec.from_dict(d.get("build")),
            litellm_key=dict(d.get("litellm_key", {}) or {}),
            site_keys=tuple(str(k) for k in (req.get("site", []) or [])),
            edge_site=EdgeSite.from_manifest(d.get("edge_site"), f"plugin '{d['id']}'"),
            backup=backup_policy.parse(f"plugin '{d['id']}'", d.get("backup"), mounts),
        )

    @property
    def needs_secondary_gpu(self) -> bool:
        """True if ANY of this plugin's services must be pinned to a non-primary GPU
        (its image has no kernels for the primary card, so primary-fallback would ship a crash)."""
        return any(s.gpu_pin == "secondary" for s in self.services)

    def fits(self, hw: HardwareProfile) -> bool:
        # `nvidia: true` means an NVIDIA compute card, not just any GPU: these images are CUDA
        # builds and compose can only reserve NVIDIA devices.
        if self.nvidia and not hw.primary_is_nvidia:
            return False
        if self.vram_gb and hw.primary_vram_gb < self.vram_gb:
            return False
        if self.ram_gb and hw.ram_gb and hw.ram_gb < self.ram_gb:
            return False
        # A secondary-pinned plugin (voice) needs an actual second card — never fall back to the
        # primary, because these images CRASH there (Pascal-only kernels).
        if self.needs_secondary_gpu and hw.secondary_gpu is None:
            return False
        return True

    def missing_site_keys(self, site: Mapping[str, Any]) -> list[str]:
        """The required site keys that are absent or blank in `site`, in manifest order."""
        return [key for key in self.site_keys if not str(site.get(key, "") or "").strip()]


class PluginRegistry:
    def __init__(self, plugins: list[Plugin]):
        self.plugins = plugins
        self._by_id = {p.id: p for p in plugins}
        # A misspelt id would leave the service out of every render without a word.
        for plugin in plugins:
            for service in plugin.services:
                unknown = sorted(set(service.requires_plugins) - set(self._by_id))
                if unknown:
                    raise ValueError(f"plugin '{plugin.id}' service '{service.name}': requires_plugins names "
                                     f"{unknown}, which no manifest in the registry declares")

    @classmethod
    def load(cls, plugins_dir: str | Path) -> PluginRegistry:
        # Co-located manifests: each plugin declares itself in `services/<id>/plugin.yaml`.
        # sorted() over the glob keys the registry by path (== by folder id) so output order
        # is stable and independent of filesystem enumeration order.
        base = Path(plugins_dir)
        plugins = [
            Plugin.from_dict(yaml.safe_load(manifest.read_text(encoding="utf-8")) or {})
            for manifest in sorted(base.glob("*/plugin.yaml"))
        ]
        return cls(plugins)

    def get(self, plugin_id: str) -> Plugin | None:
        return self._by_id.get(plugin_id)

    def resolve(
        self, requested: Any, hw: HardwareProfile, site: Mapping[str, Any] | None = None,
    ) -> tuple[list[Plugin], list[str]]:
        """Return (enabled plugins, notes). 'auto' = everything the hardware can run, MINUS the
        opt-in plugins (`default: false`), which only an explicit `plugins:` list can enable.

        `site` is the source's `site:` block. When given, a plugin missing a required site key is
        skipped under 'auto' (with a note naming the keys), and an explicit list that names one
        raises ValueError. None leaves the site gate out, for callers asking only about hardware."""
        notes: list[str] = []
        if requested == "auto" or requested is None:
            wanted = {p.id for p in self.plugins if p.default}
        else:
            wanted = set(requested)
            for pid in wanted - set(self._by_id):
                notes.append(f"requested plugin '{pid}' is not in the registry (ignored)")

        # hardware gate
        enabled: dict[str, Plugin] = {}
        for pid in wanted:
            p = self._by_id.get(pid)
            if not p:
                continue
            if p.fits(hw):
                enabled[pid] = p
            elif p.needs_secondary_gpu and hw.has_gpu and hw.secondary_gpu is None:
                # Always warn (even under 'auto'): this is the Pascal-1070 pin — falling back to
                # the primary 5090 would ship a guaranteed crash, so we gate OFF instead.
                notes.append(f"'{pid}' needs a SECONDARY GPU (its images have no kernels for the "
                             "primary card) — only one GPU detected; disabled")
            elif requested != "auto":
                notes.append(f"'{pid}' needs {'NVIDIA + ' if p.nvidia else ''}"
                             f"{p.vram_gb:.0f}GB VRAM — not available; skipped")

        # site gate: a plugin whose compose refuses to run without a site key stays off until set
        if site is not None:
            missing_by_plugin = {pid: p.missing_site_keys(site) for pid, p in enabled.items()}
            missing_by_plugin = {pid: keys for pid, keys in missing_by_plugin.items() if keys}
            if missing_by_plugin and requested not in ("auto", None):
                problems = "; ".join(f"'{pid}' needs {', '.join(keys)}"
                                     for pid, keys in sorted(missing_by_plugin.items()))
                raise ValueError(f"required site key(s) missing: {problems}. Set them under `site:` "
                                 "in ordo.yaml, or remove the plugin from `plugins:`, then re-run "
                                 "`ordo render`")
            for pid, keys in sorted(missing_by_plugin.items()):
                notes.append(f"'{pid}' not enabled - required site key(s) {', '.join(keys)} not set; "
                             "set them under `site:` in ordo.yaml and re-run `ordo render`")
                del enabled[pid]

        # dependency gate: drop plugins whose deps aren't all enabled (iterate to fixpoint)
        changed = True
        while changed:
            changed = False
            for pid in list(enabled):
                for dep in enabled[pid].depends_on:
                    if dep not in enabled:
                        notes.append(f"'{pid}' disabled — dependency '{dep}' not enabled")
                        del enabled[pid]
                        changed = True
                        break

        ordered = [p for p in self.plugins if p.id in enabled]
        return ordered, notes

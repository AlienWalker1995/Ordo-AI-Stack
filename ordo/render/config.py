"""Load + validate the declarative source (ordo.yaml) — the single source of truth."""
from __future__ import annotations

import dataclasses
import difflib
import re
from pathlib import Path
from typing import Any

import yaml

from .extra_catalogs import validate_paths as validate_extra_service_catalogs
from .hardware import GPU, HardwareProfile
from .probes import parse_probes

# `site:` flows verbatim into the rendered .env, so each key must be a usable env var name.
_SITE_KEY = re.compile(r"^[A-Z][A-Z0-9_]*$")

# The site key naming the SOPS-encrypted dotenv file that holds the operator's secrets (see
# ordo/host/secret_store.py). Unset: out/secrets.env itself is the store.
SECRETS_SOURCE_KEY = "SECRETS_SOURCE"
# The documented place for the SOPS file SECRETS_SOURCE names: a private repo checked out beside this
# one. A relative value resolves against the checkout, so the same ordo.yaml works on any host that
# keeps the two repos side by side.
DEFAULT_SECRETS_SOURCE = "../ordo-secrets/secrets.env.sops"

# Where the secret VALUES come from (ordo/host/secret_store.py). `sops` (the default when SECRETS_SOURCE is
# set) reads that file; `infisical` reads an Infisical project environment, and SECRETS_SOURCE, when
# set, is then its offline backup and where the machine identity's bootstrap credentials live.
SECRETS_BACKEND_KEY = "SECRETS_BACKEND"
SECRETS_BACKENDS = ("sops", "infisical")
INFISICAL_URL_KEY = "INFISICAL_URL"
INFISICAL_PROJECT_KEY = "INFISICAL_PROJECT"
INFISICAL_ENVIRONMENT_KEY = "INFISICAL_ENVIRONMENT"
DEFAULT_INFISICAL_ENVIRONMENT = "prod"
# The machine identities' Universal Auth credentials: read from the SOPS file or the environment,
# never from ordo.yaml (whose site keys are rendered into out/.env).
INFISICAL_CREDENTIAL_KEYS = ("INFISICAL_ORDO_CLIENT_ID", "INFISICAL_ORDO_CLIENT_SECRET",
                             "INFISICAL_ORDO_WRITER_CLIENT_ID", "INFISICAL_ORDO_WRITER_CLIENT_SECRET")
_INFISICAL_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_HTTP_URL = re.compile(r"^https?://[^\s/?#]+(:\d+)?(/[^\s?#]*)?$")


@dataclasses.dataclass(frozen=True)
class SecretBackend:
    """Which store holds the secret values: `local` (out/secrets.env), `sops` or `infisical`."""
    kind: str
    sops_path: str = ""          # SECRETS_SOURCE as written (sops: the store; infisical: the backup)
    url: str = ""
    project: str = ""
    environment: str = ""


def secret_backend(site: dict[str, Any]) -> SecretBackend:
    """The secret backend a `site:` mapping selects. Raises ValueError naming the key at fault."""
    site = site or {}
    sops_path = ""
    if SECRETS_SOURCE_KEY in site:
        value = site[SECRETS_SOURCE_KEY]
        if not isinstance(value, str) or not value.strip().endswith(".sops"):
            raise ValueError(f"site: {SECRETS_SOURCE_KEY} must be the path of a SOPS-encrypted dotenv file "
                             f"ending in '.sops' (e.g. ../ordo-secrets/secrets.env.sops), got {value!r}")
        sops_path = value.strip()
    for key in INFISICAL_CREDENTIAL_KEYS:
        if key in site:
            raise ValueError(f"site: {key} is a credential: it belongs in the SOPS file (or the environment), "
                             "never in ordo.yaml, whose site keys are rendered into out/.env")
    infisical_keys = [k for k in (INFISICAL_URL_KEY, INFISICAL_PROJECT_KEY, INFISICAL_ENVIRONMENT_KEY) if k in site]
    kind = str(site.get(SECRETS_BACKEND_KEY, "") or "").strip()
    if SECRETS_BACKEND_KEY in site and kind not in SECRETS_BACKENDS:
        raise ValueError(f"site: {SECRETS_BACKEND_KEY} must be one of {list(SECRETS_BACKENDS)}, got {kind!r}")
    if kind != "infisical" and infisical_keys:
        raise ValueError(f"site: {', '.join(infisical_keys)} set without {SECRETS_BACKEND_KEY}: infisical "
                         "(dead config: set the backend, or remove them)")
    if kind == "sops" and not sops_path:
        raise ValueError(f"site: {SECRETS_BACKEND_KEY}: sops needs {SECRETS_SOURCE_KEY} (the SOPS file)")
    if kind != "infisical":
        return SecretBackend("sops" if sops_path else "local", sops_path=sops_path)
    url = str(site.get(INFISICAL_URL_KEY, "") or "").strip()
    if not _HTTP_URL.match(url):
        raise ValueError(f"site: {SECRETS_BACKEND_KEY}: infisical needs {INFISICAL_URL_KEY}, the server's "
                         f"http(s) base URL (e.g. https://infisical.example.lan), got {url!r}")
    project = str(site.get(INFISICAL_PROJECT_KEY, "") or "").strip()
    if not _INFISICAL_SLUG.match(project):
        raise ValueError(f"site: {SECRETS_BACKEND_KEY}: infisical needs {INFISICAL_PROJECT_KEY}, the project "
                         f"slug (lowercase letters, digits, '-', '_'), got {project!r}")
    environment = str(site.get(INFISICAL_ENVIRONMENT_KEY, DEFAULT_INFISICAL_ENVIRONMENT) or "").strip()
    if not _INFISICAL_SLUG.match(environment):
        raise ValueError(f"site: {INFISICAL_ENVIRONMENT_KEY} must be an environment slug (e.g. prod), "
                         f"got {environment!r}")
    return SecretBackend("infisical", sops_path=sops_path, url=url, project=project, environment=environment)


# Site keys that used to mean something: a leftover one is dead config, so it fails the load.
_RETIRED_SITE_KEYS = {
    "OPERATOR_SECRETS_DIR": "was retired: the agent's file secrets (discord_token, github_backup_pat) are "
                            "materialized from the secret store into out/secrets/. Run `ordo secrets import` "
                            "(it copies the files from this directory into the store and removes this key)",
}

# Options that used to exist: a leftover key gets a migration hint instead of a typo suggestion.
_RETIRED_KEYS = {
    "cloud_fallback": "was removed (it routed oversized GPU jobs to a route nothing polled); "
                      "delete the block",
}


# A compose project name (compose's rule): the only shape a managed project may take.
_COMPOSE_PROJECT = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
# Ordo's own compose project. Its services (the GPU lease's residents among them) are maintained by
# ops-controller's own verbs, never through the managed-project routes.
ORDO_PROJECT = "ordo"


def _validate_managed_projects(projects: Any) -> None:
    if not isinstance(projects, list):
        raise ValueError("managed_projects must be a list of compose project names")
    seen: set[str] = set()
    for name in projects:
        if not isinstance(name, str) or not _COMPOSE_PROJECT.match(name):
            raise ValueError(f"managed_projects: {name!r} is not a compose project name "
                             f"(expected {_COMPOSE_PROJECT.pattern})")
        if name == ORDO_PROJECT:
            raise ValueError("managed_projects: 'ordo' is Ordo's own project; ops-controller's own verbs "
                             "maintain it, lease-checked")
        if name in seen:
            raise ValueError(f"managed_projects: {name!r} is listed twice")
        seen.add(name)


def _reject_unknown_keys(where: str, keys: Any, valid: list[str]) -> None:
    """Raise ValueError naming the first key not in `valid`, with the closest valid key as a hint."""
    for key in keys:
        if key in valid:
            continue
        if where == "ordo.yaml" and key in _RETIRED_KEYS:
            raise ValueError(f"{where}: key {key!r} {_RETIRED_KEYS[key]}")
        close = difflib.get_close_matches(str(key), valid, n=1)
        hint = f"did you mean {close[0]!r}?" if close else f"valid keys: {valid}"
        raise ValueError(f"{where}: unknown key {key!r} ({hint})")


_MAC_ADDRESS = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")


def _validate_agent_mac_address(address: str) -> None:
    """`agent_mac_address:` is empty or six colon-separated hex octets naming one interface. A
    multicast address (odd first octet) cannot be assigned to an interface, so Docker refuses it."""
    if not address:
        return
    if not _MAC_ADDRESS.fullmatch(address):
        raise ValueError(f"agent_mac_address: {address!r} is not a MAC address (expected six hex octets, "
                         "for example 02:00:00:00:00:01)")
    if int(address[:2], 16) & 1:
        raise ValueError(f"agent_mac_address: {address!r} is a multicast address; the first octet must be even")


@dataclasses.dataclass
class Source:
    hardware: Any = "auto"          # "auto" or an explicit hardware spec dict
    tier: str = "auto"
    model: str = "auto"
    # The smart chat model: a second GPU chat model, served on demand as `local-chat-smart` by
    # inference-engine-smart and swapped with the resident one by chat-switch (one holds the GPU at a
    # time). A catalog id of a NInfer model; empty (the default) means none.
    smart_model: str = ""
    agent: str = "hermes"
    # A fixed MAC address for the agent container on the stack network. Docker assigns a new one on
    # every recreate, which invalidates software licences bound to the machine's MAC. Empty (the
    # default) leaves the address to Docker.
    agent_mac_address: str = ""
    # Control-plane UI (pluggable, like the agent): any `services/<id>/dashboard.yaml`.
    dashboard: str = "dashboard"
    plugins: Any = "auto"           # "auto" or list[str]
    overrides: dict[str, Any] = dataclasses.field(default_factory=dict)
    # Host/site config — NOT derived from the model and NOT secret: bind-mount roots
    # (DATA_PATH, BASE_PATH, CODE_ROOT), the edge hostnames (CADDY_*), and any other
    # operator-environment key the plugin manifests interpolate (e.g. COMFYUI_IMAGE). These flow verbatim into the rendered `.env` so `${DATA_PATH}` /
    # `${BASE_PATH}` etc. resolve deterministically instead of defaulting to `./data`
    # relative to out/. Kept in the source (single source of truth) so there is no
    # hand-edit of a derived output and no drift.
    site: dict[str, Any] = dataclasses.field(default_factory=dict)
    # Electricity-derived per-token cost for the local models (usd_per_kwh, inference_watts,
    # prompt_tokens_per_second, output_tokens_per_second). Optional: empty means $0/token
    # (the historical default). See engine.local_token_costs for the formula.
    cost: dict[str, Any] = dataclasses.field(default_factory=dict)
    # OTHER compose projects on this host that Hermes may maintain through ops-controller: status,
    # logs and a confirmed, rate-limited restart of their containers (ordo/control/managed.py).
    # Empty (the default) means none. Ordo's own project can never be listed.
    managed_projects: list[str] = dataclasses.field(default_factory=list)
    # Endpoints outside the stack that ops-controller probes and the ProbeDown alert watches
    # (ordo/render/probes.py): each entry is {name, url} or {name, tcp}. Empty (the default) means none.
    probes: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    # JSON files outside this repo declaring dashboard cards for services the stack does not run
    # (ordo/render/extra_catalogs.py). A relative path resolves against the checkout. Empty (the
    # default) means none.
    extra_service_catalogs: list[str] = dataclasses.field(default_factory=list)

    @classmethod
    def load(cls, path: str | Path) -> Source:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Source:
        _reject_unknown_keys("ordo.yaml", data, [f.name for f in dataclasses.fields(cls)])
        s = cls(
            hardware=data.get("hardware", "auto"),
            tier=str(data.get("tier", "auto")),
            model=str(data.get("model", "auto")),
            smart_model=str(data.get("smart_model") or ""),
            agent=str(data.get("agent", "hermes")),
            agent_mac_address=str(data.get("agent_mac_address") or "").lower(),
            dashboard=str(data.get("dashboard", "dashboard")),
            plugins=data.get("plugins", "auto"),
            overrides=data.get("overrides") or {},
            site=data.get("site") or {},
            cost=data.get("cost") or {},
            managed_projects=data.get("managed_projects") or [],
            probes=data.get("probes") or [],
            extra_service_catalogs=data.get("extra_service_catalogs") or [],
        )
        s.validate()
        return s

    def validate(self) -> None:
        valid_tiers = {"auto", "cpu", "low", "medium", "high", "ultra"}
        if self.tier not in valid_tiers:
            raise ValueError(f"tier must be one of {sorted(valid_tiers)}, got {self.tier!r}")
        _validate_agent_mac_address(self.agent_mac_address)
        if not isinstance(self.overrides, dict):
            raise ValueError("overrides must be a mapping")
        if not isinstance(self.site, dict):
            raise ValueError("site must be a mapping of env KEY -> value")
        for key in self.site:
            if not isinstance(key, str) or not _SITE_KEY.match(key):
                raise ValueError(f"site: key {key!r} is not an env var name (expected {_SITE_KEY.pattern})")
            if key in _RETIRED_SITE_KEYS:
                raise ValueError(f"site: {key} {_RETIRED_SITE_KEYS[key]}")
        secret_backend(self.site)
        _validate_managed_projects(self.managed_projects)
        parse_probes(self.probes)
        validate_extra_service_catalogs(self.extra_service_catalogs)
        if isinstance(self.hardware, dict):
            _reject_unknown_keys("hardware", self.hardware, [f.name for f in dataclasses.fields(HardwareProfile)])
            for i, gpu in enumerate(self.hardware.get("gpus") or []):
                if isinstance(gpu, dict):
                    _reject_unknown_keys(f"hardware.gpus[{i}]", gpu, [f.name for f in dataclasses.fields(GPU)])
        if not isinstance(self.cost, dict):
            raise ValueError("cost must be a mapping")
        if self.plugins != "auto" and not isinstance(self.plugins, list):
            raise ValueError("plugins must be 'auto' or a list")

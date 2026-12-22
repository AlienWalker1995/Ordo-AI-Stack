# syntax=docker/dockerfile:1.6
# Hermes Agent for the Ordo stack: upstream's published image plus this stack's pieces.
#
# Upstream owns Hermes itself: Python, the lockfile-sealed venv, the package-manager runtime,
# SQLite, the Discord/DAVE stack, ffmpeg, git, the Docker CLI, the s6-overlay boot (UID remap,
# brain-volume ownership, config seeding) and the install stamp. Nothing here modifies it. This
# layer only ADDS: one system library, a boot hook, a plugin, a skill, a seed SOUL.md and
# helper scripts. A Hermes behavior that configuration cannot express is an
# upstream issue, not a local patch.
#
# Upstream pin: nousresearch/hermes-agent:v1.0.7 (2026-12-18), by release tag and digest.
# HERMES_PINNED_SHA names the upstream commit that digest was built from, and the build asserts it
# against the image's own provenance
# (/etc/hermes/image-provenance.json), so the two cannot disagree. scripts/stack_monitor.py reads
# HERMES_PINNED_SHA + HERMES_REPO (its `<X>_PINNED_SHA` convention) to report releases behind.
# To bump: resolve the release tag's digest (`docker buildx imagetools inspect
# nousresearch/hermes-agent:v<release>`), read `revision` from that file in the pulled image, and
# replace the tag, the digest and HERMES_PINNED_SHA together.
ARG HERMES_PINNED_SHA=364f6582025d4c9c85690e1030924699f175b02d
ARG HERMES_REPO=https://github.com/NousResearch/hermes-agent.git
FROM nousresearch/hermes-agent:v1.0.7@sha256:23c880e74ba785f7a6a39455a712bf2a1d4c798d63aa29034919a1464383c68f
ARG HERMES_PINNED_SHA

USER root

RUN python3 -c 'import json, sys; revision = json.load(open("/etc/hermes/image-provenance.json"))["revision"]; sys.exit(None if revision == sys.argv[1] else f"base image is upstream commit {revision}, HERMES_PINNED_SHA says {sys.argv[1]}")' "$HERMES_PINNED_SHA"

# libopus0: Discord voice. Upstream's voice docs list it as a system dependency of the gateway
# host (discord.py loads libopus.so.0 to encode and decode voice frames); the image ships only
# discord.py's bundled Windows DLLs, so without it voice playback is disabled.
RUN apt-get update && apt-get install -y --no-install-recommends libopus0 \
    && rm -rf /var/lib/apt/lists/*

# Bot Desktop: upstream gives every profile its own headless Xfce screen (Xvnc on a private
# socket), which Hermes Desktop views and the agent drives (tools/bot_desktop). Upstream's image
# leaves the desktop out; this is its own Debian package list (tools/bot_desktop/runtime.py
# PACKAGES["apt"]), baked in so the desktops survive a recreate instead of being apt-installed
# into a running container.
RUN apt-get update && apt-get install -y --no-install-recommends \
        tigervnc-standalone-server xfce4-panel xfwm4 xfdesktop4 xfce4-settings xfce4-terminal \
        dbus-x11 x11-xserver-utils x11-utils x11-xkb-utils xauth fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && for b in Xvnc xfwm4 xfce4-panel xfdesktop xfsettingsd dbus-run-session xauth xdpyinfo setxkbmap xprop; do \
        command -v "$b" >/dev/null || { echo "Bot Desktop binary missing: $b" >&2; exit 1; }; done

# git authenticates to github.com through this helper, which reads GITHUB_BACKUP_PAT from its file
# secret when asked (services/hermes/git-credential-github-pat). Nothing secret is in the config.
COPY git-credential-github-pat /usr/local/bin/git-credential-github-pat
RUN chmod 0755 /usr/local/bin/git-credential-github-pat \
    && git config --system credential.https://github.com.helper /usr/local/bin/git-credential-github-pat

# `github-app-token <owner/repo>` prints a one-hour token of the operator's GitHub App for one repo,
# read per call from the GITHUB_APP_ID / GITHUB_APP_PRIVATE_KEY file secrets (services/hermes/
# github-app-token). System Python and openssl only, both already in the base image.
COPY github-app-token /usr/local/bin/github-app-token
RUN chmod 0755 /usr/local/bin/github-app-token

# The ops-router plugin: ops-controller verbs (list/logs/inspect/restart containers, recreate a
# service) as first-class tools, the audited control-plane path for Ordo services. A bundled-source
# plugin directory, so its plugin.yaml (requires_env, provides_tools/hooks) is honored. The
# canonical ops_client.py is co-located so the plugin can `from .ops_client import OpsClient`.
COPY plugins/ops-router/ /opt/hermes/plugins/ops-router/
COPY ops_client.py /opt/hermes/plugins/ops-router/ops_client.py

# The stack's own image_gen backend, `comfyui`: MiniMax-H3-Image on ComfyUI through the GPU gate
# (COMFYUI_URL), running the workflow the image-gen plugin declares. Placed beside upstream's
# bundled backends so it is discovered the same way; the boot hook selects it once.
COPY plugins/image_gen/comfyui/ /opt/hermes/plugins/image_gen/comfyui/

# The vision-preview plugin: the Webapp reads files only under the Hermes home, so an image the
# agent analysed elsewhere in the container (a mounted project) showed as "Couldn't load". The
# plugin keeps a copy in the home's cache and names it in the vision_analyze result.
COPY plugins/vision-preview/ /opt/hermes/plugins/vision-preview/

# Repo-owned skill: upstream's optional ComfyUI skill plus this stack's deployment notes
# (skill-overlays/comfyui/ordo-deployment.md), spliced into SKILL.md ahead of the upstream quick
# start, which otherwise tells the agent to install and launch its own ComfyUI. The notes tell it
# to pass --host "$COMFYUI_URL" (the GPU admission gate) to every script; upstream's code is not
# modified, and its default (127.0.0.1:8188) has nothing listening in this container, so a missed
# --host fails to connect instead of skipping the lease. The result goes to /opt/ordo-skills,
# read-only, which the boot hook registers as a Hermes `skills.external_dirs` entry: the curator
# will not rewrite it and a volume loss cannot take it.
# The same for upstream's bundled claude-code and codex skills: the notes say the CLI is installed
# (below) and how it is signed in, and carry the stack's rules (scratch worktrees, no GPU, no secrets).
COPY skill-overlays/ /tmp/skill-overlays/
COPY scripts/ordo_skills.py /opt/ordo/ordo_skills.py
RUN python3 /opt/ordo/ordo_skills.py build \
        /opt/hermes/optional-skills/creative/comfyui \
        /tmp/skill-overlays/comfyui/ordo-deployment.md \
        /opt/ordo-skills/creative/comfyui \
    && python3 /opt/ordo/ordo_skills.py build \
        /opt/hermes/skills/autonomous-ai-agents/claude-code \
        /tmp/skill-overlays/claude-code/ordo-deployment.md \
        /opt/ordo-skills/autonomous-ai-agents/claude-code \
    && python3 /opt/ordo/ordo_skills.py build \
        /opt/hermes/skills/autonomous-ai-agents/codex \
        /tmp/skill-overlays/codex/ordo-deployment.md \
        /opt/ordo-skills/autonomous-ai-agents/codex \
    && rm -rf /tmp/skill-overlays

# Claude Code CLI, pinned, for the claude-code skill. It lives under /opt/claude-code (not on PATH);
# /usr/local/bin/claude is the wrapper that runs it on the operator's subscription, reading the
# CLAUDE_CODE_OAUTH_TOKEN file secret per call. Bump the version here, never with `claude update`.
# The base image's npm policy wants releases at least 14 days old (min-release-age=14); an exact pin
# is not checked against it, so honour it by hand when bumping. npm there also blocks install
# scripts unless approved: the package's own postinstall (install.cjs, which links the platform
# binary npm already downloaded) is run explicitly, for this one package only.
ARG CLAUDE_CODE_VERSION=2.1.284
RUN npm install --prefix /opt/claude-code --no-audit --no-fund "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && cd /opt/claude-code && node node_modules/@anthropic-ai/claude-code/install.cjs \
    && /opt/claude-code/node_modules/.bin/claude --version
COPY claude-code /usr/local/bin/claude
# Claude Code's managed settings (the highest precedence; no caller flag, env or user settings file
# overrides them): always the operator's Claude subscription, at Anthropic. The wrapper drops
# ANTHROPIC_* too, but a caller that runs the binary directly would otherwise keep them: on
# 2026-10-14 Hermes ran /opt/claude-code/... with ANTHROPIC_BASE_URL at the stack's LiteLLM gateway
# and its own key, to put Claude Code on the local model, and spent 40 minutes on 401s.
COPY claude-code-managed-settings.json /etc/claude-code/managed-settings.json

# Codex CLI, pinned, for the codex skill, the same way: /opt/codex, run through the /usr/local/bin/codex
# wrapper on the operator's ChatGPT subscription (sign-in kept under the brain volume, see the
# wrapper). Its platform binary arrives as an npm optional dependency, so no install script runs.
# Same 14-day rule when bumping; never `codex update`.
ARG CODEX_VERSION=0.159.1
RUN npm install --prefix /opt/codex --no-audit --no-fund "@openai/codex@${CODEX_VERSION}" \
    && /opt/codex/node_modules/.bin/codex --version
COPY codex /usr/local/bin/codex
# Codex's admin-managed config, which outranks the user's config.toml and CLI overrides: always the
# ChatGPT subscription, and no shell snapshots (they record the environment, tokens included).
COPY codex-managed-config.toml /etc/codex/managed_config.toml

# What the agent does with Docker, in full: /usr/local/bin/docker (ahead of
# /usr/bin on PATH) appends one redacted JSON line per docker CLI call to a log, then runs the real
# CLI unchanged; /opt/ordo/docker_call_summary.py reads the log (docs/runbooks/bounded-hermes.md).
COPY docker-call-log /usr/local/bin/docker
# The Docker socket every client looks for is ops-controller's guarded one (agent.yaml `docker-guard`).
RUN ln -s /run/docker-guard/docker.sock /run/docker.sock
COPY scripts/docker_call_summary.py /opt/ordo/docker_call_summary.py

# The seed SOUL.md (execute, don't propose), copied into a home that has none on first boot.
COPY seed/SOUL.md /opt/ordo-seed/SOUL.md

# Vault federation: two-way sync of the memory files with the Obsidian vault (not SOUL.md)
# (introduced in #181; behavior in scripts/vault_federate.py's docstring).
COPY scripts/vault_federate.py /opt/ordo/vault_federate.py

# The stack's boot hook. s6-overlay runs /etc/cont-init.d/* in name order, as root, before the
# CMD: upstream's 01-hermes-setup (UID remap, ownership, seeding) first, then this one, which
# applies the stack's configuration. It is the only startup code this repo owns: there is no
# replacement entrypoint, and upstream's PID-1 init (s6) stays in charge of supervision and reaping.
# S6_BEHAVIOUR_IF_STAGE2_FAILS=2: a failing boot hook stops the container (s6-overlay's default is
# to log and start the CMD anyway, which would run a gateway with no model or secrets configured).
ENV S6_BEHAVIOUR_IF_STAGE2_FAILS=2
# Upstream's installed tree is never edited at run time: configuration, plugins and dependencies
# live in the home volume. ops-controller reports any change under it and Alertmanager pages
# (ImmutableFilesModified), because a hand-patched /opt/hermes is a hotfix the next recreate undoes.
LABEL ordo.immutable-paths="/opt/hermes"
# Hermes's managed scope (upstream's /etc/hermes/config.yaml): values laid over every home's
# config.yaml, the default home and each profile, which only root can change (`hermes config set`
# refuses them). It overrides two upstream defaults, because every version in this stack is pinned
# in the repo: plugins.auto_apply (on by default since Hermes 1.0.4: the gateway applies plugin
# updates unattended) is off, and security.require_https_downloads (off by default: Hermes's
# package manager accepts a plain-http npm mirror) is on. It also removes the `connections` toolset
# (its one tool, manage_connections, installs MCP servers into a home's mcp_servers and links
# hosted connector accounts): every MCP server goes through the model gateway, never into the
# agent itself. A managed list replaces a home's own agent.disabled_toolsets, so a toolset an
# operator wants off goes in managed-config.yaml too. Policy goes here and not in the boot
# hook: a value the hook writes into a home can be changed back by the agent, and a profile created
# while the container runs would not have it until the next boot.
# The guard hook (hermes_guard.py) runs before every terminal, execute_code, write_file and patch
# call and refuses a few mistakes the souls forbid in prose (its docstring lists them). fail_closed: a
# guard that crashes or times out refuses the call. hooks_auto_accept registers it in every home
# without a per-home approval the agent could revoke; it also accepts hooks a home declares itself,
# which run with the same rights as the agent's own terminal tool, so it grants nothing new.
COPY managed-config.yaml /etc/hermes/config.yaml
COPY hermes_guard.py /opt/ordo/hermes_guard.py
COPY secret-env.sh /opt/ordo/secret-env.sh
COPY ordo-init.sh /etc/cont-init.d/50-ordo
RUN chmod -R a+rX,go-w /opt/ordo /opt/ordo-skills /opt/ordo-seed /opt/hermes/plugins/ops-router \
    /opt/hermes/plugins/image_gen/comfyui /opt/hermes/plugins/vision-preview /opt/claude-code /opt/codex \
    && chmod 0755 /etc/cont-init.d/50-ordo /usr/local/bin/claude /usr/local/bin/codex /usr/local/bin/docker \
    && chmod 0644 /etc/claude-code/managed-settings.json /etc/codex/managed_config.toml /etc/hermes/config.yaml

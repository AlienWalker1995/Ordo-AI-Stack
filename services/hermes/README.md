# agent-hermes (the default Ordo agent)

The Hermes agent image, referenced by the Hermes agent manifest (`services/hermes/agent.yaml`) via
the `<project>/agent-<id>` convention as `ordo/agent-hermes`. With the
`hermes-dashboard` plugin on, the gateway in that container also serves the Hermes Webapp (the web
UI and the desktop apps' backend).

It is upstream's published `nousresearch/hermes-agent` image (pinned by digest) plus this stack's
layer: a boot hook (`ordo-init.sh`, run by upstream's s6 boot) that configures Hermes through its own
CLI, the `ops-router` and `vision-preview` plugins, the ComfyUI skill notes and the seed `SOUL.md`. Hermes itself is never
modified. It builds from this co-located context `services/hermes/`; project buildable image, so
`ordo preflight` reports a missing one as "build first".

## Image previews in the Webapp (`vision-preview`)

The Webapp reads files only under the Hermes home (`/opt/data`). When the agent runs
`vision_analyze` on a file elsewhere in the container, such as a mounted project, the chat cannot
load that path. The `vision-preview` plugin copies the image to
`<Hermes home>/cache/vision-previews/` (named by content hash, newest 200 kept) and adds the copy
to the tool result as `image_path`, which the Webapp reads first. It leaves URLs, files that are
not images, files over 25 MB and the multimodal result of a vision-capable main model alone, and
it does not widen what the Webapp may read. Chats from before it was enabled keep their broken
preview. Where the operator widened the Webapp's directory (`HERMES_DASHBOARD_FILES_ROOT`, see
`docs/hermes-agent.md`), an image inside it is not copied.

The boot hook enables it once per home: the default home and every profile under `profiles/`
(a profile keeps its own plugin list). A profile created later gets it at the next boot. A home
where it was disabled afterwards stays disabled.

## Build
```
ordo build agent
```

Referenced (not duplicated) - the Hermes build context + the operator's `data/` are the single
source of truth. Swapping the agent (see `../../docs/agents.md`) points the `agent` service at a
different image; the core stays agent-agnostic.

Runtime secrets (`OPS_CONTROLLER_TOKEN`, Discord/backup tokens) come from `secrets.env`, never baked.

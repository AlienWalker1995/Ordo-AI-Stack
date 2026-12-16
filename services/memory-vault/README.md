# mcpvault-mcp

MCP server that wraps [`@bitbonsai/mcpvault`](https://github.com/bitbonsai/mcpvault) to give
Hermes/agents read+write access to the stack's **shared markdown memory vault** (the same host dir
native Obsidian browses when opened at that path).

## Build

```sh
ordo build mcp-memory-vault
```

## Pins

- Base: `node:22-bookworm-slim` (digest-pinned in the Dockerfile).
- `@bitbonsai/mcpvault`: pinned via `MCPVAULT_VERSION` build arg (exact version, never `@latest`).
- `mcp-proxy==0.12.0` + `mcp==1.30.0` (the bridge; `mcp` is bounded on purpose, 2.x breaks
  `mcp-proxy`'s imports).

## How it's wired

This is a **long-lived compose service**, `mcp-memory-vault`, on the internal `ordo-mcp-net`
network, not a gateway-spawned stdio sibling. `mcpvault` speaks stdio only, so the image bridges it
to **streamable HTTP** with a pinned `mcp-proxy`:

```
CMD ["mcp-proxy", "--host", "0.0.0.0", "--port", "9000", "--stateless", "--pass-environment", "--", "node", "/usr/local/lib/node_modules/mcpvault-attach/attach-server.js", "/vault"]
```

`--stateless` is required because LiteLLM's outbound MCP client re-initialises per operation and
carries no session id; `--pass-environment` is required because `mcp-proxy` otherwise starts the
stdio child with an empty environment.

LiteLLM's MCP gateway on `model-gateway` dials `http://mcp-memory-vault:9000/mcp`. Registered by the
`memory-vault` `kind: mcp` plugin ([`plugin.yaml`](plugin.yaml)); `ordo render` emits it into
`out/model-gateway/mcp_servers.yaml` (the LiteLLM fragment its entrypoint merges) and
`out/mcp/servers.json` (the rendered server list - the native-mode checklist points operators at it).

## Vault mount (read-write)

The vault bind comes from the manifest's `volumes:`, compose-interpolated from
`${MEMORY_VAULT_PATH}` (rendered from `site.MEMORY_VAULT_PATH`) onto `/vault`. There is **no `:ro`
suffix**: the bind is read-write so `write_note`/`patch_note`/`delete_note` persist to disk. The
image command uses this vault directory. No placeholder substitution and no Docker socket
are involved.

## stdio hygiene / network

mcpvault only writes to stdout on `--version`/`--help` (early-exit paths never taken in normal
operation), so the stdio JSON-RPC channel `mcp-proxy` reads stays clean. It is pure-filesystem, and
the manifest's `network: internal` reflects that: only `model-gateway` can reach it and it can
reach nothing. The container is long-lived by construction, as a compose service.

## How the tools appear

LiteLLM namespaces tools `<litellm_name>-<tool>`, where `litellm_name` is the server id with
hyphens replaced by underscores. Hermes adds its own gateway prefix, so it sees
`gateway__memory_vault-read_note`, `gateway__memory_vault-write_note`, and so on.

## Trash / deletes

`delete_note` takes a per-call `trashMode` (`none` = permanent, `local` = `.trash/` inside the vault,
`system` = OS trash). There is no env to change the default, so agent guidance should pass
`trashMode: local` to keep deletes recoverable inside the vault rather than permanent.

## PNG publication

The gateway serves the attachment tools through `attach/attach-server.js` alongside the upstream
Memory Vault tools.

| Tool | Behavior |
| --- | --- |
| `write_attachment` | Checks a PNG against the supplied SHA-256 and atomically installs it in the attachment folder. A retry with identical bytes returns `identical`. An occupied path with different bytes raises an error. |
| `write_staged_attachment` | Reads `<sha256>.png` from the staging volume, verifies the digest, and uses the same atomic installation. |
| `read_attachment` | Returns the stored bytes and a server-computed SHA-256. Set `include_data: false` to return the digest and metadata only. |
| `read_note_exact` | Returns the original Markdown text, including frontmatter and line endings. |
| `change_note_if_equal` | Serializes cooperating note writes and replaces the text only if it equals `before`. A stale request returns `{changed: false}`. |

The publishing tools accept PNGs up to 5 MiB in `notes/resources/attachments/<leaf>.png`. The leaf
name uses letters, digits, hyphens, or underscores followed by `.png`. The gateway checks the
requested and resolved paths and refuses symlinked destinations. It writes and syncs a temporary
file in the same directory before installing the complete attachment.

The bridge caps request bodies at 4 MiB, which leaves just under 3 MiB for a base64-encoded PNG.
Set `site.MEMORY_VAULT_STAGE_VOLUME` to a dedicated external Docker volume for large screenshots.
Prepare the volume so the agent can write and the gateway can read. Ordo mounts `/vault-handoff`
with write access for the agent and read-only access for the gateway. Both services receive
`MCP_VAULT_STAGE_ROOT`.

The rendered inventory and the server's `tools/list` include `write_staged_attachment` when the volume
is configured. The other four operations work independently of the volume. Before installing a staged
file, the gateway checks the opened file's size, verifies its digest, and validates the PNG structure.

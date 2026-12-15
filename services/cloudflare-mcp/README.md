# cloudflare-mcp

A read-only view of a Cloudflare account for an agent behind the gateway: audit logs, members,
API tokens, DNS, WAF and firewall rules, Zero Trust, certificates, email routing. It is opt-in
(`default: false`): `plugins: auto` never enables it.

It is Cloudflare's own hosted MCP server (`https://mcp.cloudflare.com/mcp`). No container runs in
the stack: LiteLLM dials the URL and sends an API token as a bearer credential.

## Read-only by two locks

Neither lock is enough alone. Keep both.

1. **The gateway allowlist.** `allowed_tools` in `plugin.yaml` names the only tools LiteLLM lists
   and the only tools it will call. A call to any other tool is refused with 403 before it reaches
   Cloudflare.
2. **A read-only token.** The API token is created with read permissions only (below), so
   Cloudflare refuses a write whatever tool is called.

The server has no read-only mode of its own. Its default endpoint serves `search` and `execute`,
and `execute` runs any API call the token permits, so it is never allowed. The manifest dials
`?codemode=false`, where Cloudflare serves one tool per API method, and allows only tools that are
an HTTP GET upstream.

## Create the token

Cloudflare dashboard: **My Profile > API Tokens > Create Token**
([Create API token](https://developers.cloudflare.com/fundamentals/api/get-started/create-token/)).
An account-owned token (**Manage account > Account API tokens**) is accepted by the server too;
give it read access to the account so the server can find the account. The three `user_*` tools
read the signed-in user, so expect them to need a user token.

Pick one:

- **Simplest:** the **Read All Resources** template
  ([API token templates](https://developers.cloudflare.com/fundamentals/api/reference/template/)).
  It holds every read permission and no edit permission. The allowlist still limits what the agent
  can read.
- **Narrowest:** start from scratch and add only these permissions, each as **Read**
  ([API token permissions](https://developers.cloudflare.com/fundamentals/api/reference/permissions/)):

  | Scope | Permissions |
  |---|---|
  | Account | Account Settings, Access: Audit Logs, Zero Trust, Account WAF, Account Rulesets, Notifications, Cloudflare Tunnel, Email Routing Addresses |
  | Zone | Zone, DNS, Firewall Services, Zone WAF, Zone Settings, SSL and Certificates, Email Routing Rules, Workers Routes |
  | User | API Tokens |

  This list covers most of the allowlist, not provably all of it: Cloudflare maps each API method
  to permissions on its side, and a few tools (the account API token lists, the account-level
  email routing rules) want a permission of their own. A tool whose permission is missing answers
  with Cloudflare's refusal, which names the permission; add it as **Read**.

Never add an **Edit** permission. Do not set **Client IP Address Filtering**: the hosted server
does not support tokens that use it.

## Enable it

```sh
ordo secrets set CLOUDFLARE_API_TOKEN_READONLY --from-stdin
```

Add `cloudflare-mcp` to `plugins:` in `ordo.yaml`, then `ordo apply`. Without the secret the apply
is refused, naming it.

The token is a file secret of `model-gateway` only. It is in no rendered file and not in
`docker inspect`.

## Who can use it

Keys with `mcp_servers: all` (Hermes and the edge key) see the server once it is enabled. Tools
reach Hermes as `gateway__cloudflare-<tool>`.

## What it can read

| Area | Tools |
|---|---|
| Identity | `whoami`, `accounts_list`, `accounts_get` |
| People and credentials | `accounts_members_list`, `accounts_members_get`, `accounts_tokens_list`, `accounts_tokens_get`, `user_tokens_list`, `user_tokens_get` |
| Audit logs | `auditLogs_list`, `accounts_logs_audit_list`, `user_auditLogs_list` |
| Zones and DNS | `zones_list`, `zones_get`, `zones_settings_get`, `dns_records_list`, `dns_records_get`, `dns_dnssec_get` |
| WAF, firewall, findings | `rulesets_list`, `rulesets_get`, `rulesets_entrypoint_get`, `firewall_accessRules_list`, `firewall_lockdowns_list`, `firewall_uaRules_list`, `securityInsights_list` |
| Certificates | `ssl_certificatePacks_list`, `ssl_universal_settings_get` |
| Email routing | `emailRouting_settings_get`, `emailRouting_rules_listAccount`, `emailRouting_rules_catchAll_get`, `emailRouting_addresses_list` |
| Zero Trust | `zeroTrust_access_applications_list`, `zeroTrust_access_applications_get`, `zeroTrust_access_policies_list`, `zeroTrust_access_users_list`, `zeroTrust_access_users_failedLogins_list`, `zeroTrust_access_users_activeSessions_list`, `zeroTrust_access_logs_accessRequests_list`, `zeroTrust_access_serviceTokens_list`, `zeroTrust_devices_list`, `zeroTrust_gateway_rules_list`, `tunnels_list` |
| Notifications | `alerting_policies_list`, `alerting_history_list` |
| Workers | `workers_routes_list` |

The token lists return metadata (name, permissions, status), never a token's value.

## What it cannot do

- Change anything: no create, update, delete, purge, deploy or rotate tool is allowed.
- Run arbitrary API calls: `execute` and `search` are not allowed.
- Read anything outside the list above. Left out on purpose, although they are reads, are tools
  whose response can carry a credential: Logpush job destinations, notification webhooks, tunnel
  tokens, Worker script content and KV values. Analytics that Cloudflare serves through GraphQL
  are also out, because that is a POST.

## Changing the allowlist

Add a tool only when it is an HTTP GET upstream and carries `readOnlyHint: true` in Cloudflare's
generated tool sources (`src/generated/forge-mcp/` in
[cloudflare/mcp](https://github.com/cloudflare/mcp)); the list was checked against commit
`21f5794`. `tests/substrate/test_readonly_mcp_plugins.py` fails on a name that is not a `list` or
`get` method.

Cloudflare generates the tool names and can rename one. A renamed tool disappears from the gateway
until the list is updated; it never becomes a different tool.

## Notes

- The upstream tool listing in this mode is large (about 3,000 tools). LiteLLM filters it to the
  allowlist before a client sees it, but each listing is fetched in full, so the first call is
  slower than for other servers. The manifest sets a 120 second timeout.
- The gateway reaches `mcp.cloudflare.com` over the internet, from `model-gateway`.

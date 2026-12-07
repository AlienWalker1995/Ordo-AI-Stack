# Runbook: alerting (Prometheus rules, Alertmanager, Discord, dead-man switch)

The `monitoring` plugin evaluates alert rules in Prometheus and delivers them through Alertmanager:
every alert to the operator's Discord channel, and an always-firing `Watchdog` alert to an off-box
heartbeat check, so a dead box is noticed by something that is not on the box.

```
ops-controller GET /metrics ─┐
gpu-exporter, llama.cpp,     ├─> Prometheus ── rules ──> Alertmanager ─┬─> Discord webhook   (every alert but Watchdog)
model-gateway, alertmanager ─┘  (monitoring/prometheus)                └─> heartbeat URL     (Watchdog, every minute)
                                                                                  │
                                                           off-box check: no ping for 10 min -> it alerts you
```

| file | what it is |
|---|---|
| `monitoring/prometheus/rules/ordo-alerts.yml` | the alert rules, each with the live observation behind its threshold |
| `monitoring/prometheus/tests/ordo-alerts.test.yml` | `promtool test rules` cases: each alert replayed against series that must, or must not, fire it |
| `monitoring/alertmanager/alertmanager.yml` | routing, grouping, inhibition, the two receivers |
| `ordo/control/metrics.py` | ops-controller's `GET /metrics`: GPU lease, containers, disks, the edge certificate, the endpoint probes |
| `scripts/ci/check-monitoring-config.sh` | promtool + amtool from the pinned images; CI's `monitoring-config` job runs it |

## 1. Set the two delivery secrets (one-time)

Both are URLs with a token in them, so they are secrets in the secret store, delivered to
Alertmanager as read-only files. Neither blocks a bring-up, and `ordo doctor` fails until both are set.

**Discord webhook** (`ALERTMANAGER_DISCORD_WEBHOOK_URL`): in the Discord channel that should receive
alerts, open *Edit Channel > Integrations > Webhooks > New Webhook*, name it (for example
"Ordo alerts"), and *Copy Webhook URL*.

**Heartbeat check** (`ALERTMANAGER_HEARTBEAT_URL`): create a check on an off-box service that alerts
when pings stop, for example healthchecks.io (hosted or self-hosted somewhere other than this box):

- *Period*: 1 minute (Alertmanager pings every minute while the pipeline works).
- *Grace time*: 10 minutes (an `ordo apply` that recreates Prometheus or Alertmanager pauses the
  pings for a minute or two; ten minutes keeps that from paging you).
- Connect its notifications to somewhere that does not depend on this box (email, phone push, or
  the same Discord channel: Discord is off-box).
- Copy the check's ping URL.

Then, on the host, from the repo root:

```bash
ordo secrets set ALERTMANAGER_DISCORD_WEBHOOK_URL --from-stdin   # paste, then Ctrl-D
ordo secrets set ALERTMANAGER_HEARTBEAT_URL --from-stdin
ordo recreate --reading ALERTMANAGER_DISCORD_WEBHOOK_URL ALERTMANAGER_HEARTBEAT_URL   # what `set` prints
ordo doctor --source out/ordo.yaml    # "alerting: the Discord webhook and the heartbeat URL are set"
```

While either is blank, Alertmanager still runs: every delivery to that receiver fails (logged, and
counted in `alertmanager_notifications_failed_total`), and `ordo doctor` exits 1 with a finding that
names the key and what is missing. The dashboard's Overview shows the same finding.

## 2. Check it end to end

- The heartbeat check turns green within a minute of the recreate.
- Send a test alert to Discord (it resolves by itself after 5 minutes):

  ```bash
  docker exec ordo-alertmanager-1 amtool alert add AlertPipelineTest severity=warning \
    --annotation=summary="Test alert from the runbook" --alertmanager.url=http://localhost:9093
  ```

- Stop the heartbeat on purpose once, to see the off-box check alert:
  `docker stop ordo-alertmanager-1`, wait past the grace time, then `docker start ordo-alertmanager-1`.

## 3. The alerts

Thresholds come from 15 days of the live stack's own data (2026-09-29); each rule's comment says
what was observed.

| alert | severity | fires when |
|---|---|---|
| `Watchdog` | none | always (the heartbeat; never sent to Discord) |
| `DiskUsageHigh` | warning / critical | the Docker VM disk or the host disk is over 85% for 15 min / over 95% for 5 min |
| `ContainerRestartLoop` | critical | a service restarted 2+ times in 5 min, for 10 min (a loop still going) |
| `ContainerUnhealthy` | warning | a service's healthcheck is unhealthy for 10 min |
| `ImmutableFilesModified` | critical | a service's container has changed a file its image declares immutable (`LABEL ordo.immutable-paths`), for 2 min (today: the agent's /opt/hermes tree) |
| `ContainerExitedWithError` | critical | a service's container exited with a non-zero code, for 5 min (a finished one-shot exits 0; a GPU resident stopped for a lease is `GpuResidentEvictedLong`'s, not this) |
| `NetnsMemberDown` | critical | a service sharing another's network namespace is still down 5 min after the netns sweep |
| `ChatServedByCpuFallback` | warning | local-chat has been served by the CPU fallback for 2 min |
| `GpuLeasePastTtl` | critical | a GPU lease sits past its TTL for 5 min (the lease sweep is failing) |
| `GpuResidentEvictedWithoutLease` | critical | llama.cpp (or another resident) is evicted with no lease running or queued, for 10 min |
| `GpuResidentEvictedLong` | warning | a resident has been evicted for 2 hours (longest observed render: 54 min) |
| `InferenceEngineGpuDown` | critical | the GPU chat backend is unscrapable for 10 min and not evicted for a lease |
| `TargetDown` | warning | any other scrape target is down for 15 min |
| `ManagedContainerUnhealthy` | warning | a container of a project listed under `managed_projects:` in `ordo.yaml` has been unhealthy for 10 min |
| `ManagedContainerExitedWithError` | critical | a container of a managed project exited with a non-zero code, for 5 min |
| `MemoryAvailableLow` | warning / critical | under 10% of the machine's memory available for 5 min / under 5% for 2 min |
| `ProbeDown` | critical | an endpoint listed under `probes:` in `ordo.yaml` has not answered for 5 min (section 5) |
| `GpuTemperatureHigh` | warning / critical | a GPU at 80 C for 5 min / 88 C for 2 min (observed max: 65 C) |
| `GpuPowerAboveLimit` | warning | a GPU's 5-min average draw is over 1.05x its enforced power limit for 5 min |
| `TlsCertExpiring` | warning / critical | the edge certificate expires in under 14 / 3 days |
| `MetricsCollectorFailing` | warning | ops-controller cannot read one of its sources (docker, a disk, the certificate, the probe list) for 15 min |
| `AlertRuleEvaluationFailing` | warning | a rule failed to evaluate in the last 15 min |

Routing: one Discord message per alert name (grouped), repeated every 4 hours while critical and
every 12 hours while warning, plus one when it resolves. A critical alert inhibits the warning of the
same alert on the same target (the 95% disk alert replaces the 85% one).

## 4. Silence, change, validate

- **Silence** during planned work:
  `docker exec ordo-alertmanager-1 amtool silence add alertname=DiskUsageHigh --duration=2h --comment="cleanup" --alertmanager.url=http://localhost:9093`
- **Change a threshold or add a rule**: edit the rules file, add a case to the test file, and run
  `bash scripts/ci/check-monitoring-config.sh` (CI runs it too). Prometheus reads its config and rules
  at start, so apply a change with `ordo apply`: both declare these binds under `config_mounts:`, and the
  host's render labels them with their content digest (`ordo/render/bind_configs.py`), so an edited
  rule recreates prometheus (and `alertmanager.yml` alertmanager). A dashboard model switch never
  recreates a service for an edit the host has not applied.

## 5. Probe an endpoint outside the stack

The container alerts cover Ordo's own services. To hear about something else (a service in another
compose project, the storage host it mounts, a public URL), list it under `probes:` in `ordo.yaml`:

```yaml
probes:
  - name: media-server
    url: https://media.example.com/health   # an HTTP GET; any status under 400 is up
  - name: storage-nfs
    tcp: 192.0.2.10:2049                    # a TCP connect; an accepted connection is up
```

ops-controller probes each endpoint every 30 seconds (10 second timeout) and reports
`ordo_probe_up{probe="<name>"}`; `ProbeDown` fires when one has failed for 5 minutes. The list is
read on every round, so an edit needs no restart, and a malformed entry fails the load naming it.

The probes run from ops-controller, inside the stack's network, on purpose: an endpoint the host
reaches but the containers do not is down for every service that depends on it. When `ProbeDown`
fires, compare the two views:

```bash
curl -sS -m 10 -o /dev/null -w '%{http_code}\n' <url>                    # from the host
docker exec ordo-ops-controller-1 python -c "import socket; socket.create_connection(('<host>', <port>), 5)"
docker network ls --format '{{.Name}}' | xargs docker network inspect --format '{{.Name}} {{range .IPAM.Config}}{{.Subnet}}{{end}}'
```

Reachable from the host only means a route inside the Docker VM: a Docker network whose subnet
covers the endpoint's address takes its traffic. Remove that network, and keep the engine's
`default-address-pools` clear of the LAN's range so a new network cannot land there.

A probe proves the endpoint answers, not that it is healthy behind the port. For a service whose
health endpoint stays green while its storage hangs, probe the storage too.

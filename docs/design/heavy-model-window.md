# Smart chat model: a second GPU chat model, swapped in on demand

Status: built 2026-12-18 (steps 1-5); reworked 2026-12-19 so both chat models are residents of one
slot (step 7); validated live 2026-12-20 (step 6).

## What callers see

| Alias | Model | When the other model holds the GPU | Failover |
|---|---|---|---|
| `local-chat`, `local-chat-fast` | resident model (Qwen4 35B-A3B, NInfer) | the request waits; the smart model is swapped out | CPU model (render eviction, engine down) |
| `local-chat-smart` | smart model (NemoChonk Nano 95B-A7B, NInfer-all) | the request waits for the swap; the resident is swapped out | none: it waits |
| `local-chat-gpu`, `local-chat-cpu` | the two pins, unchanged | | none |

Reasoning effort is the caller's (Hermes profiles and tasks). The gateway passes `reasoning_effort`
through when the target model's template accepts the value and drops it otherwise, so the model uses
its own default instead of failing with 400. Accepted values come from the catalog:

| Model | Accepted `reasoning_effort` |
|---|---|
| Qwen4 | none, low, medium, high |
| NemoChonk | low, high, max |

The gateway effort tiers built earlier on this branch are removed.

## Why a swap, not two resident models

| | Qwen4 | NemoChonk | Box |
|---|---|---|---|
| VRAM | 30.8 GB (≥ ~23 shrunk) | 29.3 GB (≥ ~13 shrunk) | 31.8 GB card, 1 GB of it the embedder |
| RAM | ~19 GB pinned | 56.6 GB | 86 GB VM, ~11 GB the rest of the stack |
| Start to ready | 26.7 s | 26.1 s | |

## Requirements

1. A request for either model is always served eventually: neither side waits forever.
2. A swap never cuts off an answer in progress.
3. Alternating callers do not thrash the card: a model that was just swapped in keeps it for a
   minimum time while it has work.
4. Renders and other leases keep today's behaviour: a render evicts the resident and resident
   chat fails over to the CPU model. While the smart model holds the card, a render waits only for
   the smart answers already running (the operator's choice, 2026-12-18: never cut an answer); a
   render gate that gives up sooner (ComfyUI's, after 120 s) refuses it and the render is resubmitted.
5. Nothing ever puts two chat engines on the card at once.

## Mechanics

- **One slot, two residents.** Both chat models are residents of one slot on the card
  (`ordo/control/scheduler.py`). The fast model starts loaded, the smart one standby (it holds no VRAM).
  A swap (`POST /residents/swap` on ops-controller) stops the one that has the slot and starts the
  other. It is not a lease: nothing is running, queued or evicted afterwards, so nothing that reads the
  lease state (a deploy, an alert, the dashboard) takes a smart window for GPU work. A job (a render)
  evicts and restores whichever model has the slot, the same way for both. The scheduler's state file
  records which one has it, so a restarted ops-controller keeps the slot as it was.
- **Why not a lease (the first build).** The smart model first ran as a GPU lease that evicted the fast
  one. Every reader of the lease state then needed a special case: a deploy waited behind it for hours,
  the CPU-fallback alert fired while the smart model was answering on the GPU, and the dashboard showed
  the fast engine as evicted for work. Two chat models taking turns is one mechanism, not a job.
- **Smart engine:** `inference-engine-smart`, rendered from the `smart_model:` key in `ordo.yaml`, a
  standby resident of the fast engine's slot (`ordo/render/gpu.py`). Its container runs only while it
  has the slot: the broker brings the service up on a swap (`compose_up`, for services labelled
  `ordo.on-demand`) and stops it when the slot goes back.
- **Chat switch:** `chat-switch`, a proxy in front of both engines (`services/gpu-gate/chat_switch.py`,
  run from the gpu-gate image). The gateway reaches the resident model at `/resident/...` and the smart
  model at `/smart/...`. It is the only component that sees both models' traffic, so it owns the swap:
  - it counts in-flight requests per model (it is the proxy, so the count is exact);
  - a request for the model off the card waits. Once the model on the card has held it for the minimum
    hold, or has no work, the switch stops admitting new requests to it, lets in-flight ones finish,
    and asks ops-controller for the resident swap, then waits for the other engine's `/health`;
  - the smart model gives the slot back after the idle drain;
  - the same mechanism, two policies. The fast model has a CPU fallback, so a render evicts it at once.
    The smart model has none, so while it has the slot the switch holds it against eviction
    (`POST /residents/hold`, 30 s, renewed every 10 s, also while the engine loads). A hold ends on its
    own, so a dead switch cannot keep a render waiting;
  - other GPU work comes first: when ops-controller queues another job while the smart model has the
    slot (checked every 5 s on `GET /status`), the switch stops admitting smart requests, lets the
    running ones finish and gives the slot back to the fast model at once, without the minimum hold.
    The fast model is not loaded just to be evicted: it takes the slot already evicted, the job runs,
    and it starts when the job ends. Resident requests fail over to the CPU model meanwhile, and
    smart requests wait for the next swap;
  - reads (`GET`, such as `/v1/models`) never move the GPU;
  - a smart request while a render has the card: the smart model takes the slot and starts when the
    render ends. Resident requests get an immediate 503 meanwhile so the gateway's CPU failover serves
    them, as during any render;
  - ops-controller unreachable while the smart model has the slot (stopped or being recreated):
    a resident request is forwarded at once and fails over to the CPU model, as no chat request may
    need ops-controller to complete; the swap back is asked again until it lands;
  - a switch that starts puts the fast model back, whatever a previous one left;
  - a deploy takes the slot back first: `ordo deploy` asks the switch (`POST /_chat_switch/yield`) once
    the agent is idle. An idle smart model (nothing in flight or waiting, no request within the busy
    grace) gives the slot back at once; one in use keeps it and the deploy waits. A busy agent in a
    window is the agent's wait, which the deploy's agent drain ends.
- **Starts are refused, not raced.** A whole-stack bring-up while the smart model has the slot, and any
  start of the standby engine (`ordo apply`, `ordo up <service>`, ops-controller's own start routes),
  is refused: it would load both models on one card.

## Build notes (verified against the code, 2026-12-18)

- **Never two engines on the card.** Three layers keep anything but a resident swap from starting the
  smart engine:
  1. it is rendered `restart: "no"`, so `ordo apply` treats it as a one-shot job it never creates or
     starts, and removes only when stopped and stale (`ordo/render/changed_set.py`);
  2. a whole-stack `ordo up` names every service but the `ordo.on-demand` ones instead of starting
     everything (it still builds the smart engine's image and fetches its model);
  3. its launcher (`scripts/llamacpp/run-on-demand.sh`) loads the model only when ops-controller's
     unauthenticated `GET /lease` lists `inference-engine-smart` in `loaded_residents`; otherwise it
     exits 0 without loading, and it exits 1 when the state cannot be read.
- **Starting it.** `DockerBackend.start` does nothing for a service with no container, so the broker
  brings `ordo.on-demand` services up through `compose_up(service)`, on a swap and on a restore.
- **Eviction does not wait.** The broker stops an evicted resident at once, mid-answer, unless it is
  held. The chat switch is what drains in-flight requests before it asks for a swap.
- **Metrics.** `ordo_gpu_resident_standby` is 1 for the model that is stopped because the other has the
  slot; `ordo_gpu_resident_evicted` stays 0 for it. The engine-down and crashed-container alerts leave
  a standby engine alone, and the CPU-fallback alert fires only for a real eviction.
- **Effort.** LiteLLM's `drop_params` removes `reasoning_effort` for any model name it does not know as
  a reasoning model; the GPU entries list it in `allowed_openai_params`. `reasoning_effort_gate` keeps
  per alias only the values that alias's model accepts.
- **Gateway health probes.** Background probes run for `local-embed` only. A manual full `/health` from
  the LiteLLM UI probes `local-chat-smart` with a real completion and therefore swaps the GPU.

## Settings (chat-switch environment, defaults in the code)

| Setting | Variable | Default |
|---|---|---|
| minimum hold after a swap, while the model has work | `SWITCH_MIN_HOLD_S` | 5 minutes |
| a model still "has work" this long after its last request (a sequential caller's gap) | `SWITCH_BUSY_GRACE_S` | 2 minutes |
| smart idle drain | `SWITCH_SMART_IDLE_S` | 10 minutes |
| wait for the card when a smart request arrives during other GPU work | `SWITCH_GPU_WAIT_S` | 60 minutes (uncapped behind a `game-stream` lease) |
| how long a swap ops-controller cannot do yet is asked again before the smart request is refused | `SWITCH_SWAP_RETRY_S` | 60 seconds |
| one hold of the smart model (renewed at a third of it) | `SWITCH_HOLD_TTL_S` | 30 seconds |
| in-flight drain cap before a swap (a stuck request) | `SWITCH_DRAIN_CAP_S` | 20 minutes, then the swap proceeds |
| wait for an engine's `/health` after a swap | `SWITCH_READY_TIMEOUT_S` | 15 minutes |
| check for queued GPU work while the smart model has the slot | `SWITCH_QUEUE_POLL_S` | 5 seconds |

## Steps

1. Done: the NInfer-all backend and NemoChonk catalog entries.
2. Done: gateway effort pass-through with per-model accepted values; `local-chat-fast` as plain resident.
3. Done: render `smart_model:`, the dormant `inference-engine-smart`, the broker bringing it up on
   admission, the launcher guard.
4. Done: `chat-switch`, with tests for every rule above against the real scheduler and broker and
   stub engines (`tests/test_chat_switch.py`).
5. Done: gateway aliases through `chat-switch` (checked against the real gateway image), Hermes grant.
6. Done (2026-12-20): validated live, under the agent's real traffic on both models. See
   "Live validation" below.
7. Done (2026-12-19): both chat models are residents of one slot; the smart lease, and the special
   cases it needed in the deploy, the alerts and the dashboard, are gone.

## Live validation (2026-12-20)

Measured on the running stack with both models in use by the agent, after the shared-slot change
was deployed. A swap takes no GPU lease: the lease history gained no entry for any of them.

| Case | Result |
|---|---|
| Swap to the smart model | 21.6 to 43.1 s over 13 swaps, median 23.9 s; one more took 225 s waiting behind a GPU job |
| Swap back to the resident model | 30.6 to 37.1 s over 12 swaps, median 33.7 s |
| Resident request while the smart model is answering | the swap waited 42 s for the answer in progress and cut nothing off |
| Smart model idle and another caller waiting | given back before the 5 minute minimum hold, as designed (204 s) |
| Alternating callers | one swap every 2 to 6 minutes; each caller waits one swap, no faster thrash |
| GPU job while the resident model has the slot | lease granted 3 s after the submit; resident back 63 s later |
| GPU job while the smart model has the slot | lease granted 11 s after the submit (one answer finished first); the smart model was restored after the job, 78 s end to end |
| `chat-switch` restarted while the smart model has the slot | answering again after 50 s; the two models were never loaded together |

The GPU job was a CPU-only ComfyUI workflow submitted through the gate, so it took the real lease
path without loading the card.

Known costs, accepted:

- A `chat-switch` restart puts the resident model back first, so a waiting smart request pays one
  round trip (the 50 s above) where adopting the loaded model would cost nothing.
- The smart engine exits 137 on most stops: it is still unloading its weights when the stop's grace
  period ends. Nothing is lost, and `ordo doctor` does not count it as a failure.

# Smart chat model: a second GPU chat model, swapped in on demand

Status: built 2026-12-18 (steps 1-5); live validation pending (step 6).

## What callers see

| Alias | Model | When the other model holds the GPU | Failover |
|---|---|---|---|
| `local-chat`, `local-chat-fast` | resident model (Qwen4 35B-A3B, NInfer) | the request waits; the smart model is swapped out | CPU model (render eviction, engine down) |
| `local-chat-smart` | smart model (NemoChonk Nano 95B-A7B, NInfer-all) | the request waits for its lease; the resident is swapped out | none: it waits |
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

- **Smart engine:** `inference-engine-smart`, rendered from the `smart_model:` key in `ordo.yaml`. Its
  container exists only while its lease is held: when the scheduler admits the job id
  `inference-engine-smart` the broker brings the service up (`compose_up`, for services labelled
  `ordo.on-demand`), and when the lease ends it stops it; the resident is then restored as for any lease
  (`take_restorable`, only when the queue is empty).
- **Chat switch:** `chat-switch`, a proxy in front of both engines (`services/gpu-gate/chat_switch.py`,
  run from the gpu-gate image). The gateway reaches the resident model at `/resident/...` and the smart
  model at `/smart/...`. It is the only component that sees both models' traffic, so it owns the swap:
  - it counts in-flight requests per model (it is the proxy, so the count is exact);
  - a request for the model off the card waits. Once the model on the card has held it for the minimum
    hold, or has no work, the switch stops admitting new requests to it, lets in-flight ones finish,
    and swaps: to smart by taking the lease (then waiting for the engine's `/health`), to resident by
    releasing it (then waiting for the resident's `/health`);
  - the smart lease is released after the idle drain;
  - other GPU work comes first: when ops-controller queues another job while the smart model holds
    the card (checked every 5 s on `GET /status`), the switch stops admitting smart requests, lets the
    running ones finish and releases the lease at once, without the minimum hold. Resident requests
    then fail over to the CPU model at once while that work runs (the switch does not wait for the
    resident engine while other GPU work is queued or admitted), and smart requests wait behind it;
  - a deploy does not wait out a window: `ordo deploy` treats the smart lease as a chat model on the
    card, not a job. With only that lease held and the agent idle it asks the switch for the card back
    (`POST /_chat_switch/yield`): an idle smart model (nothing in flight or waiting, no request within
    the busy grace) gives it back at once, a smart model in use keeps it and the deploy waits. A busy
    agent in a window counts as the agent's wait, so the deploy's agent drain (new work paused after
    30 minutes) ends it. Any other lease still holds a deploy;
  - reads (`GET`, such as `/v1/models`) never move the GPU;
  - while the scheduler has queued the smart lease behind other work (a render, which has evicted the
    resident), resident requests get an immediate 503 so the gateway's CPU failover serves them, as
    during any render. An immediate admission (the usual case) does not trigger this;
  - ops-controller unreachable while the smart model holds the card (stopped or being recreated):
    a resident request is forwarded at once and fails over to the CPU model, as no chat request may
    need ops-controller to complete; the release is retried until it lands, then the resident returns.
    The lease is heartbeated while an engine loads, too;
  - when something else evicted the resident engine, resident requests are forwarded, fail fast
    against the stopped engine, and fail over to the CPU model, as without the switch.
- **Lease client:** the switch imports the gpu-gate's `Residency` (acquire with withdraw-on-timeout,
  heartbeat with re-file on 404, stranded-lease release at startup), so there is one lease client.

## Build notes (verified against the code, 2026-12-18)

- **Never two engines on the card.** Three layers keep anything but the lease from starting the smart
  engine:
  1. it is rendered `restart: "no"`, so `ordo apply` treats it as a one-shot job it never creates or
     starts, and removes only when stopped and stale (`ordo/render/changed_set.py`);
  2. a whole-stack `ordo up` names every service but the `ordo.on-demand` ones instead of starting
     everything (it still builds the smart engine's image and fetches its model);
  3. its launcher (`scripts/llamacpp/run-on-demand.sh`) loads the model only when ops-controller's
     unauthenticated `GET /lease` lists `inference-engine-smart` in `running_jobs`; otherwise it exits
     0 without loading, and it exits 1 when the lease state cannot be read.
- **Starting it on admission.** `DockerBackend.start` does nothing for a service with no container, so
  the broker brings `ordo.on-demand` services up through `compose_up(service)` when their job is admitted.
- **Eviction does not wait.** The broker stops an evicted resident at once, mid-answer. The chat switch
  is what drains in-flight requests before it files the smart lease.
- **Effort.** LiteLLM's `drop_params` removes `reasoning_effort` for any model name it does not know as
  a reasoning model; the GPU entries list it in `allowed_openai_params`. `reasoning_effort_gate` keeps
  per alias only the values that alias's model accepts.
- **Gateway health probes.** Background probes run for `local-embed` only. A manual full `/health` from
  the LiteLLM UI probes `local-chat-smart` with a real completion and therefore swaps the GPU.

## Settings (chat-switch environment, defaults in the code)

| Setting | Variable | Default |
|---|---|---|
| minimum hold after a swap, while the model has work | `SWITCH_MIN_HOLD_S` | 5 minutes |
| a model still "has work" this long after its last request (a sequential caller's gap) | `SWITCH_BUSY_GRACE_S` | 30 seconds |
| smart idle drain | `SWITCH_SMART_IDLE_S` | 10 minutes |
| smart lease acquire timeout | `ORDO_LEASE_ACQUIRE_TIMEOUT_S` | 60 minutes |
| in-flight drain cap before a swap (a stuck request) | `SWITCH_DRAIN_CAP_S` | 20 minutes, then the swap proceeds |
| wait for an engine's `/health` after a swap | `SWITCH_READY_TIMEOUT_S` | 15 minutes |
| check for queued GPU work while holding the smart lease | `SWITCH_QUEUE_POLL_S` | 5 seconds |

## Steps

1. Done: the NInfer-all backend and NemoChonk catalog entries.
2. Done: gateway effort pass-through with per-model accepted values; `local-chat-fast` as plain resident.
3. Done: render `smart_model:`, the dormant `inference-engine-smart`, the broker bringing it up on
   admission, the launcher guard.
4. Done: `chat-switch`, with tests for every rule above against a stub ops-controller and engines
   (`tests/test_chat_switch.py`).
5. Done: gateway aliases through `chat-switch` (checked against the real gateway image), Hermes grant.
6. To do: validate live, under real swaps: smart request with resident busy (no answer cut off),
   resident request during a smart window, alternating callers (no thrash), a render during each
   state, `chat-switch` restart mid-window. Record the numbers here.

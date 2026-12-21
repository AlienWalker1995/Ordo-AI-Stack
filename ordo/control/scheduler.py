"""GPU scheduler — the decision engine that replaced the reactive guardian.

The old reactive guardian let ComfyUI evict llama.cpp and raced to recover (VRAM leaks,
deadlocks). Instead, all GPU work requests capacity here. Policy (from the architecture
decisions):

  - FIFO admission — no priority, no preemption of a running job.
  - Co-run when it fits — the queue head is admitted concurrently with running jobs whenever
    it fits in free VRAM (declared footprint), so a small chat job slips beside a media render
    instead of waiting. This kills the starvation cliff.
  - Per-item batches — a batch is many small entries, not one blocking monolith, so other work
    (chat) can interleave between items.
  - No eviction of RUNNING jobs (they run to completion); idle *cached* models are LRU-evictable
    to reclaim VRAM (modeled via `unload_idle`).
  - RESTORE evicted residents on completion — a media job that evicted the resident LLM (to free
    VRAM) gets that resident RESTARTED once the GPU-heavy work drains. This is the "media lease"
    contract: a lease STOPS the resident for the job's duration and the scheduler RESTORES it when
    the lease ends. Restoration is deferred until the queue drains below the resident's footprint
    (no thrash between back-to-back renders), and a per-job lease TTL auto-completes a stranded job
    so a crashed client can NEVER permanently kill the resident (V1's fatal flaw).

This module is the pure decision logic; a thin process broker (start/stop containers) drives it
against real processes (see broker.py). The broker does all container start/stop; the scheduler
only ever DECIDES which residents to evict and which to restore.
"""
from __future__ import annotations

import dataclasses
import functools
import itertools
import threading

# A lease with an unknown/zero estimate still gets a hard cap so a stranded job (crashed client
# that never POSTs /jobs/complete) can't hold the resident down forever. The TTL for a job with a
# known estimate is est_seconds * LEASE_TTL_EST_MULT; both are clamped to LEASE_TTL_MAX_SECONDS.
DEFAULT_LEASE_TTL_SECONDS = 1800.0  # 30 min — cap for a job with no estimate
LEASE_TTL_EST_MULT = 2.0           # a job may legitimately run up to ~2x its estimate
LEASE_TTL_MAX_SECONDS = 3600.0     # absolute ceiling — no lease outlives this

# Renewable leases: a client that HEARTBEATS proves liveness, so its lease is extended past the
# estimate-based caps above (those defend against clients that never call /jobs/complete — a
# heartbeating client that dies simply stops beating and is swept within HEARTBEAT_TTL_SECONDS).
# This is what lets a multi-hour job (LoRA training) hold a lease without weakening self-heal.
HEARTBEAT_TTL_SECONDS = 900.0


def _locked(method):
    """Run `method` holding the scheduler's lock (see Scheduler.__init__)."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


@dataclasses.dataclass
class Job:
    id: str
    vram_gb: float
    kind: str = "generic"  # chat | media | batch_item
    est_seconds: float = 0.0  # estimated duration (0 = unknown); drives the busy-ETA + lease TTL


class Scheduler:
    def __init__(
        self,
        total_vram_gb: float,
        lease_ttl_default: float = DEFAULT_LEASE_TTL_SECONDS,
        lease_ttl_max: float = LEASE_TTL_MAX_SECONDS,
        heartbeat_ttl: float = HEARTBEAT_TTL_SECONDS,
    ):
        self.total_vram_gb = float(total_vram_gb)
        self.lease_ttl_default = float(lease_ttl_default)
        self.lease_ttl_max = float(lease_ttl_max)
        self.heartbeat_ttl = float(heartbeat_ttl)
        # Several threads use one scheduler: the lease-sweep thread ticks and sweeps it, and the API
        # serves each request on a worker thread (ControlPlane.app). Every public method holds this
        # lock, so a read never sees a half-applied transition (or a dict changing size mid-iteration)
        # and two transitions never interleave. It guards memory only and is never held across I/O;
        # the broker serializes the docker side of a transition with its own operation lock.
        # Reentrant because public methods call each other (pump reads free_vram_gb).
        self._lock = threading.RLock()
        self._queue: list[Job] = []
        self._running: dict[str, Job] = {}
        self._elapsed: dict[str, float] = {}      # running job id -> seconds elapsed
        self._deadline: dict[str, float] = {}     # running job id -> clock time its lease expires
        self._started: dict[str, float] = {}      # running job id -> clock time it was admitted
        self._clock: float = 0.0                  # monotonic-ish clock advanced by tick()
        self._idle_cached: dict[str, float] = {}  # id -> vram held by an idle/cached model
        self._evicted: dict[str, float] = {}      # resident id -> vram it held (stopped, awaiting restore)
        self._stopping: set[str] = set()          # evicted, container not yet confirmed stopped
        # Residents stopped by choice: another resident has their slot on the card (the fast and the
        # smart chat model share one). They hold no VRAM and are never restored on their own; only
        # swap_residents moves one back. id -> the vram it holds when loaded.
        self._standby: dict[str, float] = {}
        # The residents the render starts stopped. Not saved: every start registers them again.
        self._standby_by_default: set[str] = set()
        self._busy_until: dict[str, float] = {}   # idle-cached resident id -> clock time its hold ends
        self._lru = itertools.count()             # recency counter for cached models
        self._lru_order: dict[str, int] = {}
        self._rejected: list[str] = []            # too-big jobs (can never run on this card)

    # --- introspection ---
    @property
    @_locked
    def running_ids(self) -> list[str]:
        return list(self._running)

    @property
    @_locked
    def queued_ids(self) -> list[str]:
        return [j.id for j in self._queue]

    @property
    @_locked
    def idle_cached(self) -> dict[str, float]:
        return dict(self._idle_cached)

    @_locked
    def confirm_stopped(self, resident: str) -> None:
        """The broker saw `resident`'s container stopped: its VRAM is really free now."""
        self._stopping.discard(resident)

    @property
    @_locked
    def evicted_residents(self) -> dict[str, float]:
        """Residents the scheduler has STOPPED to free VRAM and will restore when work drains."""
        return dict(self._evicted)

    @property
    @_locked
    def standby_residents(self) -> dict[str, float]:
        """Residents stopped because another resident has their slot (id -> vram when loaded)."""
        return dict(self._standby)

    @property
    @_locked
    def used_vram_gb(self) -> float:
        # Evicted residents hold NO VRAM (they're stopped) — only running jobs + still-cached idles.
        return sum(j.vram_gb for j in self._running.values()) + sum(self._idle_cached.values())

    @property
    @_locked
    def free_vram_gb(self) -> float:
        return self.total_vram_gb - self.used_vram_gb

    # --- lifecycle ---
    @_locked
    def submit(self, job: Job) -> bool:
        """Queue a residency request. IDEMPOTENT on job id — returns False for a duplicate.

        A residency request is identity-based: `gate-comfyui` means "ComfyUI holds the card",
        and five copies of it are not five requests, they are one asked five times. Without this
        guard a client that re-asks (a gate whose acquire timed out and is retried, a heartbeat
        re-acquire after the controller restarted) silently stacks duplicates in the queue; each
        one is later admitted in turn and evicts the resident LLM for work nobody is waiting on.
        Observed live 2026-08-10: seven `gate-comfyui` entries queued behind one running job.
        """
        if job.id in self._running or any(j.id == job.id for j in self._queue):
            return False
        self._queue.append(job)
        return True

    @_locked
    def cache_idle(self, model_id: str, vram_gb: float) -> None:
        """A model loaded but not actively serving — reclaimable via LRU eviction.

        Registering the resident LLM here at startup is what lets a media job evict it: without a
        cached entry the scheduler thinks the whole card is free and never frees the LLM's VRAM.
        Re-calling this after a restore re-arms the resident as evictable for the next lease.
        """
        self._idle_cached[model_id] = vram_gb
        self._lru_order[model_id] = next(self._lru)
        # a re-cached resident is no longer "evicted/pending restore"
        self._evicted.pop(model_id, None)

    @property
    @_locked
    def displaced_residents(self) -> list[str]:
        """The residents that are standby now and are not by default: another resident has their slot
        (the smart chat model has the fast one's). A whole-stack start would bring them up beside it."""
        return sorted(set(self._standby) - self._standby_by_default)

    @_locked
    def register_standby(self, model_id: str, vram_gb: float) -> None:
        """A resident that starts out stopped: another resident has its slot. Startup registers the
        render's standby residents here; swap_residents is what loads one."""
        self._standby[model_id] = float(vram_gb)
        self._standby_by_default.add(model_id)

    @_locked
    def swap_residents(self, activate: str, replacing: str) -> str:
        """Give `replacing`'s slot on the card to the standby resident `activate`. Not a lease:
        afterwards the card holds a resident exactly as before, and a job evicts and restores
        whichever resident has the slot.

        Returns what the broker must do:
          "swapped"   `replacing` was loaded: stop it, then start `activate`;
          "deferred"  other work has the card or is queued for it: stop `replacing` if it is still
                      loaded, and start nothing. `activate` waits for the restore in its place and
                      starts when that work drains;
          "already"   `activate` has the slot and `replacing` is the standby one: nothing to do;
          "no-room"   `activate` does not fit beside the work running now: nothing changed.
        """
        if activate not in self._standby:
            if replacing in self._standby and (activate in self._idle_cached or activate in self._evicted):
                return "already"
            raise ValueError(f"'{activate}' is not a standby resident")
        vram = self._standby[activate]
        if replacing in self._idle_cached:
            if self._queue:
                # Work is waiting for the card (it was waiting for `replacing` to finish an answer).
                # Loading `activate` only to evict it for that work would cost a model load for
                # nothing: it takes the slot already evicted, and starts when the work drains.
                self._standby[replacing] = self._idle_cached.pop(replacing)
                self._lru_order.pop(replacing, None)
                self._busy_until.pop(replacing, None)
                del self._standby[activate]
                self._evicted[activate] = vram
                return "deferred"
            if vram > self.free_vram_gb + self._idle_cached[replacing]:
                return "no-room"
            self._standby[replacing] = self._idle_cached.pop(replacing)
            self._lru_order.pop(replacing, None)
            self._busy_until.pop(replacing, None)
            del self._standby[activate]
            self.cache_idle(activate, vram)
            return "swapped"
        if replacing in self._evicted:
            self._standby[replacing] = self._evicted.pop(replacing)
            del self._standby[activate]
            self._evicted[activate] = vram
            return "deferred"
        raise ValueError(f"'{replacing}' is not a resident on the card")

    @_locked
    def hold_resident(self, model_id: str, ttl_seconds: float) -> bool:
        """Keep a loaded resident from being evicted for `ttl_seconds`: it is answering a request
        that nothing else can answer, and queued work waits for it. The hold ends on its own, so a
        holder that died cannot keep work off the card; a live holder renews it. False when the
        resident is not loaded (evicted, standby or unknown): there is nothing to hold."""
        if model_id not in self._idle_cached:
            return False
        self._busy_until[model_id] = self._clock + float(ttl_seconds)
        return True

    def _busy(self, model_id: str) -> bool:
        return self._busy_until.get(model_id, 0.0) > self._clock

    @_locked
    def update_resident_footprints(self, footprints: dict[str, float],
                                   standby: dict[str, float] | None = None) -> dict[str, tuple[float, float]]:
        """Adopt the VRAM the current render declares for each resident. Returns {resident: (old, new)}
        for every one that changed (old 0.0 for a resident this scheduler did not hold).

        An idle-cached resident keeps its place in the LRU order; an evicted one keeps waiting for
        its restore, now measured at its new size. A resident the render declares that this
        scheduler does not hold at all is registered as idle-cached, the way startup registers it.
        A loaded resident the render no longer declares is left as it is: the apply that removed it
        stops its container, and nothing here can tell whether that has happened yet. Slot holders
        are the exception: when the reclaim below fires (no holder of the old default set is
        declared any more), a holder the render declares nowhere comes off the books too, so the
        resident taking the slot back is not counted against a ghost.

        `standby` are the residents the render starts stopped (they share another resident's slot).
        The render only says how a slot starts: a resident this scheduler already holds keeps its
        place (loaded, evicted or standby) and only its size is updated, whichever dict names it.
        A STANDBY entry the render declares nowhere is dropped instead: removing `smart_model:` and
        re-rendering must leave no ghost behind. And a displaced resident whose slot holder(s) the
        render declares nowhere reclaims its own slot: it is loaded again, the way the render's
        default would have it, rather than waiting for a swap that can no longer come.
        """
        changed: dict[str, tuple[float, float]] = {}
        if standby is not None:
            declared = set(footprints) | set(standby)
            holders = self._standby_by_default      # who held slots before this adoption
            self._standby_by_default = set(standby)
            for resident in list(self._standby):
                if resident in declared or resident in self._idle_cached \
                        or resident in self._running or resident in self._evicted:
                    continue                        # declared, or loaded anyway: left as it is
                changed[resident] = (self._standby.pop(resident), 0.0)
            if not (holders & declared):
                # Nobody the old render started stopped is declared any more: no resident can hold
                # a slot from another, so every displaced resident takes its own place back.
                for holder in sorted(holders - declared):
                    # The removed holder comes off the books too: the apply that removed it stopped
                    # its container, and keeping its VRAM would count the reclaimed resident against
                    # a ghost (two chat models' footprints on a card that holds one).
                    self._idle_cached.pop(holder, None)
                    self._lru_order.pop(holder, None)
                    self._busy_until.pop(holder, None)
                    self._evicted.pop(holder, None)
                for resident in list(self._standby):
                    if resident in self._standby_by_default:
                        continue                    # the render starts it stopped: stays standby
                    self.cache_idle(resident, self._standby.pop(resident))
        for resident, vram in (standby or {}).items():
            vram = float(vram)
            if resident not in self._idle_cached and resident not in self._evicted and resident not in self._standby:
                self._standby[resident] = vram
                changed[resident] = (0.0, vram)
        for resident, vram in {**footprints, **(standby or {})}.items():
            vram = float(vram)
            if resident in self._standby:
                old = self._standby[resident]
                if old != vram:
                    self._standby[resident] = vram
                    changed.setdefault(resident, (old, vram))
            elif resident in self._idle_cached:
                old = self._idle_cached[resident]
                if old != vram:
                    self._idle_cached[resident] = vram
                    changed[resident] = (old, vram)
            elif resident in self._evicted:
                old = self._evicted[resident]
                if old != vram:
                    self._evicted[resident] = vram
                    changed[resident] = (old, vram)
            else:
                self._idle_cached[resident] = vram
                self._lru_order[resident] = next(self._lru)
                changed[resident] = (0.0, vram)
        return changed

    def _lease_ttl(self, job: Job) -> float:
        """The hard cap after which a lease is force-completed (self-healing against a stranded job)."""
        base = job.est_seconds * LEASE_TTL_EST_MULT if job.est_seconds > 0 else self.lease_ttl_default
        return min(base, self.lease_ttl_max)

    def _unload_lru_until(self, need_gb: float) -> list[str]:
        """Evict idle cached models (LRU first) until `need_gb` would fit. Returns evicted ids.

        Evicted residents move to `_evicted` (tracked with their footprint) so the broker can
        RESTART them once the GPU-heavy work drains — the missing half of the media-lease contract.
        """
        evicted = []
        while self.free_vram_gb < need_gb:
            # A held resident is answering a request nothing else can answer: it is not a victim
            # until its hold runs out (hold_resident), and the job waits at the head of the queue.
            victims = [m for m in self._idle_cached if not self._busy(m)]
            if not victims:
                break
            victim = min(victims, key=lambda m: self._lru_order.get(m, 0))
            held = self._idle_cached.pop(victim, 0.0)
            self._lru_order.pop(victim, None)
            self._busy_until.pop(victim, None)
            self._evicted[victim] = held
            self._stopping.add(victim)
            evicted.append(victim)
        return evicted

    @_locked
    def pump(self) -> tuple[list[str], list[str]]:
        """Admit queue-head jobs while the head fits (co-run). FIFO: a non-fitting head blocks.

        Returns (admitted_ids, evicted_idle_ids).
        """
        admitted: list[str] = []
        evicted: list[str] = []
        while self._queue:
            head = self._queue[0]
            if head.vram_gb > self.total_vram_gb:
                # Can NEVER fit on this GPU. Rejecting it instead of blocking is the fix for a
                # real starvation bug: a too-big head would otherwise stall every smaller job
                # queued behind it forever. Then keep pumping the rest.
                self._queue.pop(0)
                self._rejected.append(head.id)
                del self._rejected[:-50]  # bound: append-only for process lifetime otherwise (audit P3-16)
                continue
            if head.vram_gb > self.free_vram_gb:
                # try reclaiming idle cached VRAM before giving up (LRU evict, not preemption)
                evicted += self._unload_lru_until(head.vram_gb)
            if head.vram_gb <= self.free_vram_gb:
                job = self._queue.pop(0)
                self._running[job.id] = job
                self._elapsed[job.id] = 0.0
                self._deadline[job.id] = self._clock + self._lease_ttl(job)
                self._started[job.id] = self._clock
                admitted.append(job.id)
            else:
                break  # strict FIFO — head waits for a running job to complete
        return admitted, evicted

    def _restorable_residents(self) -> list[str]:
        """Which evicted residents can be restored NOW without immediately re-evicting them.

        No-thrash rule: only restore a resident once its footprint fits in the CURRENTLY-free VRAM
        AND no queued job is waiting on VRAM. This defers restoration until the media queue drains
        below the resident's footprint, so back-to-back renders don't flap the resident on and off.
        Restores largest-first (the resident LLM is the big one) and stops as soon as the next one
        wouldn't fit, re-checking against a running free-VRAM tally.
        """
        if any(j.vram_gb > self.free_vram_gb for j in self._queue):
            # a job is still waiting on VRAM — do not restore into contention
            return []
        if self._queue:
            # queued work exists that DOES fit (will be admitted next pump) — let it run first;
            # restoring now would just get re-evicted. Wait until the queue is empty.
            return []
        free = self.free_vram_gb
        restore: list[str] = []
        for rid in sorted(self._evicted, key=lambda r: self._evicted[r], reverse=True):
            if self._evicted[rid] <= free:
                restore.append(rid)
                free -= self._evicted[rid]
        return restore

    @_locked
    def take_restorable(self) -> dict[str, float]:
        """Pop + return the residents that should be restarted now (id -> vram). Broker starts them.

        The scheduler immediately re-accounts their VRAM as idle-cached (they'll be resident again),
        so a follow-up pump sees the card as it will actually be. Idempotent when nothing is due.
        """
        due = self._restorable_residents()
        out: dict[str, float] = {}
        for rid in due:
            held = self._evicted.pop(rid, 0.0)
            out[rid] = held
            self.cache_idle(rid, held)
        return out

    @_locked
    def complete(self, job_id: str) -> None:
        """Give up residency — whether it was granted or still WAITING to be granted.

        Withdrawing a queued request matters as much as releasing a running one. A client that
        stops waiting (a gate whose submitter gave up after the acquire timeout, a cancelled
        batch) previously left its request in the queue forever: it would be admitted later,
        evict the resident LLM, and hold the card for work that no longer exists — with nothing
        to heartbeat it and nothing to complete it, so only the TTL would ever clear it.
        Draining the queue entry here makes "I no longer want the GPU" mean exactly that.
        """
        self._queue = [j for j in self._queue if j.id != job_id]
        self._running.pop(job_id, None)
        self._elapsed.pop(job_id, None)
        self._deadline.pop(job_id, None)
        self._started.pop(job_id, None)

    @_locked
    def heartbeat(self, job_id: str) -> bool:
        """Renew a running job's lease: deadline moves to now + heartbeat_ttl (liveness-based).

        Deliberately NOT capped by lease_ttl_max — the cap defends against clients that never
        complete, and a heartbeating client re-proves liveness on every beat. Returns False (and
        changes nothing) for a job that isn't running, so a client can detect a lost lease (e.g.
        across an ops-controller restart) and re-acquire.
        """
        if job_id not in self._running:
            return False
        self._deadline[job_id] = self._clock + self.heartbeat_ttl
        return True

    @_locked
    def sweep_expired_leases(self) -> list[str]:
        """Force-complete any running job whose lease TTL has elapsed. Returns the swept ids.

        This is the self-heal: a crashed client that never calls /jobs/complete would otherwise
        strand its lease and keep the resident evicted forever (V1's fatal deadlock). After the TTL
        the scheduler completes the job itself; the broker then restores the resident on the next
        reconcile. Driven by the clock that tick() advances.
        """
        expired = [jid for jid, dl in self._deadline.items() if self._clock >= dl]
        for jid in expired:
            self.complete(jid)
        return expired

    # --- durable state (the shell writes it to disk; see scheduler_state.py) ---
    @_locked
    def snapshot(self) -> dict:
        """The lease and eviction state a restart must not lose.

        Times are relative to this scheduler's clock ("expires in N seconds", "held for N
        seconds"): the scheduler has no wall clock, so the shell converts them to wall-clock
        instants when it writes the file and back when it reads it. Idle-cached residents are
        not included: the next process registers them from the render it runs.
        """
        return {
            "running": [
                {"id": job.id, "vram_gb": job.vram_gb, "kind": job.kind, "est_seconds": job.est_seconds,
                 "lease_remaining_s": self._deadline.get(job.id, self._clock) - self._clock,
                 "held_s": self._clock - self._started.get(job.id, self._clock)}
                for job in self._running.values()
            ],
            "queued": [
                {"id": job.id, "vram_gb": job.vram_gb, "kind": job.kind, "est_seconds": job.est_seconds}
                for job in self._queue
            ],
            "evicted": dict(self._evicted),
            # Which residents were stopped for another one's slot. A resident the render starts as
            # standby that is not listed here had the slot (loaded or evicted) when this was saved.
            "standby": dict(self._standby),
            "rejected": list(self._rejected),
        }

    @_locked
    def load_snapshot(self, snap: dict) -> None:
        """Adopt the state a previous process saved. Call once, at startup, after the residents
        are registered and before anything is served.

        An evicted resident leaves the idle-cached set (it is stopped, so it holds no VRAM) and
        waits for the usual restore-on-drain. A running lease keeps its remaining TTL; one that
        ran out while the process was down has a deadline in the past, and the next sweep
        completes it.

        Standby residents are adopted as saved: one the render starts as standby that the saved
        state does not list had the slot, so it is loaded (or evicted, when the state says so) and
        the resident it replaced is the standby one. A state file from before standby residents has
        no such list, and the render's defaults stand. A saved name the render declares nowhere —
        a standby or an evicted one — is ignored, and so is every saved standby name when the
        render declares no standby resident at all: with nobody to hold a slot from anyone, the
        residents stay as the render registered them (a removed smart model must not be re-adopted
        as a ghost across a restart, on either route).
        """
        declared = (set(self._standby_by_default) | set(self._idle_cached)
                    | set(self._standby))       # what this startup's render registered
        if "standby" in snap:
            saved = {resident: float(vram) for resident, vram in snap["standby"].items()}
            if self._standby_by_default:
                for resident in [r for r in self._standby if r not in saved]:
                    self.cache_idle(resident, self._standby.pop(resident))
                for resident, vram in saved.items():
                    if resident not in declared:
                        continue                    # a model the render no longer declares
                    self._idle_cached.pop(resident, None)
                    self._lru_order.pop(resident, None)
                    self._standby[resident] = vram
        for resident, vram in snap["evicted"].items():
            if resident not in declared:
                continue                            # a model the render no longer declares
            self._idle_cached.pop(resident, None)
            self._lru_order.pop(resident, None)
            self._evicted[resident] = float(vram)
        for item in snap["running"]:
            job = Job(item["id"], float(item["vram_gb"]), item["kind"], float(item["est_seconds"]))
            held = max(0.0, float(item["held_s"]))
            self._running[job.id] = job
            self._elapsed[job.id] = held
            self._started[job.id] = self._clock - held
            self._deadline[job.id] = self._clock + float(item["lease_remaining_s"])
        for item in snap["queued"]:
            self.submit(Job(item["id"], float(item["vram_gb"]), item["kind"], float(item["est_seconds"])))
        self._rejected = list(snap["rejected"])[-50:]

    @_locked
    def hold_residents_for_recovery(self, residents: list[str], job_id: str, ttl_seconds: float) -> None:
        """Mark `residents` evicted and hold their VRAM under a synthetic lease `job_id`.

        Used when the saved state is unreadable: a stopped resident may have been evicted for a
        render that is still running, so restoring it could put two tenants on one card. The
        synthetic lease reserves the resident's footprint, which is what blocks the restore; it
        needs no client, and it expires after `ttl_seconds` like any stranded lease. A live
        holder whose heartbeat is refused re-files its request and keeps the resident evicted
        past that point.
        """
        moved = [resident for resident in residents if resident in self._idle_cached]
        if not moved:
            return
        for resident in moved:
            self._lru_order.pop(resident, None)
            self._evicted[resident] = self._idle_cached.pop(resident)
        job = Job(job_id, sum(self._evicted[resident] for resident in moved), "recovery")
        self._running[job.id] = job
        self._elapsed[job.id] = 0.0
        self._started[job.id] = self._clock
        self._deadline[job.id] = self._clock + float(ttl_seconds)

    @_locked
    def tick(self, dt_seconds: float) -> None:
        """Advance elapsed time for running jobs (drives the ETA) and the lease clock."""
        self._clock += dt_seconds
        for jid in self._running:
            self._elapsed[jid] = self._elapsed.get(jid, 0.0) + dt_seconds

    def _remaining(self, jid: str) -> float:
        est = self._running[jid].est_seconds
        return max(0.0, est - self._elapsed.get(jid, 0.0)) if est else 0.0

    def _lease_remaining(self, jid: str) -> float:
        return max(0.0, self._deadline.get(jid, self._clock) - self._clock)

    @_locked
    def status(self) -> dict:
        """The status contract polled by the dashboard/agents (the 'GPU busy, ~Ns' source)."""
        head_fits = bool(self._queue) and self._queue[0].vram_gb <= self.free_vram_gb
        waiting = bool(self._queue) and not head_fits
        # ETA to the next free slot: soonest running job to finish (only meaningful while waiting)
        rem = [self._remaining(j) for j in self._running if self._running[j].est_seconds]
        eta = round(min(rem), 1) if (waiting and rem) else (0.0 if head_fits else None)
        return {
            "state": "busy" if self._running else "idle",
            # The one definition of "the card is leased": work running or waiting for it, or a
            # resident stopped to make room. Clients read this instead of re-deriving it.
            "leased": bool(self._running or self._queue or self._evicted),
            "total_vram_gb": self.total_vram_gb,
            "free_vram_gb": round(self.free_vram_gb, 1),
            "running": [
                {"id": j, "kind": self._running[j].kind,
                 "remaining_s": round(self._remaining(j), 1),
                 "lease_ttl_s": round(self._lease_remaining(j), 1),
                 "held_s": round(self._clock - self._started.get(j, self._clock), 1)}
                for j in self._running
            ],
            "queued": [{"id": j.id, "kind": j.kind, "vram_gb": j.vram_gb} for j in self._queue],
            "waiting_on_vram": waiting,
            "eta_seconds": eta,
            # the media-lease surface: residents currently stopped to free VRAM, awaiting restore
            "idle_cached": {k: round(v, 1) for k, v in self._idle_cached.items()},
            "evicted_residents": {k: round(v, 1) for k, v in self._evicted.items()},
            # evicted, but the container is not confirmed stopped: the job that evicted it already
            # shows as running, and its client must not start work until this is empty
            "stopping_residents": sorted(self._stopping & self._evicted.keys()),
            # residents stopped because another resident has their slot (not evicted, not leased),
            # and loaded residents held against eviction while they finish an answer
            "standby_residents": {k: round(v, 1) for k, v in self._standby.items()},
            "displaced_residents": self.displaced_residents,
            "busy_residents": {k: round(v - self._clock, 1) for k, v in self._busy_until.items()
                               if v > self._clock and k in self._idle_cached},
            "rejected": list(self._rejected),
        }

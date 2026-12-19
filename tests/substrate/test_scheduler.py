"""Scheduler decision-engine behavior."""
import pytest

from ordo.control.scheduler import Job, Scheduler


def test_chat_co_runs_beside_media_when_it_fits():
    s = Scheduler(total_vram_gb=32)
    s.submit(Job("media", 20, "media"))
    s.submit(Job("chat", 4, "chat"))
    admitted, _ = s.pump()
    # both run concurrently — chat slips in beside media (no starvation cliff)
    assert set(admitted) == {"media", "chat"}
    assert set(s.running_ids) == {"media", "chat"}
    assert s.free_vram_gb == 32 - 24


def test_non_fitting_head_waits_then_admits_on_completion():
    s = Scheduler(total_vram_gb=32)
    s.submit(Job("m1", 20, "media"))
    s.submit(Job("m2", 20, "media"))
    admitted, _ = s.pump()
    assert admitted == ["m1"]           # m2 doesn't fit (20 > 12 free)
    assert s.queued_ids == ["m2"]
    s.complete("m1")
    admitted, _ = s.pump()
    assert admitted == ["m2"]           # frees up → m2 admitted (FIFO order preserved)


def test_per_item_batch_lets_chat_interleave():
    s = Scheduler(total_vram_gb=32)
    s.submit(Job("chat", 4, "chat"))
    for i in range(13):
        s.submit(Job(f"song{i}", 10, "batch_item"))
    admitted, _ = s.pump()
    # chat ran immediately; a couple song items co-run; the rest queue (per-item, not one block)
    assert "chat" in admitted
    assert s.running_ids.count("chat") == 0 or "chat" in s.running_ids
    assert "chat" in s.running_ids
    assert len(s.running_ids) >= 2       # chat + at least one song concurrently
    # drain a couple items and confirm more get admitted (no monolithic block)
    first_song = next(j for j in s.running_ids if j.startswith("song"))
    s.complete(first_song)
    more, _ = s.pump()
    assert any(x.startswith("song") for x in more)


def test_fifo_order_preserved():
    s = Scheduler(total_vram_gb=100)
    for n in ["a", "b", "c"]:
        s.submit(Job(n, 10))
    admitted, _ = s.pump()
    assert admitted == ["a", "b", "c"]


def test_lru_evicts_idle_cached_to_admit():
    s = Scheduler(total_vram_gb=32)
    s.cache_idle("old_model", 20)        # an idle cached model holding VRAM (oldest)
    s.cache_idle("newer_model", 6)
    s.submit(Job("chat", 12, "chat"))    # needs 12; free = 32-26 = 6 → must evict
    admitted, evicted = s.pump()
    assert admitted == ["chat"]
    assert "old_model" in evicted        # LRU (oldest) evicted first
    assert "newer_model" not in evicted  # only evicted as much as needed


def test_job_bigger_than_gpu_is_removed_not_left_to_starve_the_queue():
    # A job that can never fit is rejected rather than blocking the queue head.
    s = Scheduler(total_vram_gb=8)
    s.submit(Job("huge", 20, "media"))   # never fits on an 8GB card
    admitted, _ = s.pump()
    assert admitted == []
    assert s.queued_ids == []                    # not left stuck in the queue
    assert s.status()["rejected"] == ["huge"]


def test_too_big_job_does_not_starve_smaller_jobs():
    # Regression: a head that can never fit used to `break` and block everything behind it forever.
    s = Scheduler(32)
    s.submit(Job("huge", 100, "media"))       # 100GB on a 32GB card: impossible
    s.submit(Job("chat", 4, "chat"))          # small, queued behind it
    admitted, _ = s.pump()
    assert admitted == ["chat"]               # the small job runs; it is NOT starved
    assert "huge" not in s.running_ids


def test_broker_does_not_start_a_rejected_job():
    from ordo.control.broker import Broker, MockBackend
    s = Scheduler(32)
    b = Broker(s, MockBackend())
    b.request(Job("huge", 100, "media"))       # too big: rejected, never started
    b.request(Job("chat", 4, "chat"))
    assert b.backend.started == ["chat"]
    assert s.status()["rejected"] == ["huge"]


def test_there_is_no_cloud_fallback():
    """cloud_fallback routed a too-big job to a drain route nothing polled, and the lease clients
    only watch `rejected`, so they waited out their timeout. A too-big job is always rejected."""
    assert "cloud_routed" not in Scheduler(32).status()
    with pytest.raises(TypeError):
        Scheduler(32, cloud_fallback=True)


# ── media-lease semantics: evict the resident LLM for a media job, RESTORE it on completion ──────

def _sched_with_resident(total=32, resident_gb=25):
    """A scheduler with the resident LLM registered as idle-cached (the serve-startup wiring)."""
    s = Scheduler(total_vram_gb=total)
    s.cache_idle("inference-engine-gpu", resident_gb)   # ~weights+KV footprint — leaves too little for a media job
    return s


def test_media_job_evicts_resident_and_records_it_for_restore():
    s = _sched_with_resident()               # 32 total, 25 resident -> 7 free (a media job won't fit)
    s.submit(Job("render", 18, "media"))
    admitted, evicted = s.pump()
    assert admitted == ["render"]
    assert evicted == ["inference-engine-gpu"]                       # resident stopped to free VRAM
    assert "inference-engine-gpu" in s.evicted_residents             # tracked with its footprint for restore
    assert s.evicted_residents["inference-engine-gpu"] == 25
    assert "inference-engine-gpu" not in s.idle_cached               # no longer cached (it's stopped)


def test_resident_restored_when_media_completes_and_queue_drains():
    s = _sched_with_resident()
    s.submit(Job("render", 18, "media"))
    s.pump()                                             # evicts inference-engine-gpu, runs render
    s.complete("render")                                   # media done -> queue empty
    restored = s.take_restorable()
    assert restored == {"inference-engine-gpu": 25}                  # resident restarted with its footprint
    assert "inference-engine-gpu" in s.idle_cached                   # re-armed as evictable for the next lease
    assert s.evicted_residents == {}


def test_no_restore_while_a_media_job_still_running():
    s = _sched_with_resident()
    s.submit(Job("render", 18, "media"))
    s.pump()
    # render still running — restoring the LLM now would immediately need re-eviction: don't.
    assert s.take_restorable() == {}
    assert "inference-engine-gpu" in s.evicted_residents


def test_no_thrash_between_back_to_back_media_jobs():
    # Two queued media renders: complete the first, and the resident must NOT flap on/off — it stays
    # evicted until the WHOLE media queue drains (the anti-thrash rule).
    s = _sched_with_resident()
    s.submit(Job("render1", 18, "media"))
    s.submit(Job("render2", 18, "media"))
    s.pump()                                             # render1 runs (evicts inference-engine-gpu); render2 queued
    assert s.running_ids == ["render1"] and s.queued_ids == ["render2"]
    s.complete("render1")                                  # render2 now admittable
    assert s.take_restorable() == {}                     # DON'T restore — render2 still needs the card
    s.pump()                                             # render2 admitted
    assert s.running_ids == ["render2"]
    assert s.take_restorable() == {}                     # still no restore while render2 runs
    s.complete("render2")
    assert s.take_restorable() == {"inference-engine-gpu": 25}       # only now — queue fully drained


def test_lease_ttl_auto_completes_stranded_job():
    # A crashed client never calls complete() — the TTL sweep force-completes the lease so the
    # resident can be restored (self-heal; a stranded lease must never kill the brain forever).
    s = _sched_with_resident()
    s.submit(Job("render", 18, "media", est_seconds=60))   # TTL = 60 * 2 = 120s
    s.pump()
    s.tick(90)
    assert s.sweep_expired_leases() == []                # not yet past the 120s TTL
    assert s.running_ids == ["render"]
    s.tick(40)                                           # now 130s elapsed > 120s TTL
    assert s.sweep_expired_leases() == ["render"]          # force-completed
    assert s.running_ids == []
    assert s.take_restorable() == {"inference-engine-gpu": 25}       # resident restored after the stranded lease


def test_lease_ttl_default_and_max_caps():
    s = Scheduler(total_vram_gb=32, lease_ttl_default=100.0, lease_ttl_max=200.0)
    # no estimate -> the default cap
    s.submit(Job("no_est", 4))
    s.pump()
    st = s.status()["running"][0]
    assert st["lease_ttl_s"] == 100.0
    # a huge estimate is clamped to the max
    s2 = Scheduler(total_vram_gb=32, lease_ttl_default=100.0, lease_ttl_max=200.0)
    s2.submit(Job("huge_est", 4, est_seconds=1000))      # 1000*2 = 2000 -> clamped to 200
    s2.pump()
    assert s2.status()["running"][0]["lease_ttl_s"] == 200.0


def test_recache_resident_clears_evicted_and_rearms():
    # take_restorable re-caches; an explicit cache_idle (e.g. after a manual restart) must also clear
    # the evicted record so the resident is a normal evictable again.
    s = _sched_with_resident()
    s.submit(Job("render", 18, "media"))
    s.pump()
    assert "inference-engine-gpu" in s.evicted_residents
    s.cache_idle("inference-engine-gpu", 25)                         # re-registered as resident
    assert "inference-engine-gpu" not in s.evicted_residents
    assert s.idle_cached["inference-engine-gpu"] == 25


def test_status_surfaces_lease_and_resident_fields():
    s = _sched_with_resident()
    s.submit(Job("render", 18, "media", est_seconds=120))
    s.pump()
    st = s.status()
    assert st["evicted_residents"] == {"inference-engine-gpu": 25}
    assert st["idle_cached"] == {}
    assert st["running"][0]["lease_ttl_s"] == 240.0      # 120 * 2
    assert st["free_vram_gb"] == 32 - 18                 # evicted resident holds no VRAM


# ── renewable leases: a live client heartbeats past any TTL; a dead one is still swept ────────────

def test_heartbeat_extends_lease_beyond_absolute_cap():
    s = Scheduler(total_vram_gb=32)
    s.submit(Job("train", 30, "training"))     # no est_seconds → default 1800s TTL
    s.pump()
    # simulate 2h of runtime with a beat every 60s — the lease never expires
    for _ in range(120):
        s.tick(60)
        assert s.heartbeat("train") is True
        assert s.sweep_expired_leases() == []
    assert "train" in s.running_ids


def test_dead_client_stops_beating_and_is_swept_within_heartbeat_ttl():
    s = Scheduler(total_vram_gb=32)
    s.submit(Job("train", 30, "training"))
    s.pump()
    s.tick(60)
    assert s.heartbeat("train") is True        # last sign of life
    s.tick(900)                                # HEARTBEAT_TTL elapses with no further beats
    assert s.sweep_expired_leases() == ["train"]
    assert s.running_ids == []


def test_heartbeat_unknown_or_completed_job_is_false_and_harmless():
    s = Scheduler(total_vram_gb=32)
    assert s.heartbeat("ghost") is False
    s.submit(Job("j", 4, "chat"))
    s.pump()
    s.complete("j")
    assert s.heartbeat("j") is False


def test_heartbeat_lease_restores_resident_after_sweep():
    # end-to-end lease semantics survive: a heartbeating training job that dies is swept
    # and the evicted resident becomes restorable again (inference-engine-gpu can never be stranded down).
    s = Scheduler(total_vram_gb=32)
    s.cache_idle("inference-engine-gpu", 25)
    s.submit(Job("train", 30, "training"))
    s.pump()
    assert "inference-engine-gpu" in s.evicted_residents
    s.heartbeat("train")
    s.tick(901)                                # client died right after its beat
    assert s.sweep_expired_leases() == ["train"]
    assert "inference-engine-gpu" in s.take_restorable()


def test_status_reports_lease_held_time():
    s = Scheduler(total_vram_gb=32)
    s.submit(Job("train", 30, "training"))
    s.pump()
    s.tick(1234)
    s.heartbeat("train")                       # renewal must not reset held time
    st = s.status()["running"][0]
    assert st["held_s"] == 1234.0
    s.complete("train")
    s.submit(Job("next", 4, "chat"))
    s.pump()
    assert s.status()["running"][0]["held_s"] == 0.0   # fresh lease starts at zero


# --- residents that share a slot (the fast and the smart chat model) ---

FAST, SMART = "inference-engine-gpu", "inference-engine-smart"


def _two_chat_models(total=32.0):
    s = Scheduler(total_vram_gb=total)
    s.cache_idle(FAST, 27.5)
    s.register_standby(SMART, 29.3)
    return s


def test_a_standby_resident_holds_no_vram_and_is_not_leased():
    s = _two_chat_models()
    assert s.free_vram_gb == 32 - 27.5
    assert s.standby_residents == {SMART: 29.3}
    assert s.status()["leased"] is False and s.status()["standby_residents"] == {SMART: 29.3}


def test_swapping_residents_moves_the_slot_without_a_lease():
    s = _two_chat_models()
    assert s.swap_residents(SMART, FAST) == "swapped"
    assert s.idle_cached == {SMART: 29.3} and s.standby_residents == {FAST: 27.5}
    status = s.status()
    # Nothing is leased and nothing is evicted: the card holds a chat model, as before the swap.
    assert status["leased"] is False and status["evicted_residents"] == {} and status["running"] == []
    assert s.swap_residents(SMART, FAST) == "already"
    assert s.swap_residents(FAST, SMART) == "swapped"
    assert s.idle_cached == {FAST: 27.5}


def test_a_render_evicts_and_restores_whichever_resident_has_the_slot():
    s = _two_chat_models()
    s.swap_residents(SMART, FAST)
    s.submit(Job("gate-comfyui", 20, "media"))
    admitted, evicted = s.pump()
    assert admitted == ["gate-comfyui"] and evicted == [SMART]
    assert s.evicted_residents == {SMART: 29.3} and s.standby_residents == {FAST: 27.5}
    s.complete("gate-comfyui")
    assert s.take_restorable() == {SMART: 29.3}


def test_a_swap_during_a_render_changes_which_resident_is_restored():
    s = _two_chat_models()
    s.submit(Job("gate-comfyui", 20, "media"))
    s.pump()
    assert s.swap_residents(SMART, FAST) == "deferred"       # nothing starts while the render has the card
    assert s.evicted_residents == {SMART: 29.3} and s.standby_residents == {FAST: 27.5}
    s.complete("gate-comfyui")
    assert s.take_restorable() == {SMART: 29.3}


def test_status_names_the_resident_whose_slot_another_has():
    s = _two_chat_models()
    assert s.status()["displaced_residents"] == []           # the smart model is standby by default
    s.swap_residents(SMART, FAST)
    assert s.status()["displaced_residents"] == [FAST]
    restarted = _two_chat_models()                            # a new ops-controller mid-window
    restarted.load_snapshot(s.snapshot())
    assert restarted.status()["displaced_residents"] == [FAST]
    restarted.swap_residents(FAST, SMART)
    assert restarted.status()["displaced_residents"] == []


def test_a_swap_with_work_queued_loads_nothing_and_lets_the_work_run():
    s = _two_chat_models()
    s.swap_residents(SMART, FAST)
    s.hold_resident(SMART, 30)                                # answering: the render waits in the queue
    s.submit(Job("gate-comfyui", 20, "media"))
    assert s.pump() == ([], [])
    assert s.swap_residents(FAST, SMART) == "deferred"       # the fast model is not loaded just to be evicted
    assert s.idle_cached == {} and s.evicted_residents == {FAST: 27.5} and s.standby_residents == {SMART: 29.3}
    assert s.pump() == (["gate-comfyui"], [])
    s.complete("gate-comfyui")
    assert s.take_restorable() == {FAST: 27.5}


def test_a_swap_that_does_not_fit_beside_running_work_is_refused():
    s = Scheduler(total_vram_gb=32)
    s.cache_idle(FAST, 20)
    s.register_standby(SMART, 29.3)
    s.submit(Job("small", 4, "batch_item"))
    s.pump()                                                  # fits beside the fast model
    assert s.swap_residents(SMART, FAST) == "no-room"
    assert s.idle_cached == {FAST: 20} and s.standby_residents == {SMART: 29.3}


def test_swap_rejects_residents_it_does_not_hold():
    s = _two_chat_models()
    with pytest.raises(ValueError):
        s.swap_residents("nobody", FAST)
    with pytest.raises(ValueError):
        s.swap_residents(SMART, "nobody")


def test_a_busy_resident_is_not_evicted_until_its_hold_runs_out():
    s = _two_chat_models()
    s.swap_residents(SMART, FAST)
    assert s.hold_resident(SMART, 30) is True
    s.submit(Job("gate-comfyui", 20, "media"))
    assert s.pump() == ([], [])                               # the render waits for the answer in flight
    assert s.status()["busy_residents"] == {SMART: 30.0}
    s.tick(31)
    assert s.pump() == (["gate-comfyui"], [SMART])            # the hold expired on its own
    assert s.hold_resident(SMART, 30) is False                # not on the card: nothing to hold
    assert s.hold_resident(FAST, 30) is False


def test_standby_and_busy_survive_a_restart():
    s = _two_chat_models()
    s.swap_residents(SMART, FAST)
    snap = s.snapshot()
    assert snap["standby"] == {FAST: 27.5}
    again = _two_chat_models()                               # the next process registers the render's defaults
    again.load_snapshot(snap)
    assert again.idle_cached == {SMART: 29.3} and again.standby_residents == {FAST: 27.5}


def test_a_snapshot_from_before_standby_residents_keeps_the_registered_defaults():
    s = _two_chat_models()
    snap = s.snapshot()
    del snap["standby"]
    again = _two_chat_models()
    again.load_snapshot(snap)
    assert again.idle_cached == {FAST: 27.5} and again.standby_residents == {SMART: 29.3}


def test_footprints_update_a_standby_resident_in_place():
    s = _two_chat_models()
    changed = s.update_resident_footprints({FAST: 27.5}, standby={SMART: 30.0})
    assert changed == {SMART: (29.3, 30.0)} and s.standby_residents == {SMART: 30.0}
    s.swap_residents(SMART, FAST)
    # The render's default says the smart model is the standby one; the scheduler keeps who has the slot.
    changed = s.update_resident_footprints({FAST: 28.0}, standby={SMART: 30.0})
    assert changed == {FAST: (27.5, 28.0)}
    assert s.idle_cached == {SMART: 30.0} and s.standby_residents == {FAST: 28.0}


def test_a_removed_smart_model_drops_its_ghost_standby_entry():
    """Removed while standby: the operator drops `smart_model:` and re-renders. The render declares
    the smart engine nowhere, so its standby entry is a ghost the adoption must drop."""
    s = _two_chat_models()
    changed = s.update_resident_footprints({FAST: 27.5}, standby={})
    assert changed == {SMART: (29.3, 0.0)}
    assert s.standby_residents == {} and s.displaced_residents == []
    assert s.idle_cached == {FAST: 27.5}


def test_a_removed_smart_model_holding_the_slot_gives_it_back():
    """Removed while holding the slot: the fast model sits in standby because the smart one had its
    slot. The render declares the smart engine nowhere, so no resident holds a slot any more and
    the displaced one reclaims its own place instead of waiting for a swap that cannot come. The
    removed holder comes off the books too: the card is accounted for ONE chat model."""
    s = _two_chat_models()
    assert s.swap_residents(SMART, FAST) == "swapped"
    assert s.displaced_residents == [FAST]
    s.update_resident_footprints({FAST: 27.5}, standby={})
    assert s.standby_residents == {} and s.displaced_residents == []
    assert s.idle_cached == {FAST: 27.5}
    assert s.status()["leased"] is False


def test_a_state_file_does_not_re_adopt_a_ghost_standby_resident():
    """The removed model must not come back across a restart either: the previous process saved it
    as standby (removed while standby), and the re-rendered config declares it nowhere."""
    s = _two_chat_models()
    snap = s.snapshot()
    assert snap["standby"] == {SMART: 29.3}
    again = Scheduler(total_vram_gb=32.0)
    again.cache_idle(FAST, 27.5)          # the re-render registers only the fast model
    again.load_snapshot(snap)
    assert again.standby_residents == {} and again.displaced_residents == []
    assert again.idle_cached == {FAST: 27.5}


def test_a_state_file_does_not_keep_a_displaced_resident_stopped_when_no_holder_is_declared():
    """Removed while holding the slot: the saved state stops the fast model because the smart one
    had its slot. The re-render declares the smart engine nowhere, so nobody holds a slot: the
    saved standby name is ignored and the fast model stays loaded."""
    s = _two_chat_models()
    s.swap_residents(SMART, FAST)
    snap = s.snapshot()
    assert snap["standby"] == {FAST: 27.5}
    again = Scheduler(total_vram_gb=32.0)
    again.cache_idle(FAST, 27.5)          # the re-render registers only the fast model
    again.load_snapshot(snap)
    assert again.standby_residents == {} and again.displaced_residents == []
    assert again.idle_cached == {FAST: 27.5}


def test_a_state_file_does_not_re_adopt_an_evicted_resident_the_render_no_longer_declares():
    """The same ghost by another route: the previous process saved the smart model EVICTED (a render
    had the card when the operator removed it). The re-render declares it nowhere, so the saved
    evicted name is ignored instead of sticking the card "leased" for a restore that can never fit."""
    s = _two_chat_models()
    s.swap_residents(SMART, FAST)                       # the smart model holds the slot
    s.submit(Job("gate-comfyui", 20, "media"))
    admitted, evicted = s.pump()
    assert admitted == ["gate-comfyui"] and evicted == [SMART]   # the render evicts the holder
    snap = s.snapshot()
    assert snap["evicted"] == {SMART: 29.3}
    again = Scheduler(total_vram_gb=32.0)
    again.cache_idle(FAST, 27.5)                        # the re-render registers only the fast model
    again.load_snapshot(snap)
    assert again.evicted_residents == {} and again.idle_cached == {FAST: 27.5}

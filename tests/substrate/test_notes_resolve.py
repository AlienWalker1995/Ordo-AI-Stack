"""The conflict pass of the host notes sync (ordo/host/notes_resolve.py): it must never drop an edit."""
import subprocess
from pathlib import Path

import pytest

from ordo.host import notes_resolve as nr
from ordo.host import notes_sync


def rev(text: str, deleted: bool = False) -> nr.Revision:
    return nr.Revision(rev=text, deleted=deleted)


def conflict(winner: nr.Revision, *others: nr.Revision, path: str = "proj/page.md") -> nr.Conflict:
    return nr.Conflict(doc_id=path, path=path, winner=winner, others=tuple(others))


@pytest.mark.parametrize("path,expected", [
    ("proj/page.md", "proj/page.conflict-abcdef12.md"),
    ("page.md", "page.conflict-abcdef12.md"),
    ("a.b/page.tar.gz", "a.b/page.tar.conflict-abcdef12.gz"),
    ("proj/README", "proj/README.conflict-abcdef12"),
    ("proj/.hidden", "proj/.hidden.conflict-abcdef12"),
])
def test_a_conflict_copy_sits_beside_the_file_and_keeps_its_extension(path, expected):
    assert nr.conflict_copy_path(path, rev("2-abcdef1234567890")) == expected


def test_an_edit_against_a_deletion_keeps_the_edit_and_drops_only_the_deletion():
    for winner, other in ((rev("2-aa", deleted=True), rev("2-bb")), (rev("2-bb"), rev("2-aa", deleted=True))):
        chosen = nr.plan(conflict(winner, other))
        assert chosen.keep == "2-bb" and chosen.copies == ()


def test_two_edits_keep_one_at_the_path_and_the_other_as_a_conflict_copy():
    chosen = nr.plan(conflict(rev("3-aaaaaaaa11"), rev("3-bbbbbbbb22")))
    assert chosen.keep == "3-aaaaaaaa11"
    assert chosen.copies == (("3-bbbbbbbb22", "proj/page.conflict-bbbbbbbb.md"),)


def test_a_winning_deletion_with_two_edits_keeps_the_newest_edit_and_copies_the_other():
    chosen = nr.plan(conflict(rev("4-dd", deleted=True), rev("3-aaaaaaaa11"), rev("5-bbbbbbbb22")))
    assert chosen.keep == "5-bbbbbbbb22"
    assert chosen.copies == (("3-aaaaaaaa11", "proj/page.conflict-aaaaaaaa.md"),)


def test_deletions_only_lose_nothing():
    chosen = nr.plan(conflict(rev("2-aa", True), rev("2-bb", True)))
    assert chosen.keep == "2-aa" and chosen.copies == ()


class FakeCouch:
    """_all_docs over file documents and leaf lookups, enforcing the chunk-id range split and paging."""

    def __init__(self, docs: dict, leaves: dict):
        self.docs, self.leaves, self.calls = docs, leaves, []

    def __call__(self, path: str):
        self.calls.append(path)
        from urllib.parse import parse_qs, unquote, urlsplit
        parts = urlsplit(path)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        if "rev" in query:
            return self.leaves[(unquote(parts.path.split("/", 2)[2]), query["rev"])]
        import json
        start = json.loads(query["startkey"]) if "startkey" in query else None
        end = json.loads(query["endkey"]) if "endkey" in query else None
        ids = sorted(i for i in self.docs if (start is None or i >= start) and (end is None or i < end))
        rows = [{"id": i, "doc": self.docs[i]} for i in ids][: int(query["limit"])]
        return {"rows": rows}


def test_conflicts_are_found_across_pages_and_the_chunk_range_is_not_read(monkeypatch):
    monkeypatch.setattr(nr, "PAGE_SIZE", 2)
    docs = {f"n{i}.md": {"_id": f"n{i}.md", "_rev": "1-x", "type": "plain", "path": f"n{i}.md"} for i in range(5)}
    docs["n3.md"].update({"_rev": "2-aa", "deleted": True, "_conflicts": ["2-bb"]})
    docs["z.md"] = {"_id": "z.md", "_rev": "3-cc", "type": "newnote", "path": "z.md", "_conflicts": ["3-dd"]}
    docs["h:chunk1"] = {"_id": "h:chunk1", "_rev": "1-x", "type": "leaf", "_conflicts": ["1-y"]}
    leaves = {("n3.md", "2-bb"): {"_rev": "2-bb"}, ("z.md", "3-dd"): {"_rev": "3-dd", "deleted": True}}
    found = nr.find_conflicts(FakeCouch(docs, leaves), "notes")
    assert [(c.path, c.winner, c.others) for c in found] == [
        ("n3.md", rev("2-aa", True), (rev("2-bb"),)),
        ("z.md", rev("3-cc"), (rev("3-dd", True),)),
    ]


class FakeCli:
    def __init__(self, fail: str | None = None):
        self.calls, self.fail = [], fail

    def argv_for(self, *command):
        return list(command)

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[0] == self.fail:
            return subprocess.CompletedProcess(argv, 1, b"", b"")
        return subprocess.CompletedProcess(argv, 0, b"edited bytes\n" if argv[0] == "cat-rev" else b"", b"")


def test_a_copy_is_stored_before_the_conflict_is_resolved():
    cli = FakeCli()
    result = nr.resolve_pass([conflict(rev("3-aaaaaaaa11"), rev("3-bbbbbbbb22"))], cli, cli.argv_for)
    assert result.resolved == ["proj/page.md"] and not result.left
    names = [c[0] for c in cli.calls]
    assert names == ["sync", "cat-rev", "push", "resolve", "sync"]
    assert cli.calls[1][1:] == ["proj/page.md", "3-bbbbbbbb22"]
    assert cli.calls[2][2] == "proj/page.conflict-bbbbbbbb.md"
    assert cli.calls[3][1:] == ["proj/page.md", "3-aaaaaaaa11"]


def test_a_conflict_whose_copy_cannot_be_stored_is_not_resolved():
    cli = FakeCli(fail="sync")
    result = nr.resolve_pass([conflict(rev("3-aa"), rev("3-bb"))], cli, cli.argv_for)
    assert "resolve" not in [c[0] for c in cli.calls]
    assert result.resolved == [] and "proj/page.md" in result.left


def test_nothing_is_resolved_when_the_first_sync_fails():
    cli = FakeCli(fail="sync")
    result = nr.resolve_pass([conflict(rev("2-aa", True), rev("2-bb"))], cli, cli.argv_for)
    assert [c[0] for c in cli.calls] == ["sync"] and result.resolved == []


def test_the_resolver_waits_for_a_conflict_to_be_seen_on_two_checks():
    docs = {"a.md": {"_id": "a.md", "_rev": "2-aa", "type": "plain", "path": "a.md", "deleted": True, "_conflicts": ["2-bb"]}}
    couch = FakeCouch(docs, {("a.md", "2-bb"): {"_rev": "2-bb"}})
    resolver = nr.Resolver(couch, "notes", FakeCli(), lambda *c: list(c), log=lambda line: None)
    assert resolver.due() == []
    assert [c.path for c in resolver.due()] == ["a.md"]
    del docs["a.md"]["_conflicts"]
    assert resolver.due() == []
    docs["a.md"]["_conflicts"] = ["2-bb"]
    assert resolver.due() == [], "a conflict that went away and came back counts from the start"


def test_a_failing_check_is_logged_and_never_raises():
    lines = []

    def broken(path):
        raise OSError("couchdb down")

    assert nr.Resolver(broken, "notes", FakeCli(), lambda *c: list(c), log=lines.append).due() == []
    assert "couchdb down" in lines[0]


class Proc:
    """A CLI process that runs until stopped; wait(timeout) times out while it runs."""

    def __init__(self):
        self.stopped = False

    def wait(self, timeout=None):
        if self.stopped:
            return -1
        if timeout is None:
            raise AssertionError("a supervisor with a resolver must wait with a timeout")
        raise subprocess.TimeoutExpired("cli", timeout)

    def terminate(self):
        self.stopped = True

    def send_signal(self, sig):  # the graceful request: Windows CTRL_BREAK_EVENT
        self.stopped = True

    def kill(self):
        self.stopped = True


class OneShotResolver:
    """Reports one conflict on its first check; its second check ends the supervisor (Ctrl+C)."""

    def __init__(self, order):
        self.order, self.checks = order, 0

    def due(self):
        self.checks += 1
        if self.checks > 1:
            raise KeyboardInterrupt
        return [conflict(rev("2-aa", True), rev("2-bb"))]

    def settle(self, conflicts):
        self.order.append("settle")


def test_the_daemon_is_stopped_for_the_settle_pass_and_started_again_at_once():
    order, procs = [], []

    def spawn(argv, log):
        order.append("start")
        procs.append(Proc())
        return procs[-1]

    code = notes_sync.supervise(["cli"], Path("log"), lambda: None, resolver=OneShotResolver(order), check_interval=1,
                                spawn=spawn, sleep=lambda s: order.append("sleep"))
    assert code == 0
    assert order == ["start", "settle", "start"], "stopped, settled, started again with no backoff sleep"
    assert procs[0].stopped and procs[1].stopped


def test_no_settle_pass_runs_on_a_folder_that_is_not_the_vault():
    order, procs, calls = [], [], []

    def root_check():
        calls.append(1)
        return None if len(calls) == 1 else "not the vault"

    def spawn(argv, log):
        procs.append(Proc())
        return procs[-1]

    code = notes_sync.supervise(["cli"], Path("log"), root_check, resolver=OneShotResolver(order), check_interval=1, spawn=spawn)
    assert code == 1 and order == [] and procs[0].stopped


def _checks_until_settled(resolver, ticks):
    """Run `ticks` checks the way the supervisor does; the ticks on which the daemon would be stopped."""
    stops = []
    for tick in range(ticks):
        pending = resolver.due()
        if pending:
            stops.append(tick)
            resolver.settle(pending)
    return stops


def test_a_conflict_that_never_settles_does_not_stop_the_daemon_at_every_check():
    docs = {"a.md": {"_id": "a.md", "_rev": "2-aa", "type": "plain", "path": "a.md", "deleted": True, "_conflicts": ["2-bb"]}}
    couch = FakeCouch(docs, {("a.md", "2-bb"): {"_rev": "2-bb"}})
    lines = []
    resolver = nr.Resolver(couch, "notes", FakeCli(fail="sync"), lambda *c: list(c), log=lines.append)
    stops = _checks_until_settled(resolver, 60)
    assert stops[0] == 1, "the first attempt is on the second check, as before"
    gaps = [b - a for a, b in zip(stops, stops[1:])]
    assert gaps == sorted(gaps) and gaps[:4] == [2, 3, 5, 9], "each failure doubles the wait"
    assert max(gaps) <= nr.MAX_BACKOFF_CHECKS + 1, "bounded: it is still tried about once an hour"
    assert len(stops) <= 8, f"60 checks (5 hours) cost the daemon {len(stops)} stops, not 59"
    assert any("attempt 2" in line for line in lines), "the log says which attempt it is"


def test_a_conflict_that_settles_after_failing_is_forgotten_and_the_next_one_starts_fresh():
    docs = {"a.md": {"_id": "a.md", "_rev": "2-aa", "type": "plain", "path": "a.md", "deleted": True, "_conflicts": ["2-bb"]}}
    couch = FakeCouch(docs, {("a.md", "2-bb"): {"_rev": "2-bb"}})
    cli = FakeCli(fail="sync")
    resolver = nr.Resolver(couch, "notes", cli, lambda *c: list(c), log=lambda line: None)
    assert _checks_until_settled(resolver, 5) == [1, 3]
    del docs["a.md"]["_conflicts"]
    assert _checks_until_settled(resolver, 3) == [], "the conflict went away: its failures are forgotten"
    docs["a.md"]["_conflicts"] = ["2-bb"]
    assert _checks_until_settled(resolver, 3) == [1], "it comes back as a new conflict, tried on its second check"


class _FolderGoesAway(OneShotResolver):
    def settle(self, conflicts):
        self.order.append("settle")
        raise nr.RootLost("the marker is missing")


def test_a_folder_that_stops_being_the_vault_during_the_settle_pass_ends_the_pass(capsys):
    order, procs = [], []

    def spawn(argv, log):
        order.append("start")
        procs.append(Proc())
        return procs[-1]

    code = notes_sync.supervise(["cli"], Path("log"), lambda: None, resolver=_FolderGoesAway(order), check_interval=1,
                                spawn=spawn, sleep=lambda s: order.append("sleep"))
    assert code == 1 and order == ["start", "settle"], "the daemon is not started again on the stand-in"
    assert "no longer the vault" in capsys.readouterr().err


def test_the_resolver_runner_refuses_to_start_a_command_and_kills_a_running_one_when_the_folder_fails(monkeypatch):
    import sys
    import time

    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    monkeypatch.setattr(nr, "ROOT_POLL_SECONDS", 0.05)
    with pytest.raises(nr.RootLost, match="gone"):
        nr.cli_runner(root_check=lambda: "gone")(sleeper)

    started = time.monotonic()
    answers = iter([None, None, None])   # fine before the command and for two polls, then the folder is gone
    with pytest.raises(nr.RootLost, match="swapped"):
        nr.cli_runner(root_check=lambda: next(answers, "swapped"))(sleeper)
    assert time.monotonic() - started < 20, "the command was killed, not waited for"

    done = nr.cli_runner(root_check=lambda: None)([sys.executable, "-c", "print('ok')"])
    assert done.returncode == 0 and done.stdout.strip() == b"ok"


def test_the_resolver_logs_and_reraises_a_lost_folder_and_never_sends_the_closing_sync():
    calls, lines = [], []

    def run(argv):
        calls.append(argv[0])
        if len(calls) == 3:   # the first command after the conflict's own: the closing sync is about to start
            raise nr.RootLost("swapped for an empty folder")
        return subprocess.CompletedProcess(argv, 0, b"edited" + bytes([10]), b"")

    docs = {"a.md": {"_id": "a.md", "_rev": "3-aa", "type": "plain", "path": "a.md", "_conflicts": ["3-bb"]}}
    couch = FakeCouch(docs, {("a.md", "3-bb"): {"_rev": "3-bb"}})
    resolver = nr.Resolver(couch, "notes", run, lambda *c: list(c), log=lines.append)
    resolver.due()
    pending = resolver.due()
    with pytest.raises(nr.RootLost):
        resolver.settle(pending)
    assert calls[-1] != "sync" or len(calls) <= 3, "nothing after the failed check"
    assert any("no longer the vault" in line for line in lines)

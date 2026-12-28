from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ordo.control import orphan_containers as orphans

NOW = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)


def _ago(**delta) -> str:
    return (NOW - timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")


def _container(status="exited", labels=None, name="probe", started=None, finished=None, created=None):
    return {"Id": "abc", "Name": f"/{name}", "Created": created or _ago(days=3),
            "Config": {"Labels": labels or {}},
            "State": {"Status": status, "StartedAt": started or "0001-01-01T00:00:00Z",
                      "FinishedAt": finished or "0001-01-01T00:00:00Z"}}


@pytest.mark.parametrize("container", [
    _container(finished=_ago(hours=2)),                                       # a test's leftover
    _container(status="created", created=_ago(hours=2)),                      # created, never started
    _container(labels={"ordo.lease": "test-job"}, finished=_ago(hours=2)),    # a lease container, ended
    _container(status="running", started=_ago(days=30)),                     # a `sleep infinity` tool box
])
def test_an_unowned_container_is_removed(container):
    assert orphans.is_orphan(container, NOW)


@pytest.mark.parametrize("container", [
    _container(finished=_ago(minutes=10)),                                    # stopped: logs readable an hour
    _container(status="running", started=_ago(hours=3)),                      # an agent still using it
    _container(labels={"com.docker.compose.project": "ordo"}, finished=_ago(days=2)),
    _container(labels={"com.docker.compose.project": "media"}, status="running", started=_ago(days=60)),
    _container(labels={"ordo.keep": "1"}, status="running", started=_ago(days=60)),
    _container(labels={"ordo.lease": "render-1"}, status="running", started=_ago(days=2)),
    _container(name="buildx_buildkit_builder0", status="running", started=_ago(days=9)),
    _container(labels={"com.docker.desktop.extension.api.version": "1"}, status="running", started=_ago(days=9)),
    _container(status="paused", started=_ago(days=9)),
])
def test_an_owned_kept_young_or_dockers_own_container_stays(container):
    assert not orphans.is_orphan(container, NOW)


def test_the_sweep_removes_only_the_orphans(monkeypatch):
    records = [{**_container(finished=_ago(hours=2), name="left-behind"), "Id": "old"},
               {**_container(status="running", started=_ago(hours=1), name="in-use"), "Id": "new"}]
    calls = []

    class Done:
        def __init__(self, stdout=""):
            self.stdout, self.stderr, self.returncode = stdout, "", 0

    def run(argv, **_kwargs):
        calls.append(argv)
        if argv[:2] == ["docker", "ps"]:
            return Done("old\nnew\n")
        if argv[:2] == ["docker", "inspect"]:
            import json
            return Done(json.dumps(records))
        return Done()

    monkeypatch.setattr(orphans.subprocess, "run", run)
    assert orphans.sweep(NOW) == ["left-behind"]
    assert ["docker", "rm", "--force", "old"] in calls
    assert not any(argv[:2] == ["docker", "rm"] and "new" in argv for argv in calls)


def test_a_total_inspect_failure_is_logged_not_silent(monkeypatch, capsys):
    class Result:
        def __init__(self, stdout="", returncode=0, stderr=""):
            self.stdout, self.stderr, self.returncode = stdout, stderr, returncode

    monkeypatch.setattr(
        orphans.subprocess, "run",
        lambda argv, **_kw: Result("old\n") if argv[:2] == ["docker", "ps"]
        else Result(returncode=1, stderr="Cannot connect to the Docker daemon"))
    assert orphans.sweep(NOW) == []
    assert "docker inspect failed: Cannot connect to the Docker daemon" in capsys.readouterr().out

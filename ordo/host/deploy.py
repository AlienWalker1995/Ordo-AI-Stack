"""`ordo deploy`: deploy origin/main whenever it moves, behind the gates a recreate must respect.

Every change to `main` is reviewed and merged on GitHub, so the deployed stack should follow `main`
without the operator running `ordo apply` by hand. A scheduled task on the host runs `ordo deploy`
every few minutes (`ordo deploy --install-schedule` registers it). Each run is one pass:

  1. fetch origin/main; nothing to do when it is the commit last deployed
  2. wait (and try again next run) unless every gate holds:
     - the checkout is on main with no uncommitted changes to tracked files, and fast-forwards to
       origin/main (a feature branch checked out here, or local edits, hold deploys)
     - changes made on main outside a pull request (local commits, or edits to tracked files) are
       rescued, never discarded: once they have stopped changing, they are replayed onto
       origin/main as ONE new commit (a three-way merge, so the local history is never published),
       that commit is scanned for secrets, pushed to a `deploy-rescue/` branch and opened as a pull
       request, so it is reviewed like any other change. Deploys hold while that pull request is
       open; once it is merged or closed the checkout is reset to the deployed commit (the changes
       stay on the pull request) and deploying resumes. Changes origin/main already holds need no rescue,
       and local commits that already belong to a pull request follow that pull request instead
     - no GPU lease is held
     - no one-off job container of the project is running (an eval in progress)
     - the default agent is idle: no turn in flight and no `hermes` CLI session running in it
       (the agent is drained when this is the only gate left; see below)
  3. fast-forward the checkout, `ordo build --all`, check the gates again (a build takes minutes),
     then `ordo apply`, which ends with `ordo doctor`
  4. record the result in <out>/deploy/state.json and post it to the operator's Discord channel
  5. after a successful deploy, `ordo prune-images`: the first-party builds and superseded upstream
     pulls the stack no longer runs, dangling images, and build cache past its cap
     (ordo/host/images.py). Best effort: a failed cleanup is reported, never a failed deploy

A failed deploy is reported once and not retried: the fix is a new commit on main (a revert, or a
fix), which the next run deploys. A deploy that has waited an hour is reported once, with the gate
that holds it.

The agent is busy around the clock (kanban workers, crons, chat), so waiting for it to be idle by
chance can starve deploys for days (2026-10-19 to 10-30: 12 merged pull requests never deployed). A
deploy that has waited DRAIN_AFTER_SECONDS with the agent as the only gate drains it: `hermes pause`
holds NEW work (cron, kanban dispatch, new chat turns) while in-flight work finishes, the deploy runs
once the agent is idle, and `hermes resume` lifts the pause. Only a pause this command set is ever
lifted (its reason starts with DRAIN_REASON); an operator's own pause is left alone and makes the deploy
wait. A pause does not stop a kanban worker already running, and one can run for hours, so a drain
still held after DRAIN_RECLAIM_AFTER_SECONDS reclaims the running kanban tasks once: each goes back to
`ready` with a comment and runs again after the deploy. A drain that has not emptied the agent within
DRAIN_MAX_SECONDS is lifted and reported, and the
deploy goes back to waiting for an idle agent.

The smart chat model shares the fast one's slot on the card (a resident swap, not a lease), and it
keeps the slot as long as it is used: all day, with an agent working on it. A deploy starts the fast
engine, so it takes the slot back first: once every other gate holds (the agent is idle, drained as
above when it is the one using the smart model), it asks chat-switch to give the slot back (`/yield`,
refused while the smart model is in use).

The second gate check narrows the window in which a turn can start before `ordo apply` recreates
the agent to the length of the apply itself (render and recreate; the builds are already done).

git, docker and the two `ordo` subcommands sit behind the `Host` seam, so the pass is tested
without them.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import IO, Protocol

from ..render import compose
from . import bringup

REPO_ROOT = Path(__file__).resolve().parents[2]
BRANCH = "main"
REMOTE = "origin"
AGENT_SERVICE = "agent"
# The Discord webhook Alertmanager posts to (`ordo secrets set ALERTMANAGER_DISCORD_WEBHOOK_URL`).
# Without it deploys still run; they are only recorded in the state file and the log.
WEBHOOK_SECRET_FILE = "alertmanager_discord_webhook_url"
WAIT_REPORT_SECONDS = 3600
# `ordo apply`'s exit code for a refusal before anything was recreated (a GPU lease taken after
# the gate check, or docker state it could not read): the deploy waits and is tried again.
APPLY_REFUSED = 2
SCHEDULED_TASK_NAME = "Ordo deploy"
SCHEDULE_MINUTES = 2
# Draining the agent for a deploy: started once a deploy has waited this long with a busy agent as the
# only gate, given up (pause lifted, reported) when the agent is still busy this long after.
DRAIN_AFTER_SECONDS = 1800
DRAIN_MAX_SECONDS = 7200
# A pause holds NEW work only; a kanban worker already running can take hours, so a drain that has
# not emptied the agent this long reclaims the running kanban tasks (each goes back to `ready` and
# the dispatcher runs it again once the deploy lifts the pause). Turns and other sessions finish.
DRAIN_RECLAIM_AFTER_SECONDS = 1200
# The reason the drain's `hermes pause` carries: how a pause this command set is told from an operator's.
DRAIN_REASON = "ordo deploy draining"
AGENT_BUSY = "the agent is busy"
# How chat-switch is asked to give the chat slot back to the fast model (services/gpu-gate/chat_switch.py).
# Its answer comes once that model is back, which is a model load (about a minute).
YIELD_TIMEOUT_SECONDS = 300
_YIELD_SCRIPT = (
    "import urllib.request; "
    f"print(urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:{compose.CHAT_SWITCH_PORT}/_chat_switch/yield', method='POST'), "
    f"timeout={YIELD_TIMEOUT_SECONDS - 20}).read().decode())"
)
# What `waiting` holds when origin/main itself could not be fetched (no commit to name).
UNFETCHED = "origin/main (not fetched)"
# Changes made on the checkout outside a pull request are saved as one once they have been unchanged
# this long, so an edit in progress is not snapshotted half done.
RESCUE_SETTLE_SECONDS = 1800
RESCUE_BRANCH_PREFIX = "deploy-rescue/"
# Rescued changes are pushed to a public repo, so they are scanned first by the same TruffleHog
# release CI runs (.github/workflows/ci.yml, v3.88.26), stricter: unverified findings count too,
# because a false positive only holds the deploy while a missed secret would be published.
TRUFFLEHOG_IMAGE = ("trufflesecurity/trufflehog:3.88.26"
                    "@sha256:e306c1e5b522e74c94b7912d8bdeebe1dca26dfd2f55c7eb4be4707e5bd99997")
TRUFFLEHOG_FOUND = 183   # TruffleHog's exit code under --fail when it found something

# Run inside the agent container: the gateway's own count of turns in flight (written at every
# turn boundary) and every `hermes` CLI process other than the gateway and the dashboard
# (`hermes -z`, `hermes chat`, `hermes cron run`: sessions the gateway does not count).
_AGENT_BUSY_SCRIPT = r"""
import json, os
state = json.load(open("/opt/data/gateway_state.json"))
sessions = []
for pid in os.listdir("/proc"):
    if not pid.isdigit() or int(pid) == os.getpid():  # this script names the marker itself
        continue
    try:
        argv = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
    except OSError:
        continue
    marks = [i for i, arg in enumerate(argv) if b"hermes_cli.main" in arg]
    if not marks:
        continue
    words = [arg.decode(errors="replace") for arg in argv[marks[0] + 1:] if arg]
    if words[:1] not in (["gateway"], ["dashboard"]):
        sessions.append(" ".join(words)[:80])
print(json.dumps({"active_agents": state.get("active_agents"), "cli_sessions": sessions}))
"""


# Run inside the agent container: the reason of Hermes' global pause (`hermes pause`, the ESTOP
# sentinel in $HERMES_HOME, agent/estop.py), "" when paused without a readable reason, null when not paused.
_AGENT_PAUSE_SCRIPT = r"""
import json, os
path = os.path.join(os.environ.get("HERMES_HOME") or "/opt/data", "ESTOP")
if not os.path.exists(path):
    print(json.dumps({"paused": False, "reason": None}))
else:
    try:
        reason = json.load(open(path, encoding="utf-8-sig")).get("reason") or ""
    except (OSError, ValueError, AttributeError):
        reason = ""
    print(json.dumps({"paused": True, "reason": reason}))
"""


class GateUnknown(Exception):
    """A gate could not be read. The pass waits, exactly as if the gate held."""


class Host(Protocol):
    def fetch(self) -> str: ...                       # origin/main's sha; GateUnknown when unreachable
    def head(self) -> str: ...
    def branch(self) -> str: ...
    def dirty_files(self) -> list[str]: ...           # uncommitted changes to tracked files
    def is_ancestor(self, older: str, newer: str) -> bool: ...
    def fast_forward(self, sha: str) -> bool: ...
    def gpu_leased(self) -> bool: ...                 # GateUnknown when it cannot be read
    def chat_slot_displaced(self) -> bool: ...        # the smart chat model has the fast one's slot; GateUnknown
    def yield_chat_slot(self) -> bool: ...            # ask chat-switch for the slot back; True = the fast model has it
    def running_jobs(self) -> list[str]: ...          # GateUnknown when it cannot be read
    def agent_busy(self) -> str | None: ...           # why the agent is busy; GateUnknown when unreadable
    def agent_pause(self) -> str | None: ...          # the agent's pause reason ("" = none given); None = not paused
    def pause_agent(self, reason: str) -> None: ...   # `hermes pause`: hold new work, in-flight work finishes
    def resume_agent(self) -> None: ...               # `hermes resume`
    def running_kanban_tasks(self) -> list[str]: ...  # ids of the running kanban tasks; GateUnknown when unreadable
    def reclaim_kanban_task(self, task_id: str, reason: str) -> None: ...  # back to ready, worker stopped
    def build(self, log: Path) -> int: ...
    def apply(self, log: Path) -> int: ...
    def prune_images(self, log: Path) -> int: ...
    def notify(self, text: str) -> None: ...
    # Rescuing changes made on the checkout outside a pull request. Each raises GateUnknown when it
    # cannot run, which makes the pass wait.
    def local_tree(self) -> str: ...                  # tree of HEAD plus uncommitted tracked changes
    def replayed_tree(self, target: str) -> str | None: ...     # local changes merged onto target; None = conflict
    def target_tree(self, target: str) -> str: ...
    def describe_local_changes(self, target: str) -> str: ...   # commits and files, for the PR body
    def commit_onto(self, tree: str, target: str, message: str) -> str: ...  # one commit, parent target
    def secret_findings(self, base: str, sha: str) -> list[str]: ...   # what the scanner flagged
    def pr_for_commit(self, sha: str) -> tuple[int, str] | None: ...   # a PR whose history holds sha
    def push_branch(self, sha: str, branch: str, expected: str) -> None: ...  # only over `expected` ("" = new)
    def open_pr(self, branch: str, title: str, body: str) -> int: ...  # the PR number (reused if open)
    def pr_status(self, number: int) -> tuple[str, str]: ...     # (OPEN|MERGED|CLOSED, head commit)
    def pr_contains(self, number: int, sha: str) -> bool: ...    # sha is in the pull request's history
    def reset_hard(self, sha: str) -> None: ...


@dataclasses.dataclass
class State:
    deployed: str = ""          # the last commit deployed successfully
    failed: str = ""            # the last commit whose deploy failed (reported, never retried)
    waiting: str = ""           # the commit waiting on a gate, and since when (unix seconds)
    waiting_since: float = 0.0
    waiting_reported: bool = False
    waiting_reason: str = ""
    deploying_from: str = ""     # the head before the fast-forward of the deploy in progress
    # The agent drained for a deploy: since when (0 = not draining), and the commit a drain gave up on
    # (it is not drained for again; a newer commit is).
    drain_since: float = 0.0
    drain_abandoned: str = ""
    drain_target: str = ""          # the commit the running drain was started for
    drain_reclaimed: bool = False   # this drain already reclaimed the running kanban tasks
    # Since when the stack has been behind origin/main with a deploy waiting: unlike waiting_since, a
    # newer commit does not restart it, so steady merges cannot postpone the drain forever.
    behind_since: float = 0.0
    # Changes found on the checkout outside a pull request: their tree and since when unchanged, and
    # the pull request that holds them (its number, branch and head commit, and the tree it holds).
    local_tree: str = ""
    local_tree_since: float = 0.0
    rescue_pr: int = 0
    rescue_branch: str = ""
    rescue_sha: str = ""
    rescue_tree: str = ""
    rescue_blocked_tree: str = ""   # "<tree>:<origin/main>" the rescue could not push (secrets, a conflict), and why
    rescue_blocked_reason: str = ""
    last_result: str = ""
    last_log: str = ""
    updated_at: str = ""

    @classmethod
    def load(cls, path: Path) -> State:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        if not isinstance(doc, dict):
            raise ValueError("the state file does not hold a JSON object")
        fields = {field.name for field in dataclasses.fields(cls)}
        return cls(**{key: value for key, value in doc.items() if key in fields})

    def save(self, path: Path) -> None:
        self.updated_at = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            f.write(json.dumps(dataclasses.asdict(self), indent=2) + "\n")
            f.flush()
            os.fsync(f.fileno())   # a power loss must not leave an empty file behind the rename
        os.replace(tmp, path)


def short(sha: str) -> str:
    return sha[:12]


def blocking_gate(host: Host) -> str | None:
    """Why the stack cannot be recreated right now, or None when every runtime gate holds."""
    try:
        if host.gpu_leased():
            return "a GPU lease is held"
        jobs = host.running_jobs()
        if jobs:
            return f"a one-off job is running ({', '.join(jobs)})"
        busy = host.agent_busy()
        if busy:
            return f"{AGENT_BUSY} ({busy})"
        # Last, with the agent idle (its turns are what keep the smart model in use): the apply starts
        # the fast chat engine, so the slot goes back to it first. The switch refuses while someone
        # else is using the smart model.
        if host.chat_slot_displaced() and not host.yield_chat_slot():
            return "the smart chat model is in use"
    except GateUnknown as e:
        return f"a gate could not be read: {e}"
    return None


def checkout_problem(host: Host, target: str) -> str | None:
    """Why the checkout cannot be fast-forwarded to `target`, or None."""
    branch = host.branch()
    if branch != BRANCH:
        return f"the checkout is on {branch}, not {BRANCH}"
    dirty = host.dirty_files()
    if dirty:
        shown = ", ".join(dirty[:5]) + (" ..." if len(dirty) > 5 else "")
        return f"the checkout has uncommitted changes ({shown})"
    if not host.is_ancestor(host.head(), target):
        return f"the checkout's {BRANCH} has commits that are not on {REMOTE}/{BRANCH}"
    return None


def has_local_changes(host: Host, target: str) -> bool:
    """Whether main carries work that is not on origin/main: commits, or uncommitted changes to
    tracked files. Another branch checked out is the operator's own doing and is left alone."""
    if host.branch() != BRANCH:
        return False
    return bool(host.dirty_files()) or not host.is_ancestor(host.head(), target)


def _clear_rescue(state: State) -> None:
    state.local_tree, state.local_tree_since = "", 0.0
    state.rescue_pr, state.rescue_branch, state.rescue_sha, state.rescue_tree = 0, "", "", ""
    state.rescue_blocked_tree, state.rescue_blocked_reason = "", ""


def _back_on_target(host: Host, state: State, state_path: Path, target: str, why: str) -> None:
    """Drop the checkout's own changes. It goes back to the commit the running stack was deployed
    from, not ahead to origin/main: containers mount scripts from the checkout, so a checkout ahead
    of them changes how they start before any gate has passed. The deploy fast-forwards it from
    there once its gates pass. With no deployed commit on record (or one origin/main no longer
    holds), origin/main is the only known-good tree."""
    base = state.deployed if state.deployed and host.is_ancestor(state.deployed, target) else target
    host.reset_hard(base)
    _clear_rescue(state)
    state.save(state_path)
    where = f"the deployed commit ({short(base)})" if base != target else f"{REMOTE}/{BRANCH} ({short(target)})"
    print(f"{why}: the checkout is reset to {where}")


def _holding(number: int, branch: str) -> str:
    return (f"the checkout's changes made outside a pull request are in PR #{number} ({branch}); "
            f"deploys hold until it is merged or closed")


def _rescue(host: Host, state: State, state_path: Path, target: str, now: float) -> str | None:
    """Move changes made on the checkout outside a pull request into one, and reset the checkout
    once that pull request is merged or closed. Returns why the deploy waits, or None when the
    checkout is back on the deployed commit (origin/main when none is recorded)."""
    replayed = host.replayed_tree(target)
    if replayed == host.target_tree(target):
        _back_on_target(host, state, state_path, target, f"the checkout's changes are already on {REMOTE}/{BRANCH}")
        return None

    # Local commits, and nothing uncommitted, that a pull request already holds (an agent committed
    # here and also opened a PR from that commit): that pull request decides, not a rescue.
    if not host.dirty_files() and not state.rescue_branch:
        owner = host.pr_for_commit(host.head())
        if owner:
            number, status = owner
            if status == "OPEN":
                return (f"the checkout's main is at {short(host.head())}, a commit of PR #{number}; "
                        f"deploys hold until it is merged or closed")
            _back_on_target(host, state, state_path, target, f"its commit is in PR #{number} ({status.lower()})")
            _report(host, f"The deploy checkout's local commit belongs to PR #{number} ({status.lower()}): "
                          f"the checkout is back on `{REMOTE}/{BRANCH}`.")
            return None

    tree = host.local_tree()
    if tree != state.local_tree:
        state.local_tree, state.local_tree_since = tree, now
        state.save(state_path)

    status, head = "", ""
    if state.rescue_pr:
        status, head = host.pr_status(state.rescue_pr)
    if state.rescue_branch and tree == state.rescue_tree:
        if not state.rescue_pr:
            # Pushed on an earlier pass whose pull request could not be opened: open it now.
            return _open_rescue_pr(host, state, state_path, target, updated=False)
        if status == "OPEN":
            return _holding(state.rescue_pr, state.rescue_branch)
        # A fix pushed on top of the rescued commit (a review round) keeps it in the history.
        if head != state.rescue_sha and not host.pr_contains(state.rescue_pr, state.rescue_sha):
            return (f"PR #{state.rescue_pr} is {status.lower()}, but its history no longer holds the "
                    f"rescued {short(state.rescue_sha)} (head {short(head)}); the checkout is left as it is")
        # The rescued changes are kept on GitHub (the pull request's history), so the checkout can go.
        number, branch = state.rescue_pr, state.rescue_branch
        _back_on_target(host, state, state_path, target, f"PR #{number} is {status.lower()}")
        _report(host, f"PR #{number} (changes rescued from the deploy checkout) is {status.lower()}: the "
                      f"checkout no longer holds them; the changes stay on `{branch}`.")
        return None

    if now - state.local_tree_since < RESCUE_SETTLE_SECONDS:
        return (f"the checkout has changes made outside a pull request; they are saved as one once "
                f"unchanged for {RESCUE_SETTLE_SECONDS // 60} min")
    # A block holds for this tree against this origin/main: either one moving (the conflicting
    # commit reverted, the checkout edited) tries the rescue again.
    blocked_key = f"{tree}:{target}"
    if state.rescue_blocked_tree == blocked_key:
        return state.rescue_blocked_reason

    if replayed is None:
        return _blocked(host, state, state_path, blocked_key,
                        f"the checkout's changes made outside a pull request conflict with "
                        f"{REMOTE}/{BRANCH}; move them by hand")
    # One commit on top of origin/main: exactly what is scanned is what is pushed, and no local
    # history (a secret committed and then removed, say) goes with it.
    sha = host.commit_onto(replayed, target,
                           "Changes found on the deploy checkout\n\n"
                           "Made on the deploy checkout's main outside a pull request, and saved by "
                           "`ordo deploy`.\n")
    findings = host.secret_findings(target, sha)
    if findings:
        return _blocked(host, state, state_path, blocked_key,
                        f"the checkout's changes made outside a pull request were not pushed: the secret "
                        f"scanner flagged {', '.join(findings[:5])}; move them by hand")

    # A pull request still open for earlier changes, and still holding only the rescue's own commit,
    # is updated in place. One that someone has pushed to (a review fix) is never pushed over: the
    # newer changes get their own pull request.
    reuse = bool(state.rescue_pr) and status == "OPEN" and head == state.rescue_sha
    if reuse:
        branch, expected = state.rescue_branch, state.rescue_sha
    else:
        branch = RESCUE_BRANCH_PREFIX + dt.datetime.fromtimestamp(now, dt.UTC).strftime("%Y%m%dT%H%M%SZ")
        expected = ""
    host.push_branch(sha, branch, expected)
    # Recorded before the pull request is opened: a pass that fails here retries the opening only.
    state.rescue_branch, state.rescue_sha, state.rescue_tree = branch, sha, tree
    if not reuse:
        state.rescue_pr = 0
    state.save(state_path)
    return _open_rescue_pr(host, state, state_path, target, updated=reuse)


def _blocked(host: Host, state: State, state_path: Path, key: str, reason: str) -> str:
    """Changes the rescue cannot push: reported once, and not tried again until the tree or
    origin/main changes (`key` is both)."""
    if state.rescue_blocked_tree != key:
        state.rescue_blocked_tree, state.rescue_blocked_reason = key, reason
        state.save(state_path)
        _report(host, f"Deploy holds: {reason}.")
    return reason


def _open_rescue_pr(host: Host, state: State, state_path: Path, target: str, *, updated: bool) -> str:
    body = ("`ordo deploy` found these changes on the deploy checkout's `main`, made outside a pull "
            "request, and saved them here (replayed onto `origin/main` as one commit) instead of "
            "discarding them. Deploys hold while this pull request is open.\n\n"
            "- **Merge** it to keep the changes.\n"
            "- **Close** it to drop them; they stay on this pull request.\n\n"
            "Either way the checkout then drops them and deploying resumes.\n\n"
            + host.describe_local_changes(target))
    number = host.open_pr(state.rescue_branch, f"Changes found on the deploy checkout ({short(state.rescue_sha)})",
                          body)
    state.rescue_pr = number
    state.save(state_path)
    verb = "updated" if updated else "opened"
    print(f"saved the checkout's changes as PR #{number} ({state.rescue_branch}, {verb})")
    _report(host, f"Changes made on the deploy checkout outside a pull request are saved as PR #{number} "
                  f"(`{state.rescue_branch}`, {verb}). Deploys hold until it is merged or closed.")
    return _holding(number, state.rescue_branch)


def _drain(host: Host, state: State, state_path: Path, target: str, reason: str, now: float) -> str:
    """Pause the agent's new work when it is the only thing holding a long-waiting deploy, and give the
    drain up when it takes too long. Returns the reason the deploy waits, with the drain's part in it."""
    agent_only = reason.startswith(AGENT_BUSY)
    if state.drain_since:
        if now - state.drain_since < DRAIN_MAX_SECONDS:
            if agent_only and not state.drain_reclaimed and now - state.drain_since >= DRAIN_RECLAIM_AFTER_SECONDS:
                return _reclaim_kanban(host, state, state_path, target, reason)
            return f"{reason}; draining since {_clock(state.drain_since)}: new work is paused until the deploy runs"
        _release_drain(host, state, state_path)
        if not state.drain_since:   # lifted: a failed lift keeps the drain recorded, retried next pass
            state.drain_abandoned = target
            state.save(state_path)
            _report(host, f"Deploy of `{short(target)}` gave up draining the agent after "
                          f"{DRAIN_MAX_SECONDS // 60} min ({reason}); new work is resumed and the deploy waits "
                          f"for an idle agent.")
        return reason
    waited = now - state.behind_since if state.behind_since else 0.0
    if not agent_only or waited < DRAIN_AFTER_SECONDS or state.drain_abandoned == target:
        return reason
    try:
        paused = host.agent_pause()
        if paused is not None:
            # Someone else's pause: new work is already held, and it is theirs to lift.
            return f"{reason}; the agent is paused by someone else ({paused or 'no reason given'})"
        host.pause_agent(f"{DRAIN_REASON} for {short(target)}")
    except GateUnknown as e:
        return f"{reason}; the agent could not be paused for a drain: {e}"
    state.drain_since = now
    state.drain_target = target
    state.save(state_path)
    _report(host, f"Deploy of `{short(target)}` has waited {int(waited // 60)} min on a busy agent: new cron, "
                  f"kanban and chat work is paused until in-flight work finishes and the deploy runs.")
    return f"{reason}; draining since {_clock(now)}: new work is paused until the deploy runs"


def _reclaim_kanban(host: Host, state: State, state_path: Path, target: str, reason: str) -> str:
    """Reclaim every running kanban task once per drain, so a long-running worker cannot hold the
    deploy until the drain gives up. Each task goes back to `ready` with a comment saying why."""
    why = f"interrupted for the deploy of {short(target)}; the dispatcher runs it again after the deploy"
    try:
        tasks = host.running_kanban_tasks()
        for task in tasks:
            host.reclaim_kanban_task(task, why)
    except GateUnknown as e:
        return f"{reason}; the running kanban tasks could not be reclaimed: {e}"
    state.drain_reclaimed = True
    state.save(state_path)
    if tasks:
        _report(host, f"Deploy of `{short(target)}`: the drain reclaimed {len(tasks)} running kanban task(s) "
                      f"({', '.join(tasks)}); they run again after the deploy.")
    return f"{reason}; draining since {_clock(state.drain_since)}: reclaimed {len(tasks)} kanban task(s)"


def _release_drain(host: Host, state: State, state_path: Path) -> None:
    """Lift the drain's pause, and only the drain's: a pause someone set or replaced since is left.
    A pause that cannot be read or lifted keeps the drain recorded, so the next pass tries again."""
    if not state.drain_since:
        return
    try:
        paused = host.agent_pause()
        if paused is not None and paused.startswith(DRAIN_REASON):
            host.resume_agent()
    except GateUnknown as e:
        print(f"could not lift the drain's pause (tried again next pass): {e}", file=sys.stderr)
        return
    state.drain_since = 0.0
    state.drain_reclaimed = False
    state.save(state_path)
    print("the drain's pause is lifted: new agent work resumes")


def _clock(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.UTC).strftime("%H:%M UTC")


def _wait(host: Host, state: State, state_path: Path, target: str, reason: str, now: float) -> int:
    if state.waiting != target:
        state.waiting, state.waiting_since, state.waiting_reported = target, now, False
        state.waiting_reason = ""
    subject = "Deploy" if target == UNFETCHED else f"Deploy of `{short(target)}`"
    # Printed when the reason changes, not on every pass: a wait can last hours, two minutes apart.
    if reason != state.waiting_reason:
        print(f"{subject} waiting: {reason}")
        state.waiting_reason = reason
    report = not state.waiting_reported and now - state.waiting_since >= WAIT_REPORT_SECONDS
    if report:
        state.waiting_reported = True
    # Saved before reporting: a report that fails must never lose the recorded state.
    state.save(state_path)
    if report:
        minutes = int((now - state.waiting_since) // 60)
        _report(host, f"{subject} has waited {minutes} min: {reason}.")
    return 0


def _finish(host: Host, state: State, state_path: Path, target: str, *, ok: bool, result: str,
            log: Path) -> int:
    _release_drain(host, state, state_path)
    state.waiting, state.waiting_since, state.waiting_reported, state.waiting_reason = "", 0.0, False, ""
    state.deploying_from = ""
    state.drain_abandoned = ""
    state.behind_since = 0.0
    state.last_result, state.last_log = result, str(log)
    if ok:
        state.deployed, state.failed = target, ""
    else:
        state.failed = target
    # Saved before reporting: a report that fails must never turn a recorded result into a retry.
    state.save(state_path)
    print(f"deploy of {short(target)}: {result}")
    if ok:
        _report(host, f"Deployed `{short(target)}`: {result}.")
    else:
        _report(host, f"Deploy of `{short(target)}` failed: {result}. Log: `{log}`. "
                      f"Not retried; the next commit on {BRANCH} deploys.")
    return 0 if ok else 1


def _report(host: Host, text: str) -> None:
    """Post to the operator's channel. Reporting is best effort: its failure is logged, never raised."""
    try:
        host.notify(text)
    except Exception as e:  # noqa: BLE001 - a broken webhook must not break the deploy's bookkeeping
        print(f"could not post the report: {type(e).__name__}: {e}", file=sys.stderr)


def run_once(host: Host, *, out: Path, now: float | None = None) -> int:
    """One pass: deploy origin/main if it moved and every gate holds. 0 = deployed, nothing to do,
    or waiting; 1 = the deploy failed."""
    now = time.time() if now is None else now
    deploy_dir = out / "deploy"
    state_path = deploy_dir / "state.json"
    try:
        state = State.load(state_path)
    except (ValueError, OSError) as e:
        # A damaged file (a power loss mid-write), or one that cannot be read at all, would crash
        # every pass. Set it aside and start clean: the next deploy is a full apply, which changes
        # nothing that is already current.
        aside = state_path.with_name(f"{state_path.name}.unreadable-{int(now)}")
        os.replace(state_path, aside)
        state = State()
        state.save(state_path)
        # The lost state may have recorded a drain: its pause would hold the agent's new work for good.
        try:
            paused = host.agent_pause()
            lifted = paused is not None and paused.startswith(DRAIN_REASON)
            if lifted:
                host.resume_agent()
            pause_note = " A drain's pause on the agent was lifted." if lifted else ""
        except GateUnknown as unknown:   # not `e`: leaving this block would unbind the error reported below
            pause_note = f" The agent's pause could not be checked ({unknown}): run `hermes resume` if it is paused."
        _report(host, f"Deploy: the state file was unreadable ({e}) and was set aside as `{aside.name}`. "
                      f"Deploys continue from a clean state.{pause_note}")

    try:
        target = host.fetch()
    except GateUnknown as e:
        if state.drain_since and now - state.drain_since >= DRAIN_MAX_SECONDS:
            _release_drain(host, state, state_path)   # the drain's time cap holds through an outage too
            if not state.drain_since:                 # lifted: as in _drain, not retried for that commit
                state.drain_abandoned = state.drain_target
                state.save(state_path)
                named = f" of `{short(state.drain_target)}`" if state.drain_target else ""
                _report(host, f"Deploy{named} gave up draining the agent after "
                              f"{DRAIN_MAX_SECONDS // 60} min (origin/{BRANCH} could not be fetched: {e}); "
                              f"new work is resumed.")
        return _wait(host, state, state_path, UNFETCHED, f"origin/{BRANCH} could not be fetched: {e}", now)
    if target in (state.deployed, state.failed):
        _release_drain(host, state, state_path)
        state.behind_since = 0.0
        if state.waiting:   # a wait (an unreachable remote, say) that resolved into nothing to do
            state.waiting, state.waiting_since, state.waiting_reported, state.waiting_reason = "", 0.0, False, ""
            state.save(state_path)
        return 0

    try:
        problem = checkout_problem(host, target)
        if problem and has_local_changes(host, target):
            problem = _rescue(host, state, state_path, target, now) or checkout_problem(host, target)
        elif (state.local_tree or state.rescue_branch) and host.branch() == BRANCH:
            # The checkout's main was cleaned some other way: forget the rescue (its PR stays on
            # GitHub), so later, unrelated changes are never pushed into it. Another branch checked
            # out for a while is not that: the rescue is kept for when main is back.
            _clear_rescue(state)
            state.save(state_path)
    except GateUnknown as e:
        problem = f"the checkout could not be read: {e}"
    problem = problem or blocking_gate(host)
    if problem:
        if state.waiting != target:
            state.waiting, state.waiting_since, state.waiting_reported, state.waiting_reason = target, now, False, ""
        if not state.behind_since:
            state.behind_since = now
        return _wait(host, state, state_path, target, _drain(host, state, state_path, target, problem, now), now)

    stamp = dt.datetime.fromtimestamp(now, dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    log = deploy_dir / "logs" / f"{stamp}-{short(target)}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    try:
        return _deploy(host, state, state_path, target, log, now)
    except Exception as e:  # noqa: BLE001 - a crash mid-deploy is a failed deploy, reported once
        return _finish(host, state, state_path, target, ok=False, result=f"crashed: {type(e).__name__}: {e}",
                       log=log)


def _deploy(host: Host, state: State, state_path: Path, target: str, log: Path, now: float) -> int:
    """Fast-forward, build, re-check the gates, apply."""
    # What the stack ran before this deploy: the last commit deployed, else the head before the
    # fast-forward (saved, because a pass that waits after its build has already fast-forwarded).
    previous = state.deployed or state.deploying_from or host.head()
    state.deploying_from = previous
    state.save(state_path)
    if not host.fast_forward(target):
        return _finish(host, state, state_path, target, ok=False, result="the fast-forward failed", log=log)
    if host.build(log) != 0:
        return _finish(host, state, state_path, target, ok=False, result="`ordo build --all` failed", log=log)
    # The build took minutes: a lease, an eval or a turn may have started since the first check.
    problem = blocking_gate(host)
    if problem:
        return _wait(host, state, state_path, target, problem, now)
    code = host.apply(log)
    if code == APPLY_REFUSED:
        return _wait(host, state, state_path, target,
                     f"`ordo apply` refused before recreating anything (log: {log})", now)
    if code != 0:
        return _finish(host, state, state_path, target, ok=False, result="`ordo apply` failed", log=log)
    code = _finish(host, state, state_path, target, ok=True, result=f"{short(previous)} -> {short(target)}",
                   log=log)
    _prune(host, log)
    return code


def _prune(host: Host, log: Path) -> None:
    """Drop the builds this deploy replaced. Runs after the result is recorded, so a cleanup that
    fails or crashes never turns a deployed commit into a failed one; its failure is reported."""
    try:
        code = host.prune_images(log)
    except Exception as e:  # noqa: BLE001 - housekeeping must not break the deploy's bookkeeping
        code, why = 1, f"{type(e).__name__}: {e}"
    else:
        why = f"log: `{log}`"
    if code != 0:
        _report(host, f"Image cleanup after the deploy failed ({why}); old builds stay on disk until "
                      "the next deploy cleans up.")


# --------------------------------------------------------------------------- #
# The real host.
# --------------------------------------------------------------------------- #


class RealHost:
    def __init__(self, *, out: Path, project: str, repo: Path = REPO_ROOT):
        self.out = Path(out)
        self.project = project
        self.repo = repo

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        """Run git in the checkout. GateUnknown when it cannot run, or (with `check`) fails: a
        checkout git cannot read (a stale index.lock, say) holds the deploy like any gate."""
        try:
            # UTF-8 explicitly: the Windows default code page cannot decode every diff.
            proc = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=300)
        except (OSError, subprocess.SubprocessError) as e:
            raise GateUnknown(f"git {args[0]}: {e}") from e
        if check and proc.returncode != 0:
            raise GateUnknown(f"git {' '.join(args)}: {(proc.stderr or proc.stdout).strip()}")
        return proc

    def fetch(self) -> str:
        self._git("fetch", "--quiet", REMOTE, BRANCH)
        return self._git("rev-parse", f"{REMOTE}/{BRANCH}").stdout.strip()

    def head(self) -> str:
        return self._git("rev-parse", "HEAD").stdout.strip()

    def branch(self) -> str:
        return self._git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()

    def dirty_files(self) -> list[str]:
        lines = self._git("status", "--porcelain", "--untracked-files=no").stdout.splitlines()
        return [line[3:] for line in lines if line.strip()]

    def is_ancestor(self, older: str, newer: str) -> bool:
        return self._git("merge-base", "--is-ancestor", older, newer, check=False).returncode == 0

    def fast_forward(self, sha: str) -> bool:
        return self._git("merge", "--ff-only", "--quiet", sha, check=False).returncode == 0

    def _local_commit(self) -> str:
        # `git stash create` writes a commit of the index and working tree (tracked files only)
        # without touching either, and prints nothing when there is nothing uncommitted.
        return self._git("stash", "create").stdout.strip() or self.head()

    def local_tree(self) -> str:
        return self._git("rev-parse", f"{self._local_commit()}^{{tree}}").stdout.strip()

    def replayed_tree(self, target: str) -> str | None:
        local = self._local_commit()
        base = self._git("merge-base", "HEAD", target).stdout.strip()
        proc = self._git("merge-tree", "--write-tree", "--merge-base", base, target, local, check=False)
        if proc.returncode == 1:
            return None    # a conflict
        if proc.returncode != 0:
            raise GateUnknown(f"git merge-tree: {(proc.stderr or proc.stdout).strip()[:200]}")
        return proc.stdout.split()[0]

    def target_tree(self, target: str) -> str:
        return self._git("rev-parse", f"{target}^{{tree}}").stdout.strip()

    def describe_local_changes(self, target: str) -> str:
        commits = self._git("log", "--format=- %h %an: %s", f"{target}..HEAD").stdout.strip()
        dirty = self.dirty_files()
        parts = [f"**Local commits replayed here (not on `{REMOTE}/{BRANCH}`):**\n{commits}" if commits else "",
                 "**Uncommitted changes:**\n" + "\n".join(f"- `{name}`" for name in dirty) if dirty else ""]
        return "\n\n".join(part for part in parts if part)

    def commit_onto(self, tree: str, target: str, message: str) -> str:
        return self._git("commit-tree", tree, "-p", target, "-m", message).stdout.strip()

    def secret_findings(self, base: str, sha: str) -> list[str]:
        # The scanner must see the bytes that land in the repo. A plain `git diff` prints only
        # "Binary files differ" for a binary (and --binary encodes hunks base85), so its content
        # would never reach TruffleHog; materialize every file the commit changes, at the commit.
        scan = self.out / "deploy" / "secret-scan"
        try:
            shutil.rmtree(scan, ignore_errors=True)
            scan.mkdir(parents=True)
            entries = self._git("diff", "--name-status", "-z", base, sha).stdout.split("\0")
            paths: list[str] = []
            i = 0
            while i < len(entries):
                status = entries[i]
                i += 1
                if not status:
                    continue
                if status[0] in ("R", "C"):      # rename/copy records carry old and new names
                    i += 1
                elif status[0] == "D":           # deleted: gone at sha, nothing to scan
                    i += 1
                    continue
                if i < len(entries):
                    paths.append(entries[i])
                    i += 1
            for path in paths:
                # Bytes, not text: the scanner sees exactly what is pushed, whatever its encoding.
                raw = subprocess.run(["git", "-C", str(self.repo), "show", f"{sha}:{path}"],
                                     capture_output=True, timeout=300, check=True).stdout
                dest = scan / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
            proc = subprocess.run(
                ["docker", "run", "--rm", "--network", "none", "-v", f"{scan.resolve()}:/scan:ro", TRUFFLEHOG_IMAGE,
                 "filesystem", "/scan", "--results=verified,unknown,unverified", "--exclude-detectors=lob",
                 "--no-verification", "--no-update", "--fail", "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
        except (OSError, subprocess.SubprocessError) as e:
            raise GateUnknown(f"the secret scanner could not run: {e}") from e
        finally:
            shutil.rmtree(scan, ignore_errors=True)
        if proc.returncode == 0:
            return []
        if proc.returncode != TRUFFLEHOG_FOUND:
            raise GateUnknown(f"the secret scanner failed: {(proc.stderr or proc.stdout).strip()[-200:]}")
        found = []
        for line in proc.stdout.splitlines():
            try:
                found.append(json.loads(line).get("DetectorName") or "a secret")
            except json.JSONDecodeError:
                continue
        return sorted(set(found)) or ["a secret"]

    def pr_for_commit(self, sha: str) -> tuple[int, str] | None:
        doc = self._gh("pr", "list", "--search", sha, "--state", "all", "--json", "number,state")
        try:
            candidates = [(int(pr["number"]), str(pr["state"])) for pr in json.loads(doc or "[]")]
        except (ValueError, KeyError, TypeError) as e:
            raise GateUnknown(f"gh pr list: unreadable: {doc[:200]}") from e
        for number, state in candidates:   # a search hit is only a hint; the history decides
            if self.pr_contains(number, sha):
                return number, state
        return None

    def push_branch(self, sha: str, branch: str, expected: str) -> None:
        if not branch.startswith(RESCUE_BRANCH_PREFIX):
            raise ValueError(f"refusing to push {branch}: only {RESCUE_BRANCH_PREFIX} branches are the rescue's own")
        # Only over the commit the rescue itself pushed ("" = the branch must not exist yet): a push
        # someone made in between makes this fail instead of being overwritten.
        self._git("push", "--quiet", f"--force-with-lease=refs/heads/{branch}:{expected}", REMOTE,
                  f"{sha}:refs/heads/{branch}")

    def _gh(self, *args: str, stdin: str | None = None) -> str:
        try:
            proc = subprocess.run(["gh", *args], cwd=self.repo, input=stdin, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=120)
        except (OSError, subprocess.SubprocessError) as e:
            raise GateUnknown(f"gh {args[0]}: {e}") from e
        if proc.returncode != 0:
            raise GateUnknown(f"gh {' '.join(args[:2])}: {(proc.stderr or proc.stdout).strip()[:200]}")
        return proc.stdout.strip()

    def open_pr(self, branch: str, title: str, body: str) -> int:
        existing = self._gh("pr", "list", "--head", branch, "--state", "open", "--json", "number",
                            "--jq", ".[0].number // empty")
        if existing:
            return int(existing)
        url = self._gh("pr", "create", "--base", BRANCH, "--head", branch, "--title", title,
                       "--body-file", "-", stdin=body)
        try:
            return int(url.rstrip("/").rsplit("/", 1)[1])
        except (IndexError, ValueError) as e:
            raise GateUnknown(f"gh pr create printed no pull request URL: {url[:200]}") from e

    def pr_status(self, number: int) -> tuple[str, str]:
        doc = self._gh("pr", "view", str(number), "--json", "state,headRefOid")
        try:
            report = json.loads(doc)
            return str(report["state"]), str(report["headRefOid"])
        except (ValueError, KeyError) as e:
            raise GateUnknown(f"gh pr view {number}: unreadable: {doc[:200]}") from e

    def pr_contains(self, number: int, sha: str) -> bool:
        # GitHub keeps refs/pull/<n>/head even after the head branch is deleted on merge.
        ref = f"refs/deploy-rescue/pull-{number}"
        self._git("fetch", "--quiet", REMOTE, f"+refs/pull/{number}/head:{ref}")
        try:
            return self.is_ancestor(sha, ref)
        finally:
            self._git("update-ref", "-d", ref, check=False)

    def reset_hard(self, sha: str) -> None:
        self._git("reset", "--hard", "--quiet", sha)

    def gpu_leased(self) -> bool:
        try:
            gpu = bringup.read_gpu_status(self.project)
            return gpu is not None and bringup.is_leased(gpu)
        except bringup.LeaseUnknown as e:
            raise GateUnknown(str(e)) from e

    def chat_slot_displaced(self) -> bool:
        try:
            gpu = bringup.read_gpu_status(self.project)
        except bringup.LeaseUnknown as e:
            raise GateUnknown(str(e)) from e
        return gpu is not None and bool(bringup.displaced_residents(gpu))

    def yield_chat_slot(self) -> bool:
        try:
            container = bringup.find_running_container(self.project, compose.CHAT_SWITCH_SERVICE)
        except bringup.LeaseUnknown as e:
            raise GateUnknown(str(e)) from e
        if container is None:
            # Nobody is using the smart model through a switch that is not running, and nothing but
            # the switch gives the slot back: say so instead of "in use". A started switch puts the
            # fast model back by itself.
            raise GateUnknown(f"{compose.CHAT_SWITCH_SERVICE} is not running while the smart chat model has the "
                              f"GPU chat slot; start it (`ordo up {compose.CHAT_SWITCH_SERVICE}`) and it gives the "
                              f"slot back")
        proc = self._docker(["exec", container, "python", "-c", _YIELD_SCRIPT], timeout=YIELD_TIMEOUT_SECONDS)
        try:
            return json.loads(proc.stdout)["yielded"] is True
        except (ValueError, KeyError, TypeError) as e:
            raise GateUnknown(f"{container} did not answer /yield: {(proc.stderr or proc.stdout).strip()[-200:]}") from e

    def running_jobs(self) -> list[str]:
        proc = self._docker(["ps", "--filter", f"label=com.docker.compose.project={self.project}",
                             "--filter", "label=com.docker.compose.oneoff=True",
                             "--filter", "status=running", "--format", "{{.Names}}"])
        return proc.stdout.split()

    def agent_busy(self) -> str | None:
        try:
            container = bringup.find_running_container(self.project, AGENT_SERVICE)
        except bringup.LeaseUnknown as e:
            raise GateUnknown(str(e)) from e
        if container is None:
            return None
        proc = self._docker(["exec", container, "python3", "-c", _AGENT_BUSY_SCRIPT])
        try:
            report = json.loads(proc.stdout)
            active = int(report["active_agents"])
            sessions = list(report["cli_sessions"])
        except (ValueError, KeyError, TypeError) as e:
            raise GateUnknown(f"the agent's activity is unreadable: {proc.stdout.strip()[:200]}") from e
        reasons = []
        if active:
            reasons.append(f"{active} turn(s) in flight")
        if sessions:
            reasons.append(f"CLI session(s): {'; '.join(sessions)}")
        return ", ".join(reasons) or None

    def _agent_container(self) -> str | None:
        try:
            return bringup.find_running_container(self.project, AGENT_SERVICE)
        except bringup.LeaseUnknown as e:
            raise GateUnknown(str(e)) from e

    def agent_pause(self) -> str | None:
        container = self._agent_container()
        if container is None:
            # Not "not paused": the pause file lives in the agent's volume and outlasts the container.
            raise GateUnknown("the agent container is not running")
        proc = self._docker(["exec", container, "python3", "-c", _AGENT_PAUSE_SCRIPT])
        try:
            report = json.loads(proc.stdout)
            paused, reason = bool(report["paused"]), report["reason"]
        except (ValueError, KeyError, TypeError) as e:
            raise GateUnknown(f"the agent's pause is unreadable: {proc.stdout.strip()[:200]}") from e
        return str(reason or "") if paused else None

    def pause_agent(self, reason: str) -> None:
        container = self._agent_container()
        if container is None:
            raise GateUnknown("the agent container is not running")
        # As the hermes user, so the sentinel belongs to the agent like one an operator's `hermes pause` writes.
        self._docker(["exec", "--user", "hermes", container, "hermes", "pause", "--reason", reason])

    def resume_agent(self) -> None:
        container = self._agent_container()
        if container is None:
            raise GateUnknown("the agent container is not running")
        self._docker(["exec", "--user", "hermes", container, "hermes", "resume"])

    def running_kanban_tasks(self) -> list[str]:
        container = self._agent_container()
        if container is None:
            return []
        proc = self._docker(["exec", "--user", "hermes", container, "hermes", "kanban", "list",
                             "--status", "running", "--json"])
        try:
            return [str(task["id"]) for task in json.loads(proc.stdout or "[]")]
        except (ValueError, KeyError, TypeError) as e:
            raise GateUnknown(f"the kanban board is unreadable: {proc.stdout.strip()[:200]}") from e

    def reclaim_kanban_task(self, task_id: str, reason: str) -> None:
        container = self._agent_container()
        if container is None:
            raise GateUnknown("the agent container is not running")
        self._docker(["exec", "--user", "hermes", container, "hermes", "kanban", "comment", "--author", "ordo-deploy",
                      task_id, f"Reclaimed: {reason}."])
        self._docker(["exec", "--user", "hermes", container, "hermes", "kanban", "reclaim", "--reason", reason,
                      task_id])

    def _docker(self, args: list[str], timeout: float = 60) -> subprocess.CompletedProcess[str]:
        try:
            proc = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  timeout=timeout)
        except (OSError, subprocess.SubprocessError) as e:
            raise GateUnknown(f"docker {args[0]}: {e}") from e
        if proc.returncode != 0:
            raise GateUnknown(f"docker {args[0]}: {(proc.stderr or proc.stdout).strip()[:200]}")
        return proc

    def _ordo(self, args: list[str], log: Path) -> int:
        with log.open("a", encoding="utf-8") as stream:
            stream.write(f"\n$ ordo {' '.join(args)}\n")
            stream.flush()
            return subprocess.run([sys.executable, "-m", "ordo", *args, "--out", str(self.out),
                                   "--project", self.project],
                                  cwd=self.repo, stdout=stream, stderr=subprocess.STDOUT).returncode

    def build(self, log: Path) -> int:
        return self._ordo(["build", "--all"], log)

    def apply(self, log: Path) -> int:
        return self._ordo(["apply"], log)

    def prune_images(self, log: Path) -> int:
        return self._ordo(["prune-images"], log)

    def notify(self, text: str) -> None:
        post_to_operator_channel(self.out, f"**Ordo deploy** {text}")


def post_to_operator_channel(out: Path, content: str) -> bool:
    """Post to the operator's Discord channel (the webhook Alertmanager uses). Best effort: no
    webhook set is silent, and an unreachable or malformed one is logged, never raised. Returns
    whether the post was delivered, so a caller that must not lose a post can try again. Every
    scheduled host check (`ordo deploy`, `ordo notes-drift`) reports through here."""
    secret = out / "secrets" / WEBHOOK_SECRET_FILE
    try:
        url = secret.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return False
    if not url:
        return False
    try:
        # Built inside the try: a URL urllib cannot parse (no scheme) raises ValueError here.
        request = urllib.request.Request(url, data=json.dumps({"content": content, "allowed_mentions": {"parse": []}}).encode(),
                                         headers={"Content-Type": "application/json",
                                                  "User-Agent": "ordo-deploy"})
        urllib.request.urlopen(request, timeout=20).close()
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"could not post to Discord: {e}", file=sys.stderr)
        return False
    return True


# --------------------------------------------------------------------------- #
# The lock and the schedule.
# --------------------------------------------------------------------------- #


def acquire_lock(path: Path) -> IO[str] | None:
    """An exclusive OS lock on `path`, held until the returned file is closed, or None when another
    pass holds it. The OS drops the lock when its process dies (Task Scheduler ends a pass at its
    time limit), so a dead pass never blocks the next one. The file itself stays."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("a+", encoding="utf-8")
    try:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        stream.close()
        return None
    return stream


def install_schedule(*, out: Path, project: str, repo: Path = REPO_ROOT) -> int:
    """Register the scheduled task that runs `ordo deploy` every SCHEDULE_MINUTES (Windows), or
    print the crontab line to add (elsewhere). Re-running replaces the task."""
    return install_task(task_name=SCHEDULED_TASK_NAME, minutes=SCHEDULE_MINUTES, command="deploy",
                        out=out, project=project, repo=repo)


def install_task(*, task_name: str, minutes: int, command: str, out: Path, project: str,
                 repo: Path = REPO_ROOT, time_limit_hours: int = 2) -> int:
    """Register the scheduled task that runs `ordo <command>` every `minutes` (Windows), or print the
    crontab line to add (elsewhere). Its state and log live in <out>/<command>/. Re-running replaces
    the task. Every scheduled host job registers through here, so there is one way to schedule.
    A pass that ends by itself needs no limit beyond `time_limit_hours` (2); a task that supervises a
    long-running process passes 0, which Task Scheduler reads as no limit."""
    python = Path(sys.executable)
    args = f"-m ordo {command} --out \"{out}\" --project {project}"
    log = f"{out}/{command}/{command}.log"
    if os.name != "nt":
        print(f"add to the operator's crontab (crontab -e):\n"
              f"*/{minutes} * * * * mkdir -p \"{out}/{command}\" && cd \"{repo}\" && \"{python}\" {args} "
              f">> \"{log}\" 2>&1")
        return 0
    # `conhost --headless` gives the pass a console no window shows, which every git and docker
    # child inherits (a console-less pythonw would open a window for each of them). The task runs
    # as the operator while they are signed in, which is when Docker Desktop runs; registering it
    # needs no elevation and stores no password.
    # The paths reach PowerShell as environment variables, never spliced into its source, so no
    # character in them (an apostrophe, say) can break the script.
    env = dict(os.environ, ORDO_TASK_ARGUMENT=f'--headless "{python}" {args} --log "{log}"',
               ORDO_TASK_DIRECTORY=str(repo), ORDO_TASK_NAME=task_name)
    script = f"""
$action = New-ScheduledTaskAction -Execute 'conhost.exe' -Argument $env:ORDO_TASK_ARGUMENT -WorkingDirectory $env:ORDO_TASK_DIRECTORY
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes {minutes})
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\\$env:USERNAME" -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours {time_limit_hours}) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $env:ORDO_TASK_NAME -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
"""
    proc = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
    if proc.returncode != 0:
        print(f"could not register the scheduled task: {(proc.stderr or proc.stdout).strip()}", file=sys.stderr)
        return 1
    print(f"registered scheduled task '{task_name}': `ordo {command}` every {minutes} min, log {log}")
    return 0


def restart_note(out: Path) -> str | None:
    """What to tell an operator who just stopped the stack on a host where `ordo deploy` has run,
    or None where it never has. There is no way to pause the schedule from here: a pass deploys
    the next commit on origin/main, and `ordo apply` then creates every service that has no
    container, which is the whole stack."""
    if not (Path(out) / "deploy" / "state.json").exists():
        return None
    return (f"note: `ordo deploy` has run on this host. If it is still scheduled, the next change on "
            f"{REMOTE}/{BRANCH} starts the stack again. To keep the stack down, disable the scheduled "
            f"task '{SCHEDULED_TASK_NAME}' (Windows) or remove its crontab line.")


def print_status(out: Path) -> int:
    state = State.load(Path(out) / "deploy" / "state.json")
    print(json.dumps(dataclasses.asdict(state), indent=2))
    return 0

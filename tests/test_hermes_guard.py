"""`hermes_guard.py` (services/hermes/hermes_guard.py): the pre_tool_call guard in Hermes's managed scope.

It must refuse the mistakes it names (changing a live SOUL.md or the hook allowlist, acting on the
agent's own gateway, privilege escalation, commits in the deploy checkout or on a default branch) and let
ordinary work through untouched. Docker calls are judged by the guarded socket, not here.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "services" / "hermes" / "hermes_guard.py"
MANAGED_CONFIG = ROOT / "services" / "hermes" / "managed-config.yaml"


def load_guard():
    spec = importlib.util.spec_from_file_location("hermes_guard", GUARD)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look the module up while the class is built
    spec.loader.exec_module(module)
    return module


guard = load_guard()


def terminal(command: str, workdir: str | None = None) -> dict:
    tool_input = {"command": command}
    if workdir is not None:
        tool_input["workdir"] = workdir
    return {"tool_name": "terminal", "tool_input": tool_input}


def action_for(payload: dict) -> str | None:
    verdict = guard.check(payload)
    return None if verdict is None else verdict.action


# ── ordinary work goes through ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("command", [
    "ls -la /opt/data",
    "cat /opt/data/SOUL.md",
    "grep -n never /opt/data/SOUL.md | head",
    "cp /opt/data/SOUL.md.bak-1 /tmp/old-soul.md",
    "python build_souls.py --check",
    "docker ps --format '{{.Names}}'",
    "docker logs ordo-agent-1 --tail 50",
    "docker restart ordo-comfyui-1",
    "docker run --rm alpine echo hi",
    "docker run --rm --user 0 alpine id",
    "docker exec ordo-comfyui-1 id --user root",
    "hermes gateway status",
    "echo 'sudo is a word in this sentence'",
    "pytest -q tests/",
])
def test_ordinary_commands_pass(command):
    assert action_for(terminal(command)) is None


def test_other_tools_pass():
    assert action_for({"tool_name": "read_file", "tool_input": {"path": "/opt/data/SOUL.md"}}) is None
    assert action_for({"tool_name": "write_file", "tool_input": {"path": "/opt/data/notes/SOUL.md.bak"}}) is None
    assert action_for({"tool_name": "write_file", "tool_input": {"path": "/workspace/data/drafts/post.md"}}) is None


# ── souls and the hook allowlist ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("payload", [
    {"tool_name": "write_file", "tool_input": {"path": "/opt/data/SOUL.md", "content": "x"}},
    {"tool_name": "patch", "tool_input": {"path": "/opt/data/profiles/example/SOUL.md"}},
    terminal("echo 'new rule' >> /opt/data/SOUL.md"),
    terminal("echo x >/opt/data/SOUL.md"),
    terminal("sed -i 's/never/always/' /opt/data/SOUL.md"),
    terminal("cp /tmp/mine.md /opt/data/profiles/ordo/SOUL.md"),
    terminal("cd /opt/data && rm SOUL.md"),
    terminal("python3 build_souls.py --write"),
    {"tool_name": "execute_code", "tool_input": {"code": "Path('/opt/data/SOUL.md').write_text('x')"}},
    {"tool_name": "execute_code", "tool_input": {"code": "open('/opt/data/SOUL.md', 'a').write('x')"}},
])
def test_changing_a_soul_is_blocked(payload):
    verdict = guard.check(payload)
    assert verdict is not None and verdict.action == "block"
    assert "operator" in verdict.message


def test_reading_a_soul_in_python_passes():
    code = "print(open('/opt/data/SOUL.md').read()[:200])"
    assert action_for({"tool_name": "execute_code", "tool_input": {"code": code}}) is None


@pytest.mark.parametrize("payload", [
    {"tool_name": "write_file", "tool_input": {"path": "/opt/data/shell-hooks-allowlist.json"}},
    terminal("echo '{\"approvals\": []}' > /opt/data/shell-hooks-allowlist.json"),
    terminal("hermes hooks revoke '/opt/hermes/.venv/bin/python -I /opt/ordo/hermes_guard.py'"),
])
def test_changing_the_hook_allowlist_is_blocked(payload):
    assert action_for(payload) == "block"


# ── the agent's own gateway ───────────────────────────────────────────────────────


@pytest.mark.parametrize("command", [
    "hermes gateway restart",
    "s6-svc -r /run/service/hermes-gateway",
])
def test_acting_on_its_own_gateway_is_blocked(command):
    verdict = guard.check(terminal(command))
    assert verdict is not None and verdict.action == "block"
    assert "own gateway" in verdict.message


# ── privilege ───────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("command", [
    "sudo apt-get install jq",
    "su root -c id",
    "ls && sudo rm -rf /tmp/x",
    "docker exec --user 0 ordo-comfyui-1 id",
    "docker exec -u root:root ordo-comfyui-1 id",
    "docker exec -e A=1 -w /x --user=root ordo-comfyui-1 id",
])
def test_privilege_escalation_is_blocked(command):
    assert action_for(terminal(command)) == "block"


# ── git ─────────────────────────────────────────────────────────────────────────────────────────

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def make_repo(path: Path, branch: str) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", branch, str(path)], check=True)
    return Path(path.as_posix())


@needs_git
def test_commit_in_deploy_checkout_is_blocked(tmp_path, monkeypatch):
    checkout = make_repo(tmp_path / "ordo-ai-stack", "main")
    monkeypatch.setattr(guard, "DEPLOY_CHECKOUT", str(checkout))
    subprocess.run(["git", "-C", str(checkout), "checkout", "-q", "-b", "feature"], check=True)
    verdict = guard.check(terminal("git commit -m x", workdir=checkout.as_posix()))
    assert verdict is not None and "deploy checkout" in verdict.message
    assert action_for(terminal(f"cd {checkout.as_posix()} && git pull")) == "block"
    assert action_for(terminal(f"git -C {checkout.as_posix()} push origin feature")) == "block"
    assert action_for(terminal("git status", workdir=checkout.as_posix())) is None


@needs_git
def test_commit_on_default_branch_is_blocked(tmp_path):
    repo = make_repo(tmp_path / "some-repo", "master")
    assert action_for(terminal("git commit -am fix", workdir=repo.as_posix())) is None   # a scratch repository
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "https://example.com/r.git"], check=True)
    assert action_for(terminal("git commit -am fix", workdir=repo.as_posix())) == "block"
    assert action_for(terminal("git push", workdir=repo.as_posix())) == "block"
    assert action_for(terminal("git push origin HEAD", workdir=repo.as_posix())) == "block"
    assert action_for(terminal("git push origin HEAD:fix/thing", workdir=repo.as_posix())) is None
    assert action_for(terminal("git log --oneline -3", workdir=repo.as_posix())) is None


@needs_git
def test_feature_branch_work_passes(tmp_path):
    repo = make_repo(tmp_path / "worktree", "main")
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "fix/thing"], check=True)
    assert action_for(terminal("git commit -m fix", workdir=repo.as_posix())) is None
    assert action_for(terminal("git push -u origin fix/thing", workdir=repo.as_posix())) is None
    assert action_for(terminal("git push origin HEAD", workdir=repo.as_posix())) is None


@pytest.mark.parametrize("command", [
    "git push origin main",
    "git push origin HEAD:master",
    "git push --force origin +fix:refs/heads/main",
])
def test_push_to_default_branch_is_blocked(command):
    assert action_for(terminal(command)) == "block"


@pytest.mark.parametrize("command", [
    "git commit -m x",                       # a `cd` in an earlier call is not visible here
    "WT=/c/dev/ordo-ai-stack; cd $WT && git commit -m x",
    'git -C "$WT" push',
])
def test_git_write_in_an_unknown_directory_is_refused(command):
    verdict = guard.check(terminal(command))
    assert verdict is not None and "git -C <path>" in verdict.message


def test_git_read_in_an_unknown_directory_passes():
    assert action_for(terminal("git status")) is None


# ── the hook protocol, end to end ───────────────────────────────────────────────────────────────


def run_guard(payload: dict) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(GUARD)], input=json.dumps(payload),
                          capture_output=True, text=True, check=False)


def test_script_prints_a_block_directive():
    result = run_guard(terminal("sudo id"))
    assert result.returncode == 0
    assert json.loads(result.stdout)["action"] == "block"


def test_script_is_silent_when_allowing():
    result = run_guard(terminal("ls"))
    assert result.returncode == 0 and result.stdout == ""


def test_unreadable_payload_fails_so_the_hook_fails_closed():
    result = subprocess.run([sys.executable, str(GUARD)], input="not json",
                            capture_output=True, text=True, check=False)
    assert result.returncode != 0


def test_managed_config_declares_the_guard_fail_closed():
    yaml = pytest.importorskip("yaml")
    config = yaml.safe_load(MANAGED_CONFIG.read_text())
    (hook,) = config["hooks"]["pre_tool_call"]
    assert hook["command"].endswith("/opt/ordo/hermes_guard.py")
    assert hook["fail_closed"] is True
    assert set(hook["matcher"].split("|")) == {"terminal", "execute_code", "write_file", "patch"}
    assert config["hooks_auto_accept"] is True

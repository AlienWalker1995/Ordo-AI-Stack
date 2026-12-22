"""Hermes pre_tool_call guard: refuses the handful of agent actions the souls used to forbid in prose.

Hermes runs this before every `terminal`, `execute_code`, `write_file` and `patch` call (the hook is
declared in the managed scope, /etc/hermes/config.yaml, which only root can change). It reads the
hook payload as JSON on stdin and answers on stdout:

- nothing, exit 0: the call goes ahead;
- {"action": "block", "message": ...}: Hermes refuses the call and shows the agent the message;

The hook is declared fail_closed, so a crash or a timeout here blocks the call rather than letting
it through. Errors are therefore not caught: a payload this script cannot read is refused.

This is a guard against an agent's mistakes, not a security boundary. A determined agent with a shell
can phrase any of these actions in a way no pattern recognises. The boundary is the container's
permissions and the guarded Docker socket that ops-controller serves, which refuses Docker calls that
reach the host or end the stack, so this file has no rule for those. Each rule is narrow on purpose: it
must never refuse ordinary work, and its message says what to do instead.

Stdlib only: it runs on every tool call, under the Hermes virtualenv's Python.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass

# The tree the stack deploys from (the operator's checkout on the default branch, seen through the
# /c/dev mirror mount). Work on the stack happens in a git worktree, which has its own top-level path.
DEPLOY_CHECKOUT = os.environ.get("ORDO_GUARD_DEPLOY_CHECKOUT", "/c/dev/ordo-ai-stack")
DEFAULT_BRANCHES = {"main", "master"}
GIT_TIMEOUT_SECONDS = 3

# git subcommands that change a branch or publish it.
GIT_WRITE_VERBS = {"commit", "push", "merge", "rebase", "cherry-pick", "revert", "am", "reset", "pull"}
# `docker exec` options that take a separate value.
DOCKER_EXEC_VALUE_OPTIONS = {"-u", "--user", "-e", "--env", "-w", "--workdir", "--env-file", "--detach-keys"}
# Commands that change or remove the file named in their arguments.
FILE_WRITE_COMMANDS = {"cp", "mv", "rm", "tee", "truncate", "chmod", "chown", "ln", "install", "dd", "touch"}
# Python calls that write, move or delete a file (for execute_code, which runs Python).
PYTHON_WRITE_PATTERN = re.compile(
    r"write_text|write_bytes|\.unlink\(|os\.remove|os\.replace|os\.rename|os\.chmod|shutil\.(copy|move)"
    r"|open\([^)]*['\"][wax+]"
)
PYTHON_PROGRAM_PATTERN = re.compile(r"^python[0-9.]*$")

SOUL_MESSAGE = (
    "SOUL.md is the operator's: it is built from reviewed fragments and installed from the host. Do "
    "not change a live soul: describe the change you want to the operator, or propose it to the "
    "fragments' repo as a pull request."
)
HOOK_MESSAGE = (
    "The shell-hook allowlist and the guard hook are operator policy. Do not change or revoke them; "
    "tell the operator what the guard refused and why you think it is wrong."
)
OWN_GATEWAY_MESSAGE = (
    "This acts on your own gateway, which drops every running session and can leave the "
    "agent down. The operator restarts or changes it from the host: tell them what you need."
)
PRIVILEGE_MESSAGE = (
    "This raises privileges (root or sudo). A denied permission is the boundary working: report what you "
    "needed and why."
)
DEPLOY_CHECKOUT_MESSAGE = (
    "This changes the deploy checkout, which holds every deploy until the operator clears it. Make the "
    "change on a branch in its own git worktree, run the repo's tests there, push it and open a pull request."
)
DEFAULT_BRANCH_MESSAGE = (
    "This commits to or pushes the default branch directly. Make the change on a branch, push the "
    "branch and open a pull request."
)
UNKNOWN_DIRECTORY_MESSAGE = (
    "This git command does not say which checkout it changes. Name it in the same call, written out in "
    "full: `git -C <path> ...` or the `workdir` argument. A `cd` in an earlier call or a shell variable "
    "does not show it."
)


@dataclass(frozen=True)
class Verdict:
    action: str
    message: str


def main() -> int:
    payload = json.loads(sys.stdin.read())
    verdict = check(payload)
    if verdict is not None:
        print(json.dumps({"action": verdict.action, "message": verdict.message}))
    return 0


def check(payload: dict) -> Verdict | None:
    """The verdict for one tool call, or None to let it run."""
    tool_name = payload.get("tool_name") or ""
    tool_input = payload.get("tool_input") or {}

    if tool_name in ("write_file", "patch"):
        return check_file_write(str(tool_input.get("path") or ""))
    if tool_name == "terminal":
        return check_shell(str(tool_input.get("command") or ""), tool_input.get("workdir"))
    if tool_name == "execute_code":
        return check_python(str(tool_input.get("code") or ""))
    return None


# ── write_file / patch ──────────────────────────────────────────────────────────────────────────


def check_file_write(path: str) -> Verdict | None:
    name = os.path.basename(path)
    if name == "SOUL.md":
        return Verdict("block", SOUL_MESSAGE)
    if name == "shell-hooks-allowlist.json":
        return Verdict("block", HOOK_MESSAGE)
    return None


# ── execute_code ────────────────────────────────────────────────────────────────────────────────


def check_python(code: str) -> Verdict | None:
    writes_files = PYTHON_WRITE_PATTERN.search(code) is not None
    if writes_files and re.search(r"\bSOUL\.md\b(?!\.)", code):
        return Verdict("block", SOUL_MESSAGE)
    if writes_files and "shell-hooks-allowlist.json" in code:
        return Verdict("block", HOOK_MESSAGE)
    return None


# ── terminal ────────────────────────────────────────────────────────────────────────────────────


def check_shell(command: str, workdir: object) -> Verdict | None:
    """Check each simple command of a shell line in order, following `cd` so git sees the right repo."""
    current_dir = workdir if isinstance(workdir, str) and workdir else None
    for words in split_simple_commands(command):
        words = strip_command_prefixes(words)
        if not words:
            continue
        if words[0] == "cd" and len(words) > 1:
            current_dir = resolve_dir(words[1], current_dir)
            continue
        verdict = (
            check_soul_and_hook_files(words)
            or check_own_gateway(words)
            or check_privilege(words)
            or check_docker(words)
            or check_git(words, current_dir)
        )
        if verdict is not None:
            return verdict
    return None


def split_simple_commands(command: str) -> list[list[str]]:
    """The simple commands of a shell line as word lists, split at ; && || | and newlines.

    Redirections stay attached as words (`>`, `>>`, or `>file`), which is what the file checks need.
    A line shlex cannot parse (an unbalanced quote) is split on whitespace instead.
    """
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = command.split()
    commands: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token and set(token) <= set(";&|"):
            commands.append(current)
            current = []
        elif "\n" in token:
            parts = token.split("\n")
            current.append(parts[0])
            for part in parts[1:]:
                commands.append(current)
                current = [part]
        else:
            current.append(token)
    commands.append(current)
    return [[word for word in words if word] for words in commands]


def strip_command_prefixes(words: list[str]) -> list[str]:
    """Drop leading environment assignments and wrappers that do not change what runs (`env`, `nohup`, `time`)."""
    index = 0
    while index < len(words):
        word = words[index]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", word) or word in ("env", "nohup", "time", "command", "exec"):
            index += 1
            continue
        break
    return words[index:]


def resolve_dir(target: str, current_dir: str | None) -> str | None:
    """The directory a command names, or None when only the shell could tell (a variable, `$(...)`)."""
    if "$" in target or "`" in target:
        return None
    if os.path.isabs(target):
        return target
    if current_dir is None:
        return None
    return os.path.normpath(os.path.join(current_dir, target))


def names_file(words: list[str], filename: str) -> bool:
    """True when a word is that file's path (not a backup such as SOUL.md.bak), or a redirect into it."""
    for word in words:
        path = word.lstrip(">")
        if os.path.basename(path) == filename:
            return True
    return False


def writes_to_named_file(words: list[str], filename: str) -> bool:
    if not names_file(words, filename):
        return False
    program = os.path.basename(words[0])
    if program in FILE_WRITE_COMMANDS:
        return True
    if program in ("sed", "perl") and any(word.startswith("-i") for word in words[1:]):
        return True
    # A redirect into the file: `> SOUL.md`, `>> SOUL.md` or `>SOUL.md`.
    for index, word in enumerate(words):
        if word.startswith(">") and word.lstrip(">"):
            if os.path.basename(word.lstrip(">")) == filename:
                return True
        elif word in (">", ">>") and index + 1 < len(words):
            if os.path.basename(words[index + 1]) == filename:
                return True
    return False


def check_soul_and_hook_files(words: list[str]) -> Verdict | None:
    if writes_to_named_file(words, "SOUL.md"):
        return Verdict("block", SOUL_MESSAGE)
    if PYTHON_PROGRAM_PATTERN.match(os.path.basename(words[0])):
        if any(word.endswith("build_souls.py") for word in words) and "--write" in words:
            return Verdict("block", SOUL_MESSAGE)
    if writes_to_named_file(words, "shell-hooks-allowlist.json"):
        return Verdict("block", HOOK_MESSAGE)
    if words[0] == "hermes" and words[1:3] == ["hooks", "revoke"]:
        return Verdict("block", HOOK_MESSAGE)
    return None


def check_own_gateway(words: list[str]) -> Verdict | None:
    program = os.path.basename(words[0])
    if program in ("s6-svc", "s6-rc"):
        return Verdict("block", OWN_GATEWAY_MESSAGE)
    if program == "hermes" and len(words) >= 3 and words[1] == "gateway" and words[2] in ("restart", "stop", "start"):
        return Verdict("block", OWN_GATEWAY_MESSAGE)
    return None


def check_privilege(words: list[str]) -> Verdict | None:
    if os.path.basename(words[0]) in ("sudo", "su", "doas"):
        return Verdict("block", PRIVILEGE_MESSAGE)
    return None


def check_docker(words: list[str]) -> Verdict | None:
    """Root inside another service's container: the image chose an unprivileged user for a reason."""
    if os.path.basename(words[0]) != "docker":
        return None
    arguments = words[2:] if words[1:2] == ["container"] else words[1:]
    if arguments[:1] == ["exec"] and exec_as_root(arguments[1:]):
        return Verdict("block", PRIVILEGE_MESSAGE)
    return None


def exec_as_root(arguments: list[str]) -> bool:
    """`docker exec`'s own --user. After the container's name the words belong to the command it runs."""
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        option, equals, value = arguments[index].partition("=")
        if option in DOCKER_EXEC_VALUE_OPTIONS and not equals:
            index += 1
            value = arguments[index] if index < len(arguments) else ""
        if option in ("-u", "--user") and value.split(":", 1)[0] in ("0", "root"):
            return True
        index += 1
    return False


def check_git(words: list[str], current_dir: str | None) -> Verdict | None:
    if os.path.basename(words[0]) != "git":
        return None
    # `git -C <dir>` options come before the subcommand.
    index = 1
    repo_dir = current_dir
    while index < len(words) and words[index].startswith("-"):
        if words[index] == "-C" and index + 1 < len(words):
            repo_dir = resolve_dir(words[index + 1], current_dir)
            index += 2
        elif words[index] == "-c" and index + 1 < len(words):
            index += 2
        else:
            index += 1
    if index >= len(words):
        return None
    verb = words[index]
    arguments = words[index + 1:]
    if verb not in GIT_WRITE_VERBS:
        return None

    if verb == "push" and pushes_default_branch(arguments):
        return Verdict("block", DEFAULT_BRANCH_MESSAGE)
    if repo_dir is None:
        return Verdict("block", UNKNOWN_DIRECTORY_MESSAGE)
    top_level = git_output(repo_dir, "rev-parse", "--show-toplevel")
    if top_level is not None and os.path.normpath(top_level) == os.path.normpath(DEPLOY_CHECKOUT):
        return Verdict("block", DEPLOY_CHECKOUT_MESSAGE)
    if not git_output(repo_dir, "remote"):
        return None   # a scratch repository: nothing reviews its default branch
    if verb in ("commit", "push") and git_output(repo_dir, "symbolic-ref", "--short", "HEAD") in DEFAULT_BRANCHES:
        # A bare `git push` and `git push origin HEAD` publish the current branch.
        if verb == "commit" or not names_another_branch(arguments):
            return Verdict("block", DEFAULT_BRANCH_MESSAGE)
    return None


def names_another_branch(arguments: list[str]) -> bool:
    positional = [word for word in arguments if not word.startswith("-")]
    return any(refspec.lstrip("+") not in ("HEAD", "@") for refspec in positional[1:])


def pushes_default_branch(arguments: list[str]) -> bool:
    """True when a refspec names main or master as the destination (`main`, `HEAD:main`, `+x:refs/heads/main`)."""
    positional = [word for word in arguments if not word.startswith("-")]
    for refspec in positional[1:]:  # the first positional is the remote
        destination = refspec.lstrip("+").split(":")[-1]
        if destination.removeprefix("refs/heads/") in DEFAULT_BRANCHES:
            return True
    return False


def git_output(repo_dir: str | None, *arguments: str) -> str | None:
    """A git query's output in that directory, or None when it is unknown or not a repository."""
    if repo_dir is None or not os.path.isdir(repo_dir):
        return None
    try:
        result = subprocess.run(
            ["git", "-C", repo_dir, *arguments],
            capture_output=True, text=True, timeout=GIT_TIMEOUT_SECONDS, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


if __name__ == "__main__":
    sys.exit(main())

"""The contribution-rule checker (scripts/ci/pr_rules.py). Real git repositories, no mocks."""
import ast
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("pr_rules_under_test", ROOT / "scripts" / "ci" / "pr_rules.py")
pr_rules = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pr_rules)

EM_DASH = "—"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True)
    return result.stdout.decode("utf-8").strip()


def commit(repo: Path, message: str) -> str:
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "dev@example.com")
    git(tmp_path, "config", "user.name", "Dev")
    git(tmp_path, "config", "commit.gpgsign", "false")
    commit(tmp_path, "first")
    return tmp_path


# ------------------------------------------------------------------ this repo


def test_this_repository_has_no_em_dash_in_tracked_markdown():
    assert pr_rules.markdown_findings() == []


def _evaluated_pep604_union(source: str) -> bool:
    """Whether a PEP 604 `X | Y` union in an annotation runs while the file is imported."""
    tree = ast.parse(source)
    for node in tree.body:
        if (isinstance(node, ast.ImportFrom) and node.module == "__future__"
                and any(alias.name == "annotations" for alias in node.names)):
            return False    # annotations become strings; nothing evaluates at import time

    def has_union(expression: ast.AST) -> bool:
        return any(isinstance(part, ast.BinOp) and isinstance(part.op, ast.BitOr)
                   for part in ast.walk(expression))

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            annotated = [argument.annotation for argument in
                         [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]]
            if node.args.vararg is not None:
                annotated.append(node.args.vararg.annotation)
            if node.args.kwarg is not None:
                annotated.append(node.args.kwarg.annotation)
            annotated.append(node.returns)
            if any(expression is not None and has_union(expression) for expression in annotated):
                return True
        elif isinstance(node, ast.AnnAssign) and node.annotation is not None:
            if has_union(node.annotation):
                return True
    return False


@pytest.mark.parametrize("script", ["pr_rules.py", "changelog_fragments.py"])
def test_pr_rules_imports_under_python_3_9_the_hook_promises(script):
    # .githooks/commit-msg accepts the first Python 3.9+ it finds, but on 3.9 a PEP 604 union
    # in a signature is evaluated when the def statement executes, so without the future import
    # the checker died at import and refused every commit with a bare TypeError (verified on
    # python:3.9-slim: TypeError at `list[str] | None`). AGENTS.md requires the import at the
    # top of every Python file. pr_rules.py imports changelog_fragments.py, so both are held to it.
    source = (ROOT / "scripts" / "ci" / script).read_text(encoding="utf-8")
    assert not _evaluated_pep604_union(source)


# ----------------------------------------------------------------------- text


@pytest.mark.parametrize("text", [
    "fix(rag): the index forgets deleted files",
    "a plain hyphen - is fine, and so is an en dash –",
    "Co-authored-by: Ada Lovelace <ada@example.com>",
    "",
])
def test_ordinary_text_passes(text):
    assert pr_rules.text_findings("commit message", text) == []


@pytest.mark.parametrize("text, expected", [
    (f"one thing {EM_DASH} another", "em dash"),
    ("subject\n\nCo-Authored-By: Claude Example 1.0 <noreply@anthropic.com>", "Co-Authored-By"),
    ("subject\n\nco-authored-by: Copilot <copilot@example.com>", "Co-Authored-By"),
    ("body\n\nGenerated with [Claude Code](https://example.com)", "assistant footer"),
])
def test_rule_breaking_text_is_named_with_its_place(text, expected):
    found = pr_rules.text_findings("pull request body", text)
    assert any(expected in line and line.startswith("pull request body: ") for line in found), found


# ------------------------------------------------------------------- markdown


def test_markdown_findings_name_file_and_line_and_skip_other_files(repo):
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_bytes(f"# Guide\n\nfine\nbad {EM_DASH} line\n".encode())
    (repo / "code.py").write_bytes(f'PLACEHOLDER = "{EM_DASH}"\n'.encode())
    (repo / "untracked.md").write_bytes(f"{EM_DASH}\n".encode())
    git(repo, "add", "docs/guide.md", "code.py")
    found = pr_rules.markdown_findings(repo)
    assert len(found) == 1
    assert found[0].startswith("docs/guide.md:4: ")


# -------------------------------------------------------------------- commits


def test_commit_findings_cover_only_commits_after_the_base(repo):
    commit(repo, f"old {EM_DASH} before the base")
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, "clean")
    bad = commit(repo, "subject\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
    found = pr_rules.commit_findings(base, repo)
    assert found and all(line.startswith(f"commit {bad[:12]} message: ") for line in found)


# ------------------------------------------------------------------ changelog


def change(repo: Path, message: str, write: dict[str, str] | None = None, delete: tuple[str, ...] = ()) -> None:
    """Commit a change that writes and deletes the given files."""
    for name, text in (write or {}).items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(text.encode())
        git(repo, "add", name)
    for name in delete:
        git(repo, "rm", "-q", name)
    git(repo, "commit", "-q", "-m", message)


@pytest.fixture
def changelog_repo(repo):
    """A repository whose main holds a changelog and two fragments, with a branch checked out."""
    change(repo, "base", write={
        "CHANGELOG.md": "# Changelog\n\n## [Unreleased]\n\n### Added\n- **Old.** One.\n",
        "changelog.d/README.md": "# Changelog fragments\n",
        "changelog.d/added-one.md": "- **One.** Details.\n",
        "changelog.d/fixed-two.md": "- **Two.** Details.\n",
        "code.py": "VALUE = 1\n",
    })
    git(repo, "checkout", "-q", "-b", "work")
    return repo


def test_a_change_that_adds_a_fragment_and_leaves_the_changelog_alone_passes(changelog_repo):
    change(changelog_repo, "feat: three", write={"code.py": "VALUE = 3\n",
                                                 "changelog.d/added-three.md": "- **Three.** Details.\n"})
    assert pr_rules.changelog_findings("main", changelog_repo) == []


def test_a_change_without_a_changelog_entry_passes(changelog_repo):
    change(changelog_repo, "test: no entry needed", write={"code.py": "VALUE = 2\n"})
    assert pr_rules.changelog_findings("main", changelog_repo) == []


@pytest.mark.parametrize("also", [
    {},                                                         # the changelog alone
    {"code.py": "VALUE = 2\n"},                                 # beside code
    {"changelog.d/added-three.md": "- **Three.** Details.\n"},  # beside a new fragment
    {"changelog.d/added-one.md": "- **One.** Reworded.\n"},     # beside an edited fragment
])
def test_a_direct_changelog_edit_fails_and_names_the_fragment_directory(changelog_repo, also):
    edited = "# Changelog\n\n## [Unreleased]\n\n### Added\n- **New.** Two.\n- **Old.** One.\n"
    change(changelog_repo, "feat: edit the changelog", write={"CHANGELOG.md": edited, **also})
    found = pr_rules.changelog_findings("main", changelog_repo)
    assert len(found) == 1
    assert found[0].startswith("CHANGELOG.md: edited directly")
    assert "changelog.d/<category>-<slug>.md" in found[0] and "changelog.d/README.md" in found[0]


def test_the_assemble_change_may_edit_the_changelog(changelog_repo):
    assert pr_rules.changelog_fragments.assemble(changelog_repo) == 2
    git(changelog_repo, "add", "-A")
    git(changelog_repo, "commit", "-q", "-m", "docs: fold the changelog fragments")
    assert git(changelog_repo, "show", "--name-status", "--format=", "HEAD").split() == [
        "M", "CHANGELOG.md", "D", "changelog.d/added-one.md", "D", "changelog.d/fixed-two.md"]
    assert pr_rules.changelog_findings("main", changelog_repo) == []


def test_an_assemble_change_that_also_touches_another_file_fails(changelog_repo):
    pr_rules.changelog_fragments.assemble(changelog_repo)
    (changelog_repo / "code.py").write_bytes(b"VALUE = 2\n")
    git(changelog_repo, "add", "-A")
    git(changelog_repo, "commit", "-q", "-m", "docs: fold the fragments, and more")
    assert len(pr_rules.changelog_findings("main", changelog_repo)) == 1


def test_deleting_the_fragment_readme_beside_a_changelog_edit_is_not_the_assemble_change(changelog_repo):
    change(changelog_repo, "docs: edit", write={"CHANGELOG.md": "# Changelog\n"}, delete=("changelog.d/README.md",))
    assert len(pr_rules.changelog_findings("main", changelog_repo)) == 1


def test_changelog_edits_that_landed_on_the_base_after_the_branch_was_cut_are_not_this_changes(changelog_repo):
    # The workflow passes the base branch's tip, which may be ahead of where the branch started.
    change(changelog_repo, "feat: three", write={"changelog.d/added-three.md": "- **Three.** Details.\n"})
    git(changelog_repo, "checkout", "-q", "main")
    change(changelog_repo, "docs: main moves on", write={"CHANGELOG.md": "# Changelog\n\nmoved on\n"})
    git(changelog_repo, "checkout", "-q", "work")
    assert pr_rules.changelog_findings("main", changelog_repo) == []


def test_the_script_checks_fragments_and_the_changelog_of_the_repository_it_sits_in(changelog_repo):
    # The script as CI runs it: a copy inside the repository under test, started as a script.
    (changelog_repo / "scripts" / "ci").mkdir(parents=True)
    for name in ("pr_rules.py", "changelog_fragments.py"):
        shutil.copy(ROOT / "scripts" / "ci" / name, changelog_repo / "scripts" / "ci" / name)
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PR_RULES_")}

    def run() -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(changelog_repo / "scripts" / "ci" / "pr_rules.py"),
                               "--base", "main"], capture_output=True, text=True, env=environment)

    assert run().returncode == 0

    change(changelog_repo, "feat: a direct edit and a bad fragment", write={
        "CHANGELOG.md": "# Changelog\n\nedited\n",
        "changelog.d/feature-bad.md": "- **Bad.** Details.\n",
    })
    result = run()
    assert result.returncode == 1
    assert "changelog.d/feature-bad.md: " in result.stdout
    assert "CHANGELOG.md: edited directly" in result.stdout


# --------------------------------------------------------------- pull request


def test_a_pull_request_must_target_the_default_branch():
    stacked = {"PR_RULES_BASE_REF": "feature/part-1", "PR_RULES_DEFAULT_BRANCH": "main"}
    found = pr_rules.pull_request_findings(stacked)
    assert len(found) == 1 and "targets 'feature/part-1', not 'main'" in found[0]
    assert pr_rules.pull_request_findings({"PR_RULES_BASE_REF": "main", "PR_RULES_DEFAULT_BRANCH": "main"}) == []
    assert pr_rules.pull_request_findings({}) == []


def test_a_pull_request_title_and_body_are_checked():
    found = pr_rules.pull_request_findings({"PR_RULES_TITLE": f"a {EM_DASH} b", "PR_RULES_BODY": "clean"})
    assert found == [f"pull request title: {pr_rules.EM_DASH_RULE}"]


# ----------------------------------------------------------------------- main


def test_message_file_mode_ignores_git_comment_lines(tmp_path, capsys):
    message = tmp_path / "COMMIT_EDITMSG"
    message.write_bytes(f"clean subject\n# a comment with an em dash {EM_DASH}\n".encode())
    assert pr_rules.main(["--message-file", str(message)]) == 0

    message.write_bytes(f"bad {EM_DASH} subject\n".encode())
    assert pr_rules.main(["--message-file", str(message)]) == 1
    assert "commit message: " in capsys.readouterr().out

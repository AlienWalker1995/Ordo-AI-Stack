"""The changelog fragment tool (scripts/ci/changelog_fragments.py). Real files, no mocks."""
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "changelog_fragments_under_test", ROOT / "scripts" / "ci" / "changelog_fragments.py")
fragments = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fragments)

CHANGELOG = """# Changelog

Notable changes.

## [Unreleased]

### Added
- **An older addition.** Details.

### Fixed
- **An older fix.** Details
  on a second line.

### Added
- **An addition from an older block.** Details.
"""


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "changelog.d").mkdir()
    (tmp_path / "changelog.d" / "README.md").write_bytes(b"# Changelog fragments\n\nNot a fragment.\n")
    (tmp_path / "CHANGELOG.md").write_bytes(CHANGELOG.encode())
    return tmp_path


def write_fragment(repo: Path, name: str, text: str) -> Path:
    path = repo / "changelog.d" / name
    path.write_bytes(text.encode())
    return path


def changelog_bytes(repo: Path) -> bytes:
    return (repo / "CHANGELOG.md").read_bytes()


# ------------------------------------------------------------------ this repo


def test_this_repository_has_only_valid_fragments():
    assert fragments.fragment_findings() == []


def test_the_categories_are_headings_this_changelog_uses_or_keep_a_changelog_names():
    used = {line[4:].strip().lower() for line in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").splitlines()
            if line.startswith("### ")}
    assert {"added", "changed", "removed", "fixed", "security"} <= used
    assert set(fragments.CATEGORIES) == {"added", "changed", "deprecated", "removed", "fixed", "security"}


def test_assemble_finds_the_unreleased_section_of_this_repository():
    lines = fragments.read_lines(ROOT / "CHANGELOG.md")
    headings, _ = fragments._current_block(lines)
    assert headings and set(headings) <= set(fragments.CATEGORIES)
    assert all(lines[index].startswith("### ") for index in headings.values())


# ---------------------------------------------------------------------- check


def test_valid_fragments_pass_and_the_readme_is_not_a_fragment(repo):
    write_fragment(repo, "added-ordo-down.md", "- **`ordo down` stops the stack.** It keeps every volume.\n")
    write_fragment(repo, "fixed-backup-disk-2.md", "- **Backups no longer fill the disk.** The helper\n"
                                                    "  runs without a log driver.\n  - a nested point\n")
    assert fragments.fragment_findings(repo) == []


def test_a_missing_fragment_directory_is_clean(tmp_path):
    assert fragments.fragment_findings(tmp_path) == []


@pytest.mark.parametrize("name", [
    "feature-new-thing.md",     # unknown category
    "added.md",                 # no slug
    "added-New-Thing.md",       # uppercase
    "added-new_thing.md",       # underscore
    "added-new--thing.md",      # double hyphen
    "added-new-thing.txt",      # not Markdown
])
def test_a_badly_named_fragment_is_a_finding_that_states_the_naming_rule(repo, name):
    write_fragment(repo, name, "- **A change.** Details.\n")
    found = fragments.fragment_findings(repo)
    assert len(found) == 1
    assert found[0].startswith(f"changelog.d/{name}: ") and "<category>-<slug>.md" in found[0]
    assert "added, changed, deprecated, removed, fixed, security" in found[0]


def test_a_directory_among_the_fragments_is_a_finding(repo):
    (repo / "changelog.d" / "added-a-directory.md").mkdir()
    assert len(fragments.fragment_findings(repo)) == 1


@pytest.mark.parametrize("text", ["", "\n", "  \n\r\n"])
def test_an_empty_fragment_is_a_finding(repo, text):
    write_fragment(repo, "added-nothing.md", text)
    assert fragments.fragment_findings(repo) == ["changelog.d/added-nothing.md: is empty"]


@pytest.mark.parametrize("text, expected", [
    ("- **First.** One.\n- **Second.** Two.\n", "line 2: not indented"),          # two entries
    ("- **First.** One.\n\n  more\n", "line 2: a blank line"),
    ("### Added\n- **First.** One.\n", "line 1: an entry starts with '- **'"),      # a heading
    ("- no bold lead sentence\n", "line 1: an entry starts with '- **'"),
    ("A paragraph, not a list item.\n", "line 1: an entry starts with '- **'"),
    ("- **First.** One.\nflush-left continuation\n", "line 2: not indented"),
])
def test_a_fragment_that_is_not_exactly_one_entry_is_a_finding(repo, text, expected):
    write_fragment(repo, "added-thing.md", text)
    found = fragments.fragment_findings(repo)
    assert any(line.startswith(f"changelog.d/added-thing.md: {expected}") for line in found), found


def test_crlf_and_lf_fragments_are_judged_alike(repo):
    write_fragment(repo, "added-crlf.md", "- **A change.** Details\r\n  on a second line.\r\n")
    write_fragment(repo, "added-no-final-newline.md", "- **Another change.** Details.")
    assert fragments.fragment_findings(repo) == []


def test_is_fragment_path():
    assert fragments.is_fragment_path("changelog.d/added-thing.md")
    assert not fragments.is_fragment_path("changelog.d/README.md")
    assert not fragments.is_fragment_path("CHANGELOG.md")
    assert not fragments.is_fragment_path("docs/changelog.d/added-thing.md")


# ------------------------------------------------------------------- assemble


def test_assemble_puts_entries_on_top_of_their_heading_in_a_stable_order_and_deletes_them(repo):
    # Written in an order that is neither the category order nor the name order.
    write_fragment(repo, "fixed-zebra.md", "- **Fix Z.** Details.\n")
    write_fragment(repo, "security-token.md", "- **Security S.** Details.\n")
    write_fragment(repo, "added-beta.md", "- **Add B.** Details\n  on a second line.\n")
    write_fragment(repo, "changed-pin.md", "- **Change C.** Details.\n")
    write_fragment(repo, "added-alpha.md", "- **Add A.** Details.\n")

    assert fragments.assemble(repo) == 5

    assert changelog_bytes(repo).decode() == """# Changelog

Notable changes.

## [Unreleased]

### Added
- **Add A.** Details.
- **Add B.** Details
  on a second line.
- **An older addition.** Details.

### Changed
- **Change C.** Details.

### Fixed
- **Fix Z.** Details.
- **An older fix.** Details
  on a second line.

### Security
- **Security S.** Details.

### Added
- **An addition from an older block.** Details.
"""
    assert sorted(path.name for path in (repo / "changelog.d").iterdir()) == ["README.md"]


def test_assemble_is_idempotent(repo):
    write_fragment(repo, "added-alpha.md", "- **Add A.** Details.\n")
    assert fragments.assemble(repo) == 1
    once = changelog_bytes(repo)

    assert fragments.assemble(repo) == 0        # nothing left to fold
    assert changelog_bytes(repo) == once

    # An assemble interrupted after writing CHANGELOG.md leaves the fragment behind: the next run
    # deletes it without adding the entry a second time.
    write_fragment(repo, "added-alpha.md", "- **Add A.** Details.\n")
    assert fragments.assemble(repo) == 1
    assert changelog_bytes(repo) == once
    assert not (repo / "changelog.d" / "added-alpha.md").exists()


def test_assemble_without_fragments_leaves_the_changelog_byte_identical(repo):
    (repo / "CHANGELOG.md").write_bytes(CHANGELOG.replace("\n", "\r\n").encode())
    before = changelog_bytes(repo)
    assert fragments.assemble(repo) == 0
    assert changelog_bytes(repo) == before


def test_assemble_writes_lf_whatever_the_line_endings_it_reads(repo):
    (repo / "CHANGELOG.md").write_bytes(CHANGELOG.replace("\n", "\r\n").encode())
    write_fragment(repo, "added-crlf.md", "- **Add CRLF.** Details\r\n  on a second line.\r\n")
    write_fragment(repo, "added-lf.md", "- **Add LF.** Details.\n")
    assert fragments.assemble(repo) == 2
    result = changelog_bytes(repo)
    assert b"\r" not in result
    assert b"### Added\n- **Add CRLF.** Details\n  on a second line.\n- **Add LF.** Details.\n- **An older" in result
    assert result.endswith(b"older block.** Details.\n")


def test_assemble_fills_an_empty_unreleased_section_and_stays_above_the_next_release(repo):
    (repo / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [Unreleased]\n\n## [1.0.0]\n\n### Added\n- **Old.** One.\n")
    write_fragment(repo, "fixed-thing.md", "- **Fix.** Details.\n")
    write_fragment(repo, "added-thing.md", "- **Add.** Details.\n")
    fragments.assemble(repo)
    assert changelog_bytes(repo) == (b"# Changelog\n\n## [Unreleased]\n\n### Added\n- **Add.** Details.\n\n"
                                     b"### Fixed\n- **Fix.** Details.\n\n## [1.0.0]\n\n### Added\n- **Old.** One.\n")


def test_assemble_keeps_the_blank_line_under_a_heading_that_has_one(repo):
    (repo / "CHANGELOG.md").write_bytes(b"## [Unreleased]\n\n### Security\n\n- **Old.** One.\n")
    write_fragment(repo, "security-thing.md", "- **New.** Details.\n")
    fragments.assemble(repo)
    assert changelog_bytes(repo) == b"## [Unreleased]\n\n### Security\n\n- **New.** Details.\n- **Old.** One.\n"


def test_assemble_refuses_an_invalid_fragment_and_changes_nothing(repo):
    write_fragment(repo, "added-good.md", "- **Add.** Details.\n")
    write_fragment(repo, "feature-bad.md", "- **Bad.** Details.\n")
    before = changelog_bytes(repo)
    with pytest.raises(ValueError, match="feature-bad.md"):
        fragments.assemble(repo)
    assert changelog_bytes(repo) == before
    assert (repo / "changelog.d" / "added-good.md").exists()


def test_assemble_refuses_a_changelog_without_an_unreleased_section(repo):
    (repo / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.0.0]\n")
    write_fragment(repo, "added-thing.md", "- **Add.** Details.\n")
    with pytest.raises(ValueError, match="Unreleased"):
        fragments.assemble(repo)
    assert (repo / "changelog.d" / "added-thing.md").exists()


# ----------------------------------------------------------------------- main


def run_script(repo: Path, command: str) -> subprocess.CompletedProcess:
    """Run a copy of the script that sits inside `repo`, so `repo` is the repository it works on."""
    script = repo / "scripts" / "ci" / "changelog_fragments.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / "scripts" / "ci" / "changelog_fragments.py", script)
    return subprocess.run([sys.executable, str(script), command], capture_output=True, text=True)


def test_the_check_command_exits_1_and_names_each_finding(repo):
    write_fragment(repo, "added-good.md", "- **Add.** Details.\n")
    result = run_script(repo, "check")
    assert (result.returncode, result.stdout.strip()) == (0, "changelog fragments: clean")

    write_fragment(repo, "added-nothing.md", "")
    result = run_script(repo, "check")
    assert result.returncode == 1
    assert result.stdout.strip() == "changelog.d/added-nothing.md: is empty"


def test_the_assemble_command_folds_the_fragments_and_refuses_invalid_ones(repo):
    write_fragment(repo, "feature-bad.md", "- **Bad.** Details.\n")
    result = run_script(repo, "assemble")
    assert result.returncode == 1 and "feature-bad.md" in result.stderr

    (repo / "changelog.d" / "feature-bad.md").rename(repo / "changelog.d" / "added-good.md")
    result = run_script(repo, "assemble")
    assert (result.returncode, result.stdout.strip()) == (0, "changelog fragments: folded 1 fragment(s) into CHANGELOG.md")
    assert b"### Added\n- **Bad.** Details.\n- **An older addition.**" in changelog_bytes(repo)

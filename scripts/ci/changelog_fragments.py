#!/usr/bin/env python3
"""Changelog fragments: one small Markdown file per change, folded into CHANGELOG.md later.

Every pull request used to add its entry at the top of CHANGELOG.md, so any two open pull
requests conflicted there. A change now adds its own file, changelog.d/<category>-<slug>.md,
holding one changelog entry. Two pull requests touch different paths, so they cannot conflict.
The rule and an example are in changelog.d/README.md. Standard library only.

  check     Validate every fragment: its name, its category, and that it holds exactly one entry.
            Exit code 1 and one line per finding.
  assemble  Fold every fragment into the Unreleased section of CHANGELOG.md, under the heading of
            its category, then delete the fragments. Run by the owner, at release time or whenever
            the directory has grown. With no fragments it changes nothing.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHANGELOG = "CHANGELOG.md"
FRAGMENT_DIR = "changelog.d"
README = "README.md"
# The headings of CHANGELOG.md, in the order a new heading is placed (Keep a Changelog's order).
CATEGORIES = ("added", "changed", "deprecated", "removed", "fixed", "security")
FRAGMENT_NAME = re.compile(r"^(?P<category>[a-z]+)-(?P<slug>[a-z0-9]+(?:-[a-z0-9]+)*)\.md$")
NAME_RULE = (f"is not named <category>-<slug>.md (category: {', '.join(CATEGORIES)}; "
             "slug: lowercase letters, digits and single hyphens)")
UNRELEASED_HEADING = "## [Unreleased]"
ENTRY_START = "- **"
CONTINUATION_INDENT = "  "


def read_lines(path: Path) -> list[str]:
    """The file's lines without line endings, CRLF and LF alike, and without trailing blank lines."""
    text = path.read_bytes().decode("utf-8", errors="replace").replace("\r\n", "\n")
    lines = text.split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def is_fragment_path(path: str) -> bool:
    """Whether a repository path (forward slashes) is a file of the fragment directory, README aside."""
    directory, _, name = path.rpartition("/")
    return directory == FRAGMENT_DIR and name != README


def entry_findings(lines: list[str]) -> list[str]:
    """What stops these lines from being one changelog entry, in the style CHANGELOG.md uses."""
    if not lines:
        return ["is empty"]
    found = []
    if not lines[0].startswith(ENTRY_START):
        found.append(f"line 1: an entry starts with '{ENTRY_START}' and a bold lead sentence")
    for number, line in enumerate(lines[1:], start=2):
        if not line.strip():
            found.append(f"line {number}: a blank line (a fragment is one entry with no blank lines)")
        elif not line.startswith(CONTINUATION_INDENT):
            found.append(f"line {number}: not indented by two spaces (a fragment is one entry; "
                         "a second change gets its own file)")
    return found


def fragment_paths(root: Path = ROOT) -> list[Path]:
    """Every file of the fragment directory except its README, sorted by name."""
    directory = root / FRAGMENT_DIR
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.iterdir() if path.name != README)


def fragment_findings(root: Path = ROOT) -> list[str]:
    found = []
    for path in fragment_paths(root):
        label = f"{FRAGMENT_DIR}/{path.name}"
        match = FRAGMENT_NAME.match(path.name)
        if not path.is_file() or match is None or match.group("category") not in CATEGORIES:
            found.append(f"{label}: {NAME_RULE}")
            continue
        found.extend(f"{label}: {finding}" for finding in entry_findings(read_lines(path)))
    return found


def _heading_category(line: str) -> str | None:
    """'added' for the line '### Added'; None for any other line."""
    if not line.startswith("### "):
        return None
    return line[len("### "):].strip().lower()


def _current_block(lines: list[str]) -> tuple[dict[str, int], int]:
    """The headings new entries go under: {category: line index}, and the index where they end.

    The Unreleased section holds older blocks below the current one, each starting its headings
    over. The current block runs from the Unreleased heading to the first heading that repeats
    (or to the next '## ' section, or to the end of the file).
    """
    if UNRELEASED_HEADING not in lines:
        raise ValueError(f"{CHANGELOG} has no '{UNRELEASED_HEADING}' section")
    headings: dict[str, int] = {}
    index = lines.index(UNRELEASED_HEADING) + 1
    while index < len(lines) and not lines[index].startswith("## "):
        category = _heading_category(lines[index])
        if category is not None:
            if category in headings:
                break
            headings[category] = index
        index += 1
    return headings, index


def _contains(lines: list[str], entry: list[str]) -> bool:
    return any(lines[start:start + len(entry)] == entry for start in range(len(lines) - len(entry) + 1))


def insert_entries(lines: list[str], category: str, entries: list[list[str]]) -> list[str]:
    """`lines` with the entries added at the top of the category's heading in the current block.

    An entry the changelog already holds is left out, so an assemble that was interrupted after
    writing CHANGELOG.md can simply be run again.
    """
    new_lines = [line for entry in entries if not _contains(lines, entry) for line in entry]
    if not new_lines:
        return lines
    headings, block_end = _current_block(lines)

    if category in headings:
        position = headings[category] + 1
        # '### Security' followed by a blank line and then its entries: keep the blank line on top.
        after_blanks = position
        while after_blanks < block_end and not lines[after_blanks].strip():
            after_blanks += 1
        if after_blanks < block_end and lines[after_blanks].startswith("- "):
            position = after_blanks
        return lines[:position] + new_lines + lines[position:]

    heading = f"### {category.capitalize()}"
    later = [index for name, index in headings.items()
             if name in CATEGORIES and CATEGORIES.index(name) > CATEGORIES.index(category)]
    if later:
        position = min(later)
        return lines[:position] + [heading, *new_lines, ""] + lines[position:]
    position = block_end
    while not lines[position - 1].strip():
        position -= 1
    return lines[:position] + ["", heading, *new_lines] + lines[position:]


def assemble(root: Path = ROOT) -> int:
    """Fold every fragment into CHANGELOG.md and delete it. Returns how many fragments were folded."""
    found = fragment_findings(root)
    if found:
        raise ValueError("fix the fragments first:\n" + "\n".join(found))
    paths = fragment_paths(root)
    if not paths:
        return 0
    lines = read_lines(root / CHANGELOG)
    for category in CATEGORIES:
        entries = [read_lines(path) for path in paths if path.name.startswith(f"{category}-")]
        lines = insert_entries(lines, category, entries)
    # Bytes, so the file is LF on every platform (.gitattributes: *.md text eol=lf).
    (root / CHANGELOG).write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    for path in paths:
        path.unlink()
    return len(paths)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check changelog fragments, or fold them into CHANGELOG.md.")
    parser.add_argument("command", choices=("check", "assemble"))
    args = parser.parse_args(argv)

    if args.command == "check":
        found = fragment_findings()
        for line in found:
            print(line)
        if found:
            print(f"changelog fragments: {len(found)} finding(s); the rule is in {FRAGMENT_DIR}/{README}",
                  file=sys.stderr)
            return 1
        print("changelog fragments: clean")
        return 0

    try:
        count = assemble()
    except ValueError as error:
        print(f"changelog fragments: {error}", file=sys.stderr)
        return 1
    print(f"changelog fragments: folded {count} fragment(s) into {CHANGELOG}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

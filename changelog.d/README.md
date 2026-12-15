# Changelog fragments

A change worth a changelog entry adds one new file here. It does not edit `CHANGELOG.md`: every pull request used to add its entry at the top of that file, so open pull requests conflicted with each other. A file per change cannot conflict.

## The rule

- **Name:** `<category>-<slug>.md`. The category is one of `added`, `changed`, `deprecated`, `removed`, `fixed`, `security` (the headings of `CHANGELOG.md`). The slug is yours to choose: lowercase letters, digits and single hyphens, saying what the change is (`fixed-backup-fills-docker-disk.md`). No number is needed, and a name already taken on `main` shows up as an existing file.
- **Content:** exactly one entry, written as it will read in `CHANGELOG.md`: it starts with `- **` and a bold lead sentence that states the change, then says what the reader will notice. Further lines of the same entry are indented by two spaces. No heading, no blank line, no second entry (a second change gets its own file).
- **`CHANGELOG.md` stays untouched.** A pull request that edits it fails the `PR rules` check.

Check the fragments with `python scripts/ci/changelog_fragments.py check` (the `PR rules` check and the test suite run the same check).

## Example

`changelog.d/fixed-backup-fills-docker-disk.md`:

```markdown
- **`ordo backup` no longer fills the Docker data disk.** The helper container's output was also written to its log, at about four times the size of the volume. The helper now runs with `--log-driver none`.
```

## Folding the fragments into the changelog

The owner runs `python scripts/ci/changelog_fragments.py assemble`, at release time or whenever this directory has grown. It puts every entry at the top of its category's heading in the `Unreleased` section of `CHANGELOG.md` (categories in the order above, files by name within a category), creates a heading that is missing, and deletes the fragments. With no fragments it changes nothing. The result goes in a pull request of its own: one that changes `CHANGELOG.md`, deletes fragments and does nothing else is the only kind allowed to edit `CHANGELOG.md`.

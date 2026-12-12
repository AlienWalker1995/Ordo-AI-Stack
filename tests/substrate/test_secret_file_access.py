"""Secret files on the host are reachable by their owner only, on POSIX and on Windows.

On POSIX the mode decides. On Windows `chmod` changes nothing but the read-only flag and a new file
inherits its folder's access control list, so every writer replaces that list with one naming the
current user alone (ordo/host/owner_only.py), and `ordo doctor` reports a secret file others can
reach. The Windows tests set and read real NTFS access control lists under pytest's temp directory.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from ordo.host import doctor, owner_only, secret_store, wizard

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
windows_only = pytest.mark.skipif(os.name != "nt", reason="NTFS access control lists")

# BUILTIN\Users by its well-known SID: the same on every Windows language.
USERS_SID = "*S-1-5-32-545"

NEEDS = secret_store.SecretNeeds(
    required=("OPS_CONTROLLER_TOKEN",),
    files=(secret_store.SecretFile(key="OPS_CONTROLLER_TOKEN", file="ops_controller_token", service="dashboard"),),
)


class MaterializingStore:
    """A store that is not out/secrets.env, so materialize writes that file (as the SOPS store does)."""

    materializes = True
    description = label = "a test store"
    live_only_fix = ""

    def read_text(self) -> str:
        return "OPS_CONTROLLER_TOKEN=tok\n"


def _plain_store(out: Path) -> secret_store.PlainStore:
    out.mkdir(parents=True, exist_ok=True)
    (out / "secrets.env").write_text("OPS_CONTROLLER_TOKEN=tok\n", encoding="utf-8")
    return secret_store.PlainStore(out / "secrets.env")


def _grant_users_read(path: Path) -> None:
    subprocess.run(["icacls", str(path), "/grant", f"{USERS_SID}:R"], check=True, capture_output=True)


# --------------------------------------------------------------------------- #
# reading an access control list (pure, so every platform's CI runs it)
# --------------------------------------------------------------------------- #


OPERATOR_SID = "S-1-5-21-1111111111-2222222222-3333333333-1001"


def test_acl_trustees_reads_every_entry_that_grants_access():
    saved = ("secrets.env\r\n"
             f"D:AI(A;ID;0x1301bf;;;AU)(A;ID;FA;;;SY)(A;ID;FA;;;BA)(A;ID;0x1200a9;;;BU)(A;ID;FA;;;{OPERATOR_SID})\r\n")
    assert owner_only.acl_trustees(saved) == ["AU", "SY", "BA", "BU", OPERATOR_SID]


def test_acl_trustees_reads_a_directory_entry_with_inheritance_flags():
    assert owner_only.acl_trustees(f"secrets\r\nD:PAI(A;OICI;FA;;;{OPERATOR_SID})\r\n") == [OPERATOR_SID]


def test_acl_trustees_does_not_depend_on_the_name_of_the_path():
    """The first saved line is the path's name, in whatever script the operator uses. It is never
    parsed, so a name the console's code page cannot show changes nothing, and neither does a name
    that looks like an entry."""
    sddl = f"D:PAI(A;;FA;;;{OPERATOR_SID})"
    for name in ("\u0441\u0435\u043a\u0440\u0435\u0442 \u6570\u636e.env", "(A;;FA;;;WD).env", "secrets.env"):
        assert owner_only.acl_trustees(f"{name}\r\n{sddl}\r\n") == [OPERATOR_SID]


def test_acl_trustees_leaves_out_an_entry_that_denies():
    assert owner_only.acl_trustees(f"f\r\nD:PAI(D;;FA;;;BU)(A;;FA;;;{OPERATOR_SID})\r\n") == [OPERATOR_SID]


def test_acl_trustees_of_an_empty_list_is_empty():
    assert owner_only.acl_trustees("f\r\nD:PAI\r\n") == []
    assert owner_only.acl_trustees("") == []


# --------------------------------------------------------------------------- #
# Windows: the writers leave an access control list naming the owner alone
# --------------------------------------------------------------------------- #


@windows_only
def test_a_new_file_in_a_temp_directory_is_reachable_by_others(tmp_path):
    """The premise of the Windows tests: without a restriction a new file inherits entries for other
    accounts (SYSTEM and Administrators at the least)."""
    plain = tmp_path / "plain.txt"
    plain.write_text("not a secret", encoding="utf-8")
    assert owner_only.others_with_access(plain)


@windows_only
def test_restrict_to_owner_leaves_the_current_user_alone_on_a_file_and_a_directory(tmp_path):
    file = tmp_path / "file.txt"
    file.write_text("not a secret", encoding="utf-8")
    directory = tmp_path / "dir"
    directory.mkdir()
    # An entry set on the path itself, which dropping the inherited entries would leave behind.
    _grant_users_read(file)
    _grant_users_read(directory)
    assert "WARNING" not in owner_only.restrict_to_owner(file)
    assert "WARNING" not in owner_only.restrict_to_owner(directory)
    assert owner_only.others_with_access(file) == []
    assert owner_only.others_with_access(directory) == []
    child = directory / "created-later.txt"
    child.write_text("not a secret", encoding="utf-8")
    assert owner_only.others_with_access(child) == [], "a file created in the directory inherits its restriction"
    assert child.read_text(encoding="utf-8") == "not a secret", "the owner still reads it"


@windows_only
def test_materialize_restricts_every_secret_file_on_windows(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    secret_store.materialize(MaterializingStore(), NEEDS, out)
    for path in (out / "secrets.env", out / "secret-files.env", out / "secrets",
                 out / "secrets" / "ops_controller_token"):
        assert owner_only.others_with_access(path) == [], f"{path.name} is reachable by other accounts"
    assert (out / "secrets" / "ops_controller_token").read_text(encoding="utf-8") == "tok"


@windows_only
def test_materialize_restricts_a_plain_store_it_does_not_rewrite_on_windows(tmp_path):
    """A plain store IS out/secrets.env, so materialize never writes it; a file an older version
    wrote must still end up restricted."""
    out = tmp_path / "out"
    store = _plain_store(out)
    assert owner_only.others_with_access(out / "secrets.env")
    secret_store.materialize(store, NEEDS, out)
    assert owner_only.others_with_access(out / "secrets.env") == []


@windows_only
def test_materialize_restricts_file_secrets_an_older_version_wrote_on_windows(tmp_path):
    out = tmp_path / "out"
    (out / "secrets").mkdir(parents=True)
    stale = out / "secrets" / "no_longer_declared"
    stale.write_text("old", encoding="utf-8")
    assert owner_only.others_with_access(stale)
    secret_store.materialize(_plain_store(out), NEEDS, out)
    assert owner_only.others_with_access(stale) == [], "a kept stale file is restricted with its directory"


@windows_only
def test_materialize_restricts_a_stale_file_secret_with_entries_of_its_own_on_windows(tmp_path):
    """`ordo doctor` reports such a file and names materialize as the fix, so materialize must fix it:
    the directory's restriction does not reach a file that carries its own entries."""
    out = tmp_path / "out"
    secret_store.materialize(_plain_store(out), NEEDS, out)
    stale = out / "secrets" / "no_longer_declared"
    stale.write_text("old", encoding="utf-8")
    _grant_users_read(stale)
    assert owner_only.others_with_access(stale) == ["Users"]
    assert not doctor.secret_access_check(out)[0]
    result = secret_store.materialize(_plain_store(out), NEEDS, out)
    assert [p.name for p in result.stale_files] == ["no_longer_declared"] and stale.exists()
    assert owner_only.others_with_access(stale) == []
    assert doctor.secret_access_check(out)[0]


@windows_only
def test_a_path_with_names_outside_the_console_code_page_is_judged_correctly_on_windows(tmp_path):
    directory = tmp_path / "\u0434\u0430\u043d\u043d\u044b\u0435 \u6570\u636e"
    directory.mkdir()
    path = directory / "\u0441\u0435\u043a\u0440\u0435\u0442.env"
    owner_only.write_owner_only(path, "not a secret")
    assert owner_only.others_with_access(path) == []
    _grant_users_read(path)
    assert owner_only.others_with_access(path) == ["Users"]


@windows_only
def test_a_restriction_icacls_refuses_is_a_warning_and_the_write_goes_on_on_windows(tmp_path, monkeypatch, capsys):
    def refused(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 5, stdout="", stderr="Access is denied.")

    monkeypatch.setattr(owner_only.subprocess, "run", refused)
    path = tmp_path / "secrets.env"
    owner_only.write_owner_only(path, "KEY=value\n")
    assert path.read_text(encoding="utf-8") == "KEY=value\n"
    warning = capsys.readouterr().err
    assert "WARNING: could not restrict" in warning and "Access is denied." in warning
    assert "value" not in warning
    assert owner_only.restrict_to_owner(path).startswith("WARNING: could not restrict")


@windows_only
def test_doctor_fails_when_an_access_control_list_cannot_be_read_on_windows(tmp_path, monkeypatch):
    out = tmp_path / "out"
    secret_store.materialize(MaterializingStore(), NEEDS, out)

    def refused(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 5, stdout="", stderr="Access is denied.")

    monkeypatch.setattr(owner_only.subprocess, "run", refused)
    owner_only._current_user_sid.cache_clear()
    ok, line = doctor.secret_access_check(out)
    owner_only._current_user_sid.cache_clear()
    assert not ok and line.startswith("! secrets: cannot read who may reach ")


@windows_only
def test_the_wizard_restricts_the_secrets_file_on_windows(tmp_path):
    path = wizard.write_secrets({"OPS_CONTROLLER_TOKEN": "tok"}, tmp_path / "out" / "secrets.env")
    assert owner_only.others_with_access(path) == []
    assert "OPS_CONTROLLER_TOKEN=tok" in path.read_text(encoding="utf-8")


@windows_only
def test_doctor_reports_a_secret_file_other_accounts_can_read_on_windows(tmp_path):
    out = tmp_path / "out"
    secret_store.materialize(MaterializingStore(), NEEDS, out)
    assert doctor.secret_access_check(out) == (True, "secrets : 4 secret path(s) reachable by their owner only")
    _grant_users_read(out / "secrets" / "ops_controller_token")
    _grant_users_read(out / "secrets.env")
    ok, line = doctor.secret_access_check(out)
    assert not ok
    assert line.startswith("! secrets: reachable by others: ")
    assert str(out / "secrets.env") in line and str(out / "secrets" / "ops_controller_token") in line
    assert "ordo secrets materialize" in line
    assert "tok" not in line.replace("ops_controller_token", "")
    secret_store.materialize(MaterializingStore(), NEEDS, out)
    assert doctor.secret_access_check(out)[0], "a materialize repairs what the check reported"


# --------------------------------------------------------------------------- #
# POSIX: the mode
# --------------------------------------------------------------------------- #


@posix_only
def test_the_wizard_writes_an_owner_only_secrets_file(tmp_path):
    path = wizard.write_secrets({"OPS_CONTROLLER_TOKEN": "tok"}, tmp_path / "out" / "secrets.env")
    assert path.stat().st_mode & 0o777 == 0o600


@posix_only
def test_materialize_restricts_a_plain_store_it_does_not_rewrite(tmp_path):
    out = tmp_path / "out"
    store = _plain_store(out)
    os.chmod(out / "secrets.env", 0o644)
    secret_store.materialize(store, NEEDS, out)
    assert (out / "secrets.env").stat().st_mode & 0o777 == 0o600


@posix_only
def test_a_mode_that_cannot_be_set_is_a_warning_and_materialize_goes_on(tmp_path, monkeypatch, capsys):
    """A secrets.env or secrets directory another account owns cannot be chmod-ed. Materialize read
    it and never used to touch its mode, so it must not start failing on it now."""
    out = tmp_path / "out"
    store = _plain_store(out)

    def not_permitted(self, mode, **kwargs):
        raise PermissionError(1, "Operation not permitted", str(self))

    monkeypatch.setattr(Path, "chmod", not_permitted)
    result = secret_store.materialize(store, NEEDS, out)
    assert (out / "secrets" / "ops_controller_token").read_text(encoding="utf-8") == "tok"
    assert result.secrets_env == out / "secrets.env"
    warning = capsys.readouterr().err
    assert f"WARNING: could not restrict {out / 'secrets.env'} to its owner" in warning
    assert f"WARNING: could not restrict {out / 'secrets'} to its owner" in warning
    assert "Operation not permitted" in warning and "tok" not in warning.replace("ops_controller_token", "")
    assert owner_only.restrict_to_owner(out / "secrets.env").startswith("WARNING: could not restrict")


@posix_only
def test_materialize_leaves_the_mode_of_a_stale_file_secret(tmp_path):
    """A running container may still mount it and reads it as its own uid; the owner-only directory
    is what keeps other host users out."""
    out = tmp_path / "out"
    secret_store.materialize(_plain_store(out), NEEDS, out)
    stale = out / "secrets" / "no_longer_declared"
    stale.write_text("old", encoding="utf-8")
    os.chmod(stale, 0o644)
    secret_store.materialize(_plain_store(out), NEEDS, out)
    assert stale.stat().st_mode & 0o777 == 0o644
    assert doctor.secret_access_check(out)[0]


@posix_only
def test_others_with_access_names_group_and_others_from_the_mode(tmp_path):
    path = tmp_path / "file"
    path.write_text("not a secret", encoding="utf-8")
    os.chmod(path, 0o600)
    assert owner_only.others_with_access(path) == []
    os.chmod(path, 0o640)
    assert owner_only.others_with_access(path) == ["group"]
    os.chmod(path, 0o644)
    assert owner_only.others_with_access(path) == ["group", "others"]


@posix_only
def test_doctor_reports_a_secret_file_others_can_read(tmp_path):
    """A file secret is 0644 by design (its container reads it as its own uid), so the directory is
    what doctor judges there; secrets.env and the directory itself must be owner-only."""
    out = tmp_path / "out"
    secret_store.materialize(MaterializingStore(), NEEDS, out)
    assert (out / "secrets" / "ops_controller_token").stat().st_mode & 0o777 == 0o644
    assert doctor.secret_access_check(out) == (True, "secrets : 3 secret path(s) reachable by their owner only")
    os.chmod(out / "secrets.env", 0o644)
    os.chmod(out / "secrets", 0o755)
    ok, line = doctor.secret_access_check(out)
    assert not ok
    assert line.startswith("! secrets: reachable by others: ")
    assert f"{out / 'secrets.env'} (group, others)" in line and f"{out / 'secrets'} (group, others)" in line
    assert "ordo secrets materialize" in line
    secret_store.materialize(MaterializingStore(), NEEDS, out)
    assert doctor.secret_access_check(out)[0], "a materialize repairs what the check reported"


# --------------------------------------------------------------------------- #
# both
# --------------------------------------------------------------------------- #


def _others_may_read(path: Path) -> None:
    """Give accounts other than the owner read access, as each platform expresses it."""
    if os.name == "nt":
        _grant_users_read(path)
    else:
        os.chmod(path, 0o644)


def test_doctor_reports_the_notes_sync_settings_file_others_can_read(tmp_path):
    """out/notes-sync/settings.json is a second clear-text copy of two secrets (the LiveSync CLI reads
    them from it), so it is held to the same rule as out/secrets.env."""
    out = tmp_path / "out"
    settings = out / "notes-sync" / "settings.json"
    owner_only.write_owner_only(settings, "{}")
    assert doctor.secret_access_check(out) == (True, "secrets : 1 secret path(s) reachable by their owner only")
    _others_may_read(settings)
    ok, line = doctor.secret_access_check(out)
    assert not ok and str(settings) in line
    assert "`ordo notes-sync`" in line, "the command that rewrites that file is named"


def _fake_windows_tools(monkeypatch, *, icacls_exit=0, missing=()):
    """Stand in for `whoami` and `icacls`, so the Windows restriction runs on every platform's CI.
    Returns the list the argv of each call is appended to."""
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        if argv[0] in missing:
            raise FileNotFoundError(2, "The system cannot find the file specified", argv[0])
        if argv[0] == "whoami":
            return subprocess.CompletedProcess(argv, 0, stdout=f'"HOST\\operator","{OPERATOR_SID}"\r\n', stderr="")
        return subprocess.CompletedProcess(argv, icacls_exit, stdout="", stderr="Access is denied." if icacls_exit else "")

    monkeypatch.setattr(owner_only.subprocess, "run", run)
    owner_only._current_user_sid.cache_clear()
    monkeypatch.setattr(owner_only, "_current_user_sid", owner_only._current_user_sid.__wrapped__)
    return calls


def test_the_windows_restriction_resets_the_path_then_grants_the_current_user_by_sid(tmp_path, monkeypatch):
    """The exact commands, pinned on every platform. /reset first, because /inheritance:r alone
    leaves an entry set on the path itself. The grant names the SID the access check compares with,
    not a user name, which two accounts (a local and a domain one) can share."""
    file = tmp_path / "secrets.env"
    file.write_text("", encoding="utf-8")
    calls = _fake_windows_tools(monkeypatch)
    assert owner_only._restrict_windows(file) is None
    assert calls == [["whoami", "/user", "/fo", "csv", "/nh"],
                     ["icacls", str(file), "/reset"],
                     ["icacls", str(file), "/inheritance:r", "/grant:r", f"*{OPERATOR_SID}:F"]]


def test_the_windows_restriction_of_a_directory_is_inherited_by_what_is_created_in_it(tmp_path, monkeypatch):
    calls = _fake_windows_tools(monkeypatch)
    assert owner_only._restrict_windows(tmp_path) is None
    assert calls[-1] == ["icacls", str(tmp_path), "/inheritance:r", "/grant:r", f"*{OPERATOR_SID}:(OI)(CI)F"]


def test_the_windows_restriction_stops_at_the_first_command_icacls_refuses(tmp_path, monkeypatch):
    calls = _fake_windows_tools(monkeypatch, icacls_exit=5)
    assert owner_only._restrict_windows(tmp_path) == "Access is denied."
    assert [argv[2:] for argv in calls if argv[0] == "icacls"] == [["/reset"]]


@pytest.mark.parametrize("missing", ["icacls", "whoami"])
def test_a_windows_tool_that_cannot_be_started_is_a_reason_not_an_error(tmp_path, monkeypatch, missing):
    """A missing icacls or whoami must reach the caller as the same "could not restrict" text a
    refusal does: the warn-and-go-on writers print it, and only the backup archive stops on it."""
    _fake_windows_tools(monkeypatch, missing=(missing,))
    reason = owner_only._restrict_windows(tmp_path)
    assert reason is not None and missing in reason


def test_acl_trustees_leaves_out_an_entry_that_only_applies_to_what_is_created_later():
    """CREATOR OWNER (`CO`) entries are inherit-only (`IO`): they grant nothing on the path itself."""
    saved = f"d\r\nD:PAI(A;OICIIO;FA;;;CO)(A;OICI;FA;;;{OPERATOR_SID})\r\n"
    assert owner_only.acl_trustees(saved) == [OPERATOR_SID]


def test_the_owner_rights_entry_is_the_owner_not_someone_else():
    assert owner_only.accounts_besides(OPERATOR_SID, ["OW", OPERATOR_SID, "BU", "SY", "BU"]) == ["Users", "SYSTEM"]
    assert owner_only.accounts_besides(OPERATOR_SID, ["OW", OPERATOR_SID]) == []


def test_the_built_in_administrator_is_recognised_by_its_sddl_alias():
    administrator = "S-1-5-21-1111111111-2222222222-3333333333-500"
    assert owner_only.accounts_besides(administrator, ["LA"]) == []
    assert owner_only.accounts_besides(OPERATOR_SID, ["LA"]) == ["LA"]


def test_doctor_passes_when_nothing_is_materialized(tmp_path):
    assert doctor.secret_access_check(tmp_path / "out") == (True, "secrets : nothing materialized yet")

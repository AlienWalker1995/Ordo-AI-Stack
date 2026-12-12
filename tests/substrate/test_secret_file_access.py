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


def test_acl_accounts_reads_every_entry_of_an_icacls_listing():
    path = r"C:\stack dir\out\secrets.env"
    listing = (f"{path} NT AUTHORITY\\Authenticated Users:(I)(M)\n"
               f"{' ' * len(path)} NT AUTHORITY\\SYSTEM:(I)(F)\n"
               f"{' ' * len(path)} BUILTIN\\Users:(I)(RX)\n"
               f"{' ' * len(path)} S-1-5-21-1111111111-2222222222-3333333333-1001:(I)(M,DC)\n"
               "\n"
               "Successfully processed 1 files; Failed processing 0 files\n")
    assert owner_only.acl_accounts(listing, path) == [
        "NT AUTHORITY\\Authenticated Users", "NT AUTHORITY\\SYSTEM", "BUILTIN\\Users",
        "S-1-5-21-1111111111-2222222222-3333333333-1001"]


def test_acl_accounts_reads_a_directory_entry_with_inheritance_flags():
    path = r"C:\out\secrets"
    listing = f"{path} HOST\\operator:(OI)(CI)(F)\n\nSuccessfully processed 1 files; Failed processing 0 files\n"
    assert owner_only.acl_accounts(listing, path) == ["HOST\\operator"]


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


def test_doctor_passes_when_nothing_is_materialized(tmp_path):
    assert doctor.secret_access_check(tmp_path / "out") == (True, "secrets : nothing materialized yet")

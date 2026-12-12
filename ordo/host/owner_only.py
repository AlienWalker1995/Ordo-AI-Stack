"""Files and directories only their owner can reach, on POSIX and on Windows.

Everything on the host that holds a secret in clear text goes through here: `out/secrets.env`, the
file secrets under `out/secrets/`, a backup archive. On POSIX the mode says who may read a file. On
Windows `chmod` changes nothing but the read-only flag: a new file inherits its folder's access
control list, which usually lets every signed-in account read it, so the list is replaced with one
that names the current user alone (`icacls`).

`others_with_access` is the matching read: who besides the owner can reach a path. `ordo doctor`
reports the secret files it names.
"""
from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path


def _restrict(path: Path) -> str | None:
    """Limit `path` to its owner. Returns None when done, else why it could not be done."""
    if os.name != "nt":
        path.chmod(0o700 if path.is_dir() else 0o600)
        return None
    user = os.environ.get("USERNAME", "")
    if not user:
        return "USERNAME is not set"
    # (OI)(CI): what is created in the directory later inherits the same single entry.
    grant = f"{user}:(OI)(CI)F" if path.is_dir() else f"{user}:F"
    proc = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", grant],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        return (proc.stderr or proc.stdout).strip()
    return None


def restrict_to_owner(path: Path) -> str:
    """Make `path` readable by its owner only, and say how. On Windows `chmod` sets no access
    control, so the file's ACL is replaced with one granting the current user alone (icacls)."""
    failure = _restrict(path)
    if os.name == "nt":
        user = os.environ.get("USERNAME", "")
        if failure is not None:
            return (f"WARNING: could not restrict {path} to {user or 'the current user'} "
                    f"({failure}); restrict it by hand")
        return f"access limited to {user} (NTFS ACL)"
    return "access limited to the owner (mode 700/600)"


def restrict_to_owner_or_warn(path: Path) -> None:
    """`restrict_to_owner` for a caller with nothing to print on success. A failure is printed, not
    raised: the write goes on as it did before, and `ordo doctor` reports the path."""
    failure = _restrict(path)
    if failure is not None:
        print(f"WARNING: could not restrict {path} to its owner ({failure})", file=sys.stderr)


def write_owner_only(path: Path, text: str, mode: int = 0o600) -> None:
    """Write `text` to `path` atomically (temp file in the same directory, then replace), reachable
    by its owner only. The temp file is restricted before the text is written, so the text is never
    in a file others can read, and the replace keeps that file's access control.

    `mode` is the POSIX mode of the result, 0600 unless a caller needs otherwise (a file secret is
    0644 inside an owner-only directory). It changes nothing on Windows, where the access control
    list alone decides."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        restrict_to_owner_or_warn(Path(tmp))
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def acl_accounts(icacls_output: str, path: str) -> list[str]:
    """The accounts `icacls <path>` lists, in order. Its output is one entry per line, the first
    after the path itself: `<path> BUILTIN\\Users:(I)(RX)`, then `   NT AUTHORITY\\SYSTEM:(I)(F)`.
    An account it cannot name is printed as its SID. The closing summary line has no `:(`."""
    accounts = []
    for line in icacls_output.splitlines():
        entry = line.removeprefix(path).strip()
        account, separator, _rights = entry.partition(":(")
        if separator and account:
            accounts.append(account)
    return accounts


def others_with_access(path: Path) -> list[str]:
    """Who besides the owner can reach `path`; empty when it is owner-only. On POSIX that is
    `group` and `others` when the mode grants them anything. On Windows it is every account in the
    access control list except the current user. Raises OSError when the path cannot be examined."""
    if os.name != "nt":
        mode = path.stat().st_mode
        return [who for who, bits in (("group", stat.S_IRWXG), ("others", stat.S_IRWXO)) if mode & bits]
    # icacls writes account names in the console (OEM) code page.
    proc = subprocess.run(["icacls", str(path)], capture_output=True, text=True, encoding="oem", errors="replace")
    if proc.returncode != 0:
        raise OSError(f"icacls {path}: {(proc.stderr or proc.stdout).strip()}")
    current_user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lower()
    return [account for account in acl_accounts(proc.stdout, str(path)) if account.lower() != current_user]

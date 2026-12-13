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

import functools
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path


def _restrict(path: Path) -> str | None:
    """Limit `path` to its owner. Returns None when done, else why it could not be done."""
    if os.name == "nt":
        return _restrict_windows(path)
    try:
        path.chmod(0o700 if path.is_dir() else 0o600)
    except OSError as e:  # another account owns it, a read-only mount
        return str(e)
    return None


def _restrict_windows(path: Path) -> str | None:
    """`_restrict` on Windows: replace the path's access control list with one entry, for the current
    user. Every failure is returned as text, a tool that cannot be started included."""
    try:
        # By SID, as the access check compares: a user name can belong to two accounts (a local and
        # a domain one), and icacls would pick one of them.
        user = f"*{_current_user_sid()}"
        # (OI)(CI): what is created in the directory later inherits the same single entry.
        grant = f"{user}:(OI)(CI)F" if path.is_dir() else f"{user}:F"
        # Two steps, because neither does it alone: /reset drops the entries set on the path itself,
        # then /inheritance:r drops the inherited ones and /grant:r leaves the one entry.
        for arguments in (["/reset"], ["/inheritance:r", "/grant:r", grant]):
            proc = subprocess.run(["icacls", str(path), *arguments],
                                  capture_output=True, text=True, encoding="utf-8", errors="replace")
            if proc.returncode != 0:
                return (proc.stderr or proc.stdout).strip()
    except OSError as e:  # icacls or whoami is not on PATH, or the current user is unknown
        return str(e)
    return None


def restrict_to_owner(path: Path) -> str:
    """Make `path` readable by its owner only, and say how. On Windows `chmod` sets no access
    control, so the file's ACL is replaced with one granting the current user alone (icacls).
    A failure is the returned text, starting with WARNING: the caller must show it."""
    failure = _restrict(path)
    if failure is not None:
        return f"WARNING: could not restrict {path} to its owner ({failure}); restrict it by hand"
    if os.name == "nt":
        return "access limited to the current user (NTFS ACL)"
    return "access limited to the owner (mode 700/600)"


def require_owner_only(path: Path) -> None:
    """Limit `path` to its owner, or raise OSError saying why it could not be done. For a caller that
    must not go on to write secrets into the path, such as a backup archive."""
    failure = _restrict(path)
    if failure is not None:
        raise OSError(f"could not restrict {path} to its owner ({failure})")


def restrict_to_owner_or_warn(path: Path) -> None:
    """`restrict_to_owner` for a caller with nothing to print on success. A failure is printed, not
    raised: the write goes on as it did before, and `ordo doctor` reports the path."""
    failure = _restrict(path)
    if failure is not None:
        print(f"WARNING: could not restrict {path} to its owner ({failure})", file=sys.stderr)


def write_owner_only(path: Path, content: str | bytes, mode: int = 0o600) -> None:
    """Write `content` to `path` atomically (temp file in the same directory, then replace), reachable
    by its owner only. The temp file is restricted before the content is written, so the content is
    never in a file others can read, and the replace keeps that file's access control. Text is
    written as UTF-8 with its line endings as given.

    `mode` is the POSIX mode of the result, 0600 unless a caller needs otherwise (a file secret is
    0644 inside an owner-only directory). It changes nothing on Windows, where the access control
    list alone decides."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        restrict_to_owner_or_warn(Path(tmp))
        with os.fdopen(fd, "wb") as f:
            f.write(content.encode("utf-8") if isinstance(content, str) else content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# SDDL writes a well-known account as a two-letter alias instead of its SID. The ones a secret file
# usually inherits, named for the doctor line; any other trustee is printed as SDDL has it.
_SDDL_ALIASES = {"SY": "SYSTEM", "BA": "Administrators", "BU": "Users", "AU": "Authenticated Users",
                 "WD": "Everyone"}
# The start of one entry, `(type;flags;rights;object;inherited object;trustee`.
_SDDL_ENTRY = re.compile(r"\((\w+);([^;()]*);[^;()]*;[^;()]*;[^;()]*;([\w-]+)")
# The entry types that grant access (plain, object and callback allow). A deny entry grants nothing.
_SDDL_ALLOW_TYPES = {"A", "OA", "XA"}


def acl_trustees(saved_acl: str) -> list[str]:
    """Who the access control list `icacls <path> /save` wrote grants access to, in order: each a SID
    (`S-1-5-21-...`) or SDDL's alias for a well-known one (`SY`, `BA`). The saved text is the path's
    name on one line and the list in SDDL on the next, `D:AI(A;ID;FA;;;SY)(A;ID;FA;;;S-1-5-21-...)`.
    Only the SDDL line is read: it holds no account or path name, so it reads the same whatever the
    language of Windows or of those names."""
    sddl = saved_acl.strip().splitlines()[-1] if saved_acl.strip() else ""
    trustees = []
    for kind, flags, trustee in _SDDL_ENTRY.findall(sddl):
        # Flags are two letters each. `IO` is inherit-only: the entry is a template for what is
        # created under the path later (CREATOR OWNER entries are), and grants nothing on the path.
        inherit_only = "IO" in (flags[i:i + 2] for i in range(0, len(flags), 2))
        if kind in _SDDL_ALLOW_TYPES and not inherit_only:
            trustees.append(trustee)
    return trustees


def accounts_besides(current_user_sid: str, trustees: list[str]) -> list[str]:
    """The `trustees` of an access control list that are not the current user, each once, with the
    well-known ones named. The owner-rights entry (`OW`) is the owner, not someone else."""
    owner = {current_user_sid, "OW"}
    if current_user_sid.endswith("-500"):
        owner.add("LA")  # SDDL writes the built-in Administrator account (relative id 500) as `LA`
    others = [trustee for trustee in trustees if trustee not in owner]
    return [_SDDL_ALIASES.get(trustee, trustee) for trustee in dict.fromkeys(others)]


@functools.cache
def _current_user_sid() -> str:
    """The SID of the account running this process (`whoami /user`). Raises OSError when unknown,
    as it does by itself when whoami cannot be started."""
    proc = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True,
                          encoding="ascii", errors="replace")
    sid = re.search(r"S-1-[0-9-]+", proc.stdout)
    if proc.returncode != 0 or sid is None:
        raise OSError(f"whoami /user: {(proc.stderr or proc.stdout).strip()}")
    return sid.group(0)


def _saved_acl(path: Path) -> str:
    """The text `icacls <path> /save` writes (UTF-16). Raises OSError when icacls fails."""
    with tempfile.TemporaryDirectory(prefix="ordo-acl-") as scratch:
        saved = Path(scratch) / "acl"
        proc = subprocess.run(["icacls", str(path), "/save", str(saved)], capture_output=True, text=True,
                              encoding="oem", errors="replace")
        if proc.returncode != 0 or not saved.exists():
            raise OSError(f"icacls {path}: {(proc.stderr or proc.stdout).strip()}")
        return saved.read_bytes().decode("utf-16-le")


def others_with_access(path: Path) -> list[str]:
    """Who besides the owner can reach `path`; empty when it is owner-only. On POSIX that is
    `group` and `others` when the mode grants them anything. On Windows it is every account the
    access control list grants access to except the current user, compared by SID so that no account
    or path name has to survive the console's code page. Raises OSError when the path cannot be
    examined."""
    if os.name != "nt":
        mode = path.stat().st_mode
        return [who for who, bits in (("group", stat.S_IRWXG), ("others", stat.S_IRWXO)) if mode & bits]
    return accounts_besides(_current_user_sid(), acl_trustees(_saved_acl(path)))

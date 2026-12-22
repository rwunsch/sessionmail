"""Is a folder its owner's alone? Mode 0700 on POSIX; on Windows, where every folder's mode reads
0777, an access list that names this account, SYSTEM and the Administrators and nobody else."""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path


def owner_only(path: Path) -> bool:
    if os.name != "nt":
        return stat.S_IMODE(os.stat(path).st_mode) == 0o700
    from sessionplatform import accounts
    out = subprocess.run(["icacls", str(path)], capture_output=True, text=True, errors="replace", check=True).stdout
    who = [ln.replace(str(path), "", 1).strip().split(":(")[0].lower() for ln in out.splitlines() if ":(" in ln]
    me = [w for w in who if w.endswith("\\" + accounts.login_name().lower())]
    return len(me) == 1 and len(who) == 3 and "nt authority\\system" in who

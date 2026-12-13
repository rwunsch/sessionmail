"""What a test needs from the host that Windows does not have, said once.

A test that drives a POSIX program (`/bin/sh`, `true`, `sleep`, `python3`) or a
`#!` script cannot run on Windows: it is SKIPPED there, with the program named.
The one `#!` stub Windows can run is a Python `vmailbox-gen` (`RUNNABLE_STUBS`):
the product starts a generator through `_generator.argv`, which runs it by its
interpreter. Nothing here acts on a POSIX host.

- `posix_only_reason(args, kwargs)`: why a subprocess call cannot start on
  Windows because it names a POSIX-only program, or None. `conftest.py` calls it
  for every `Popen` on Windows (any fixture scope) and skips when it answers.
- `executable_script_reason(path, mode)`: the same for `os.chmod` making a `#!`
  stub executable; `conftest.py` skips the test on Windows when it answers.
- `SEP`: the Maildir info separator of this host (`:`; `!` on Windows, which forbids
  `:` in a file name): `f"{name}{SEP}2,S"`.
- `flock` and `LOCK_*`: `fcntl`'s, from `sessionplatform.locks`.
- `posix_accounts`: marker for a test that patches the password database.
- `needs_bash`, `needs_sh`: markers for a test that runs a real bash, or hands a child a `sh -c`.
- `IS_ROOT`, `MODES_NOT_ENFORCED`: the runner is root; or it is root or the host has
  no POSIX modes at all. A test that makes a file unreadable or a folder
  unwritable by its mode and expects the refusal is skipped when the latter holds.
- `home_of_user()`: the user's real home (the password database where there is
  one, else `USERPROFILE`), what `pwd.getpwuid(os.getuid()).pw_dir` is on POSIX.
- `user_name()`: the account's login name, the same way.
- `posix_modes`: marker for a test that asserts file modes or owners, which
  Windows has not (`stat` there knows the read-only bit alone).
- `say_command(text)` and `cat_command(path)`: a shell line that prints TEXT, or the
  file, on any host (a `secret_command`).
- `newer_than(roots, marker, ...)`: `find -newer`, in Python.
- `mkfifo(path)` and `utime_nofollow(path, times)`: `os.mkfifo` (a skip where there
  is none) and `os.utime(..., follow_symlinks=False)` (without the flag where the
  host cannot take it).
- `mkdirs(path)` and `write_text(path, text)`: make a directory tree and write a
  file at any length, through `sessionplatform.paths.native` (a Windows path
  of 248 characters or more needs the `\\\\?\\` form).
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from sessionplatform.maildir import INFO_SEP as SEP
from sessionplatform.locks import LOCK_EX, LOCK_NB, LOCK_SH, LOCK_UN
from sessionplatform.locks import flock as _flock
from sessionplatform.paths import native

#: Programs the suite starts by bare name that Windows has not.
POSIX_TOOLS = frozenset({"sh", "bash", "true", "false", "sleep", "cat", "env", "kill", "chmod", "python3"})

posix_modes = pytest.mark.skipif(
    not hasattr(os, "getuid"),
    reason="asserts POSIX file modes or owners; Windows has neither")


#: The `#!` stubs the conftest's own fixtures write for EVERY test (the hermetic
#: notmuch, the launchctl and systemctl doubles). A test that starts one is no
#: POSIX test: the product answers a stub that will not start, and that answer is
#: what the test sees, so it is not skipped. `conftest.py` fills this per test.
FIXTURE_STUBS: set[str] = set()


def _argv0(args: Sequence[object], kwargs: Mapping[str, object]) -> str | None:
    argv = args[0] if args else kwargs.get("args")
    if isinstance(argv, (str, bytes, os.PathLike)) and not isinstance(argv, (list, tuple)):
        first = os.fspath(argv)
        text = first.decode() if isinstance(first, bytes) else first
        return text.split()[0] if kwargs.get("shell") and text.split() else text
    if isinstance(argv, Sequence) and argv:
        first = os.fspath(argv[0]) if isinstance(argv[0], (str, bytes, os.PathLike)) else None
        return first.decode() if isinstance(first, bytes) else first
    return None


#: The stubs the PRODUCT starts through `_generator.argv`, which runs a Python one
#: by its interpreter on Windows (it cannot exec a `#!` script): a test may write
#: and run these there. Every other `#!` stub is a POSIX program.
RUNNABLE_STUBS = frozenset({"vmailbox-gen"})


#: Stubs the product only finds by NAME on PATH, which Windows does for a file with a
#: program extension alone: an extensionless stub is never found, so making one is
#: harmless, and a test that means "this was never asked" can run there.
PATH_ONLY_STUBS = frozenset({"postconf", "postmap", "scutil"})


def _shebang(path: str) -> bool:
    """PATH starts with `#!` and is not a Python stub the product runs on Windows."""
    try:
        with open(path, "rb") as handle:
            first = handle.readline(256)
    except OSError:
        return False
    if not first.startswith(b"#!"):
        return False
    return not (b"python" in first.lower() and os.path.basename(path) in RUNNABLE_STUBS)


def posix_only_reason(args: Sequence[object], kwargs: Mapping[str, object], *,
                      windows: bool = os.name == "nt") -> str | None:
    """Why the subprocess call (ARGS, KWARGS as given to `Popen`) cannot start on
    Windows, or None. WINDOWS=False (a POSIX host) always answers None."""
    if not windows or kwargs.get("shell"):
        return None
    argv0 = _argv0(args, kwargs)
    if not argv0 or argv0 in FIXTURE_STUBS:
        return None
    env = kwargs.get("env")
    path = (env if isinstance(env, Mapping) else os.environ).get("PATH", os.defpath)
    if argv0.startswith("/"):
        if not os.path.exists(argv0):
            return f"runs {argv0}, which Windows has not"
        return f"runs a #! script ({argv0}), which Windows cannot execute" if _shebang(argv0) else None
    if os.sep in argv0 or "\\" in argv0:
        return f"runs a #! script ({argv0}), which Windows cannot execute" if _shebang(argv0) else None
    for folder in path.split(os.pathsep):
        candidate = os.path.join(folder, argv0)
        if folder and os.path.isfile(candidate) and _shebang(candidate):
            return f"runs a #! script ({argv0}), which Windows cannot execute"
    if argv0 in POSIX_TOOLS and shutil.which(argv0, path=path) is None:
        return f"runs {argv0}, a POSIX program that Windows has not"
    return None


def flock(handle: int | object, operation: int) -> None:
    """`fcntl.flock` on any host (`sessionplatform.locks`), taking a file object
    as well as a descriptor, as `fcntl` does. A test imports this module `as fcntl`."""
    _flock(handle if isinstance(handle, int) else handle.fileno(), operation)  # type: ignore[attr-defined]


#: A test that patches the password database (`pwd.getpwuid`, `os.getuid`) that
#: `sessionplatform.accounts` reads on POSIX; Windows reads the account another way,
#: and `sessionplatform`'s own suite covers that.
posix_accounts = pytest.mark.skipif(
    os.name == "nt", reason="patches the password database, which Windows has not")

#: A test that runs a real `bash` (a Windows host has none unless Git for Windows is installed).
needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash, which this host has not")

#: A test that hands a child a `sh -c` command to run (the guard sees the child, not it).
needs_sh = pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh, which this host has not")

#: The runner is root: root reads a mode-000 file and writes a 0500 folder.
IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0

#: A file's mode cannot be what refuses a test's read or write: the runner is
#: root, or the host (Windows) has no POSIX modes to enforce.
MODES_NOT_ENFORCED = IS_ROOT or not hasattr(os, "getuid")


#: `USERPROFILE`, read when the suite is imported (the conftest moves it per test).
_PROFILE_AT_IMPORT = os.path.expanduser("~")


def home_of_user() -> Path:
    """The running user's real home: the password database's answer where there
    is one, else the `USERPROFILE` the run started with (Windows has no password
    database, and the conftest moves USERPROFILE for every test)."""
    try:
        import pwd
    except ImportError:
        return Path(_PROFILE_AT_IMPORT)
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def user_name() -> str:
    """The running user's login name (the password database's, else `getpass`)."""
    try:
        import pwd
    except ImportError:
        import getpass
        return getpass.getuser()
    return pwd.getpwuid(os.getuid()).pw_name


def executable_script_reason(path: object, mode: int, *, windows: bool = os.name == "nt") -> str | None:
    """Why `os.chmod(PATH, MODE)` is a test making a `#!` script executable, which
    Windows cannot run (it has no exec bit and no `#!`): the stubs the suite puts
    on PATH are such scripts. None on a POSIX host or for any other chmod."""
    if not windows or not mode & 0o111 or not isinstance(path, (str, bytes, os.PathLike)):
        return None
    if os.path.basename(os.fsdecode(path)) in PATH_ONLY_STUBS:
        return None
    return f"makes a #! script executable ({os.fsdecode(path)}), which Windows cannot run" \
        if _shebang(os.fsdecode(path)) else None


def say_command(text: str) -> str:
    """A shell command line that prints TEXT with no newline, on any host
    (`printf TEXT` is POSIX's; Windows' `cmd.exe` has no printf). For a config's
    `secret_command`, which the product runs with `shell=True`."""
    code = f"import sys; sys.stdout.write({text!r})"
    return f'"{sys.executable}" -c "{code}"'


def cat_command(path: str | os.PathLike[str]) -> str:
    """A shell command line that prints the file at PATH, or nothing when there is none."""
    code = (f"import os, sys; p = {os.fspath(path)!r}; "
            "sys.stdout.write(open(p, encoding='utf-8').read() if os.path.exists(p) else '')")
    return f'"{sys.executable}" -c "{code}"'


def newer_than(roots, marker, *, maxdepth: int | None = None, name: str | None = None) -> list[str]:
    """`find ROOTS -newer MARKER [-maxdepth N] [-name GLOB]`, in Python: the paths under
    ROOTS (the roots themselves included) modified after MARKER. Windows has no `find`
    that means this."""
    import fnmatch
    since = os.stat(marker).st_mtime_ns
    found: list[str] = []
    for root in ([roots] if isinstance(roots, (str, os.PathLike)) else roots):
        root = os.fspath(root)
        for here, dirs, files in os.walk(root):
            depth = 0 if here == root else os.path.relpath(here, root).count(os.sep) + 1
            if maxdepth is not None and depth >= maxdepth:
                dirs[:] = []
            for entry in ([here] if depth == 0 else []) + [os.path.join(here, n) for n in dirs + files]:
                if maxdepth is not None and entry != here and depth + 1 > maxdepth:
                    continue
                if name is not None and not fnmatch.fnmatch(os.path.basename(entry), name):
                    continue
                try:
                    if os.lstat(entry).st_mtime_ns > since:
                        found.append(entry)
                except OSError:
                    pass
    return found


def mkfifo(path: str | os.PathLike[str], mode: int = 0o666) -> None:
    """`os.mkfifo`, or a SKIP where the host has no named pipes in the file system."""
    if not hasattr(os, "mkfifo"):
        pytest.skip("needs os.mkfifo: Windows has no named pipes in the file system")
    os.mkfifo(path, mode)


def utime_nofollow(path: str | os.PathLike[str], times: tuple[float, float]) -> None:
    """`os.utime(path, times, follow_symlinks=False)` where the host can set a
    link's own times, else on what the link names (Windows)."""
    if os.utime in os.supports_follow_symlinks:
        os.utime(path, times, follow_symlinks=False)
    else:
        os.utime(path, times)


def mkdirs(path: str | os.PathLike[str]) -> Path:
    """PATH and its parents, at any length; the Path itself, as given."""
    os.makedirs(native(path), exist_ok=True)
    return Path(path)


def write_text(path: str | os.PathLike[str], text: str) -> Path:
    """TEXT (UTF-8) into PATH, its folder made first, at any length."""
    mkdirs(Path(path).parent)
    with open(native(path), "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    return Path(path)


def signal_self(signum: int) -> None:
    """Deliver SIGNUM to this process's own handler, as an outside `kill` would.

    POSIX: `os.kill(os.getpid(), SIGNUM)`, exactly as the tests did. Windows: `os.kill`
    on its own pid is TerminateProcess (exit code SIGNUM), which ends the test run
    itself with no handler run, so the C runtime's `raise` is used there: it runs
    the handler the code under test installed, in this process."""
    import signal
    if os.name == "nt":
        signal.raise_signal(signum)
    else:
        os.kill(os.getpid(), signum)

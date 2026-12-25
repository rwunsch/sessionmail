"""Where the map generator (`vmailbox-gen`) is, asked one way by every caller.

Before this module there were three lookups with
two rules: `_seat._run_generator`, `_archive.generator` and
`_drop.generator` each built their own list of candidates. This is the one
lookup they share. It is a module of its own because `_seat.py` and
`_drop.py` are edited by other cards (`_birth.py` was split for the same
reason).

The order:

1. ``$SESSIONMAIL_VMAILBOX_GEN``. A SET variable is the ONLY candidate:
   when its file is missing, the answer is None and nothing later is asked.
   This fails closed on purpose. The test suite's conftest sets it to a path
   that does not exist, so that a test that forgets its fixture can never
   reach the generator that writes the LIVE map. An
   operator's pin means "this copy", never "this copy or any other".
1b. With the variable unset, the settings file's ``postfix.generator``: a
   pin of the same kind, the only candidate when set.
2. ``vmailbox-gen`` on the PATH in the env the caller was handed (the
   process PATH when that env names none).
3. ``<mail root>/.postfix/vmailbox-gen``.
4. The copy shipped inside this package, LAST, and only when the caller
   asks for it (``packaged=True``).

Which file is found and how it is RUN are separate: `argv` runs a bash
generator as its Python port (`_vmailbox_gen`) where bash cannot run it
(Windows, or no bash on PATH), so the order above is the same everywhere.

Step 4 is for READ-ONLY callers only. Today that is the mail drop, which
runs the generator's print modes on every send and writes no postfix map.
The callers that WRITE a live map (`_seat._run_generator`, and `_archive`,
which regenerates through it) pass ``packaged=False`` and stop at step 3.
Making the packaged copy the one that writes a live map is reserved to
the project owner (OpenSpec change `vmailbox-gen-comes-home`), so the packaged copy is
never a writer. The tests pin both orders.
"""
from __future__ import annotations

import importlib
import io
import locale
import os
import shutil
import subprocess
import sys
import threading
import traceback
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

#: The pin. Set, it is the only candidate (see the module docstring).
VAR = "SESSIONMAIL_VMAILBOX_GEN"
#: The generator's file name, on PATH and in `<mail root>/.postfix/`.
NAME = "vmailbox-gen"
#: The copy shipped inside this package. Read-only callers only.
PACKAGED = Path(__file__).parent / "postfix" / NAME

#: The `source` of a `Found`, one per step, in order.
SOURCE_ENV = "env"
SOURCE_FILE = "settings file"
SOURCE_PATH = "PATH"
SOURCE_MAIL_ROOT = "mail root"
SOURCE_PACKAGED = "packaged"


@dataclass(frozen=True)
class Found:
    """A generator file that exists, and the step that found it."""
    path: str
    source: str


def candidates(env: Mapping[str, str], mail_root: Path, *, packaged: bool
               ) -> list[tuple[str | None, str]]:
    """The (path, source) pairs `find` tries, in order. A path is None when
    its step has nothing to offer (an unset pin, nothing on PATH)."""
    pin = env.get(VAR)
    if pin:
        return [(pin, SOURCE_ENV)]
    filed = _file_pin(env)
    if filed is not None:
        return [(filed, SOURCE_FILE)]
    steps: list[tuple[str | None, str]] = [
        (shutil.which(NAME, path=env.get("PATH")), SOURCE_PATH),
        (str(Path(mail_root) / ".postfix" / NAME), SOURCE_MAIL_ROOT),
    ]
    if packaged:
        steps.append((str(PACKAGED), SOURCE_PACKAGED))
    return steps


def find(env: Mapping[str, str], mail_root: Path, *, packaged: bool) -> Found | None:
    """The first candidate that is a file, else None.

    PACKAGED is required and has no default, so every caller says which
    order it is on: True for a read-only caller (the drop), False for a
    caller that writes a live map."""
    for path, source in candidates(env, mail_root, packaged=packaged):
        if path and os.path.isfile(path):
            return Found(path, source)
    return None


def expected(env: Mapping[str, str], mail_root: Path) -> str:
    """The path to name when `find` found nothing: the pin when one is set,
    else the mail root's copy (the last step a writing caller asks)."""
    return env.get(VAR) or _file_pin(env) or str(Path(mail_root) / ".postfix" / NAME)


def _file_pin(env: Mapping[str, str]) -> str | None:
    """The settings file's `postfix.generator`, read only where the variable
    is unset: like the variable, a set value is the ONLY candidate."""
    from . import _settings              # here, not at import: _settings is the higher layer
    return _settings.file_path("postfix.generator", env)


def spawn_env(env: Mapping[str, str]) -> dict[str, str] | None:
    """The environment for a generator child when the settings file has a
    value the script reads from a variable and ENV does not set it: a copy of
    ENV with that variable added. None when there is nothing to add, so the
    caller spawns exactly as before. Only the suffix is passed: the script's
    root and host come from its own flags (`--root`, `--host`)."""
    from . import _magicdns, _settings
    if (env.get(_magicdns.SUFFIX_VAR) or "").strip():
        return None
    filed = _settings.file_text(_magicdns.FILE_KEY, env)
    if filed is None:
        return None
    return {**env, _magicdns.SUFFIX_VAR: filed}


#: True on native Windows, where no bash script can be run (a module
#: constant so a test can play Windows).
WINDOWS = os.name == "nt"

#: The generator's Python port, run by the interpreter running this package.
PORT = [sys.executable, "-m", "sessionmail._vmailbox_gen"]


#: The bash a copy without its execute bit is run through when none is on PATH.
BASH_FALLBACK = "/bin/bash"


def argv(path: str, args: Sequence[str], env: Mapping[str, str],
         port: Sequence[str] | None = None) -> list[str]:
    """The command that runs the generator at PATH. PORT is the command that
    stands in for a bash script where bash cannot run it (default: the map
    generator's, `PORT`); `_magicdns` names its helper's.

    A BASH generator (its first line a `#!` naming bash, as the shipped
    script's is) runs as the Python port, `_vmailbox_gen`, wherever bash
    cannot run it: always on Windows (exec of a script fails there,
    WinError 193; and its `bash.exe` is WSL's, another machine), and on a
    host where the bash it would be run by is not there (`#!/usr/bin/env
    bash` with no bash on ENV's PATH; a missing `#!/bin/bash`). Everywhere
    else it runs as itself: by its own shebang when it is executable, else
    through bash, so a copy that lost its execute bit in an install still
    runs. Any other generator (an operator's own program) is run as it
    always was."""
    shebang = _shebang(path)
    is_bash = shebang is not None and "bash" in shebang
    executable = os.access(path, os.X_OK) and not WINDOWS
    bash = shutil.which("bash", path=env.get("PATH"))
    if is_bash and (WINDOWS or not _runnable(shebang, executable, bash)):
        return [*(PORT if port is None else port), *args]
    if executable or WINDOWS:
        return [path, *args]
    return [bash or BASH_FALLBACK, path, *args]


def run(path: str, args: Sequence[str], env: Mapping[str, str],
        child_env: Mapping[str, str] | None, timeout: float,
        port: Sequence[str] | None = None) -> subprocess.CompletedProcess:
    """`argv(PATH, ARGS, ENV, PORT)`, run with CHILD_ENV (None: this process's
    own) and its output captured as text. Raises what `subprocess.run` does.

    When the command is the Python port it runs INSIDE this process, if that
    is the same thing: the environment it would get is this process's, and no
    other thread is here to see the standard streams change hands. On Windows
    a Python child costs about half a second, and one send ran four
    (2.2 s of 2.9 s, measured 2026-12-22). TIMEOUT is the child's alone:
    inside, the port's own limits on what it asks (`ps`, tailscale) hold."""
    cmd = argv(path, args, env, port)
    stand_in = list(PORT if port is None else port)
    if cmd[:len(stand_in)] == stand_in and _same_place(child_env):
        return _inside(stand_in[-1], cmd)
    return subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="surrogateescape", timeout=timeout, check=False,
                          env=None if child_env is None else dict(child_env))


def _same_place(child_env: Mapping[str, str] | None) -> bool:
    return threading.active_count() == 1 and (child_env is None or dict(child_env) == dict(os.environ))


def _inside(module: str, cmd: list[str]) -> subprocess.CompletedProcess:
    """MODULE's `main` with the words of CMD after `-m MODULE`, as its own
    process would answer: a crash is exit 1 with the traceback on stderr."""
    out, err = (io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="surrogateescape", write_through=True)
                for _ in range(2))
    kept, collate = (sys.stdout, sys.stderr), locale.setlocale(locale.LC_COLLATE)
    sys.stdout, sys.stderr = out, err
    try:
        code = importlib.import_module(module).main(cmd[cmd.index(module) + 1:])
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else int(e.code is not None)
    except subprocess.TimeoutExpired:
        raise                       # a program the port asked hangs: run()'s timeout to the caller
    except Exception:  # noqa: BLE001 - what a child's crash is to its caller
        traceback.print_exc()
        code = 1
    finally:
        sys.stdout, sys.stderr = kept
        locale.setlocale(locale.LC_COLLATE, collate)
    said = [s.buffer.getvalue().decode("utf-8", "surrogateescape").replace("\r\n", "\n") for s in (out, err)]
    return subprocess.CompletedProcess(cmd, code or 0, *said)


def _shebang(path: str) -> str | None:
    """PATH's `#!` line without the `#!`, or None when it has none."""
    try:
        with open(path, "rb") as f:
            first = f.readline(256)
    except OSError:
        return None
    if not first.startswith(b"#!"):
        return None
    return first[2:].decode("utf-8", "replace").strip()


def _runnable(shebang: str, executable: bool, bash: str | None) -> bool:
    """Whether the bash that would run the script is there: the shebang's
    (an `env bash` asks PATH), or, for a copy without its execute bit, the
    one on PATH else BASH_FALLBACK."""
    if not executable:
        return bash is not None or os.access(BASH_FALLBACK, os.X_OK)
    words = shebang.split()
    if not words:
        return False
    if os.path.basename(words[0]) == "env":
        return len(words) > 1 and (bash is not None if words[1] == "bash"
                                   else shutil.which(words[1]) is not None)
    return os.access(words[0], os.X_OK)

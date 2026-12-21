"""The map generator's two implementations, as the suites run them.

`postfix/vmailbox-gen` (bash) is the reference; `sessionmail._vmailbox_gen`
is its Python port. A suite that runs "the generator" by path runs both: the
port through a small executable shim, so `[str(path), *args]` works for
either. A test that reads the bash text itself (a shebang, a function lifted
out of the script, a git revision) is about the bash and says so with
`bash_only`.
"""
from __future__ import annotations

import os
import sys
from importlib.resources import as_file, files
from pathlib import Path

import pytest

#: The parameter ids of a suite that runs both.
IMPLS = ("bash", "python")

#: The marker line every shim carries; `is_python` looks for it.
MARK = "# sessionmail test shim: the Python vmailbox-gen"

SHIM = """#!{python}
{mark}
import sys
import sessionmail._vmailbox_gen as gen
{patch}sys.exit(gen.main())
"""


def python_shim(directory: Path, *, default_map: str | None = None,
                name: str = "vmailbox-gen") -> Path:
    """An executable at DIRECTORY/NAME that runs the Python generator.
    DEFAULT_MAP, when given, replaces the pinned target, as the live-guard
    rig patches the bash's `DEFAULT_MAP=` line."""
    directory.mkdir(parents=True, exist_ok=True)
    patch = f"gen.DEFAULT_MAP = {default_map!r}\n" if default_map else ""
    path = directory / name
    path.write_text(SHIM.format(python=sys.executable, mark=MARK, patch=patch), encoding="utf-8")
    path.chmod(0o755)
    return path


def command(generator: Path) -> list[str]:
    """The words that start GENERATOR. Windows cannot exec a `#!` script (WinError 193),
    and nobody does there: `_generator.argv` runs the port by its interpreter, as here."""
    if os.name == "nt" and is_python(generator):
        return [sys.executable, str(generator)]
    return [str(generator)]


def windows_env() -> dict[str, str]:
    """What a hand-built environment must still hold for a program to start on Windows."""
    return {k: os.environ[k] for k in ("SYSTEMROOT", "SYSTEMDRIVE") if k in os.environ and os.name == "nt"}


def is_python(generator: Path) -> bool:
    """Whether GENERATOR is a shim for the Python port."""
    try:
        return MARK in Path(generator).read_text(errors="replace", encoding="utf-8")[:400]
    except OSError:
        return False


def bash_only(generator: Path, why: str) -> None:
    """Skip the running test for the Python port: WHY says what it reads."""
    if is_python(generator):
        pytest.skip(f"bash only: {why}")


def bash_generator():
    """The packaged bash script, as a context manager yielding its Path."""
    return as_file(files("sessionmail").joinpath("postfix/vmailbox-gen"))


def generator_for(impl: str, directory: Path):
    """A context manager yielding the generator IMPL ("bash" or "python")."""
    from contextlib import contextmanager

    @contextmanager
    def cm():
        if impl == "bash":
            with bash_generator() as path:
                yield Path(path)
        else:
            yield python_shim(directory)
    return cm()

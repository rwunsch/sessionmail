"""`postfix/magicdns-suffix` in Python, one to one: the helper a host without
bash runs in its place.

The bash script stays the reference: the order, the messages and the exit
codes are its own, and `tests/test_magicdns_suffix_differential.py` runs both
over many cases and holds stdout, stderr, exit code and timing class equal.
The rules themselves are not written a second time. They live in
`_vmailbox_gen._suffix`, the port the map generator carries (the generator
asks the suffix through it); this module adds only what the standalone script
has and the generator never uses: `--trace`, `-h`, and the usage errors.

`_magicdns._ask_helper` runs it (`python -m sessionmail._magicdns_suffix`)
through `_generator.argv`, wherever bash cannot run the script: always on
native Windows, and on a host with no bash on PATH. Where bash is there the
script runs as itself, as before.

Standard library and `sessionplatform` only (through `_vmailbox_gen`).
"""

from __future__ import annotations

import re
import sys

from . import _vmailbox_gen as _gen

PROG = "magicdns-suffix"

#: The bash reference, shipped beside the generator: `--help` prints its header.
SCRIPT = _gen.SCRIPT.with_name(PROG)


def _help() -> str:
    """The script's header as its `-h` prints it: lines 2 up to (not
    including) `set -uo pipefail`, one `#` and then one space taken off each."""
    try:
        lines = SCRIPT.read_text(encoding=_gen._ENC, errors=_gen._ERRS).split("\n")
    except OSError:
        return ""
    out = []
    for line in lines[1:]:
        if re.match(r"^set -uo pipefail", line):
            break
        if line.startswith("#"):
            line = line[1:]
        if line.startswith(" "):
            line = line[1:]
        out.append(line + "\n")
    return "".join(out)


def main(argv: list[str] | None = None) -> int:
    """Run the helper with ARGV (default: the process's), return its exit code:
    0 the suffix is on stdout, 1 none (the reasons on stderr), 2 a usage error."""
    args = sys.argv[1:] if argv is None else list(argv)
    first = args[0] if args else ""
    trace = False
    if first == "":
        pass
    elif first == "--trace":
        trace = True
    elif first in ("-h", "--help"):
        _gen._out(_help())
        return 0
    else:
        _gen._err(f"{PROG}: error: unknown argument: {first} (try --help)\n")
        return 2
    if _gen._suffix_timeout() is None:
        return 2
    got = _gen._suffix(trace)
    if got is None:
        return 1
    _gen._out(got + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

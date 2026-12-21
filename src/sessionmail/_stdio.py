"""What the commands print, on Windows too.

A pipe's encoding on Windows is the machine's code page (cp1252 on most), which has
no word for much of what these commands print. Every reader of theirs - an agent, a
hook, the bundled scripts - reads UTF-8.
"""

from __future__ import annotations

import os
import sys

__all__ = ["utf8_on_windows"]


def utf8_on_windows() -> None:
    """stdout and stderr in UTF-8. Elsewhere the locale's own encoding stands."""
    if os.name != "nt":
        return
    for stream, errors in ((sys.stdout, None), (sys.stderr, "backslashreplace")):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors=errors)

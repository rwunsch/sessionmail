"""The fake search engine, shared by the suites that need a real answer.

Beside `invocations.py` and for the same reason: it is test data, not test
logic. `tests/conftest.py` gives every test an engine that answers "no
results"; this is the one a test drives on purpose.

Fixtures are `alpha` and `beta` at `example.invalid`, never a real seat or
host - `slipbox/project-conventions.md` convention 9.
"""

from __future__ import annotations

import stat
import subprocess
import sys
from pathlib import Path

#: It logs the argv it was handed so a test can assert the query went
#: through unedited, and it can be told to fail, so the failure path is
#: watched rather than assumed (Charter 3).
FAKE_NOTMUCH = """#!{python}
import os, sys
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("\\x1f".join(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args and args[0].startswith("--config="):
    args = args[1:]     # every call names its profile first (test_notmuch_profile_host)
if os.environ.get("FAKE_FAIL"):
    sys.stderr.write("Error: Cannot open database\\n")
    sys.exit(1)
if os.environ.get("FAKE_GARBAGE"):
    sys.stdout.write("not json at all")
    sys.exit(0)
if args[0:1] == ["count"] and "--lastmod" in args:
    if os.environ.get("FAKE_NO_LASTMOD"):
        sys.exit(1)
    sys.stdout.write("0\\tfake-uuid\\t" + os.environ.get("FAKE_REVISION", "0") + "\\n")
    sys.exit(0)
sys.stdout.write(open(os.environ["FAKE_JSON"]).read())
"""

#: The same engine, but it ANSWERS THE QUERY: `FAKE_KNOWN` is the comma-
#: separated list of ids that exist, and an `id:` query for anything else
#: answers `[]` - which is what real notmuch does. Needed by the many-id
#: scenario (specs/message, "Read and mark take many ids in one call"): one
#: replayed payload cannot express "two of these three are in the box".
FAKE_NOTMUCH_BY_ID = """#!{python}
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("\\x1f".join(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args and args[0].startswith("--config="):
    args = args[1:]     # every call names its profile first (test_notmuch_profile_host)
if args[0:1] == ["count"] and "--lastmod" in args:
    sys.stdout.write("0\\tfake-uuid\\t0\\n")
    sys.exit(0)
known = [i for i in os.environ.get("FAKE_KNOWN", "").split(",") if i]
wanted = sys.argv[-1]
wanted = wanted[3:] if wanted.startswith("id:") else wanted
if wanted in known:
    one = {{"id": wanted, "timestamp": 1, "date_relative": "Today 09:00",
           "headers": {{"From": "beta@example.invalid", "Subject": wanted, "Date": "..."}}}}
    sys.stdout.write(json.dumps([[[one, []]]]))
else:
    sys.stdout.write("[]")
"""


def message(mid: str, timestamp: int, sender: str, subject: str) -> dict:
    """One message in notmuch's `show --format=json` shape."""
    return {
        "id": mid,
        "timestamp": timestamp,
        "date_relative": "Today 09:00",
        "headers": {"From": sender, "Subject": subject, "Date": "..."},
    }


def forest(*messages: dict) -> list:
    """notmuch wraps messages as a forest of [message, [replies]] pairs."""
    return [[[m, []] for m in messages]]


def write_fake(path: Path, source: str = FAKE_NOTMUCH) -> Path:
    """Write SOURCE as an executable script with an ABSOLUTE interpreter.

    Not `#!/usr/bin/env python3`: a test may replace $PATH (the version
    -mismatch scenario does exactly that), and a fake that cannot start
    because `env` lost python3 looks exactly like the code under test
    refusing to run. Measured Sun 2030-06-09.
    """
    path.write_text(source.format(python=sys.executable), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def fake_sign_bytes(data: bytes, env, ns: str) -> str | None:
    """`_sender.sign_bytes`, faked: signs with the private half beside
    $CLAUDE_SESSION_PUB when an agent socket is named, as the real one signs
    under that socket. The bare base64, or None, exactly as the real one.
    Here, not in tests/test_init_mint.py, so a tool's child can import it
    (SM-926: this module imports no command module)."""
    pub = env.get("CLAUDE_SESSION_PUB", "")
    if not (env.get("CLAUDE_SESSION_AGENT_SOCK") and pub.endswith(".pub")
            and Path(pub[:-4]).is_file()):
        return None
    done = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", pub[:-4], "-n", ns, "-"],
                          input=data, capture_output=True)
    if done.returncode != 0:
        return None
    return "".join(l for l in done.stdout.decode().splitlines() if "SSH SIGNATURE" not in l)


def fake_scutil_only(env=None):
    """`_host.scutil_binary` for the suite (SM-941): a `scutil` on ENV's PATH,
    unless it is the host's own (`_host.SCUTIL`); else None. Here, not in
    tests/conftest.py, so a tool's child can import it by reference (SM-964:
    this module imports no command module, and `_host` only when called)."""
    import os
    import shutil

    from sessionmail import _host

    env = os.environ if env is None else env
    found = shutil.which("scutil", path=env.get("PATH"))
    if found is None or os.path.realpath(found) == os.path.realpath(_host.SCUTIL):
        return None
    return found


def claude_interactive(session, ps=None, claude=None):
    """`_seat.claude_headless` for the suite (SM-1034 fix-002): this
    session's claude runs WITHOUT `-p`/`--print`, whatever argv launched the
    runner. The real one reads the argv of the pid the conftest pins
    `claude_for` to, which is the runner's own, and a bare `-p` there
    (pytest's plugin flag) reads as `claude -p`. Shaped like the real one:
    it asks `claude_for` as the real one does, and says None (cannot say)
    when no claude is found. Here, not in tests/conftest.py, so a tool's
    child can import it by reference (this module imports no command
    module, and `_seat` only when called)."""
    from sessionmail import _seat

    pid = _seat.claude_for(session, ps=ps) if claude is None else claude
    return None if pid is None else False

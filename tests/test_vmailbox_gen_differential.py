"""The bash generator and its Python port, run side by side and held equal.

`postfix/vmailbox-gen` (bash) is the reference; `sessionmail._vmailbox_gen`
is its port. Every test here builds a fixture, runs BOTH with the same
argv and the same environment, and asserts the same exit code, the same
stdout, the same stderr and the same files written (names, modes, bytes).
A writing run is made twice over one tree: the tree is copied aside before
the bash run and put back before the Python run, so every path in every
message is the same.

What is NOT compared, and why (each is a documented difference of the port,
see `_vmailbox_gen`'s docstring): the refusal "no 'jq' on PATH" (the port
needs no jq); a missing `magicdns-suffix` beside the script (the port
carries the definition); the wording of a POSIX run with HOME unset; the
timestamp in `.state/regen-failures.log` (masked: two runs, two seconds).

Hermetic: every root, HOME, map dir, sidecar dir and TMPDIR is under
tmp_path; `ps` and `session` are fakes first on PATH; postconf is a missing
file; `MAGICDNS_TAILSCALE_BUNDLE` is empty. Nothing live is read or written.
"""
from __future__ import annotations

from platform_support import MODES_NOT_ENFORCED
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _vgen import bash_generator, python_shim

HOST = "testhost"
SUFFIX = "example.ts.net"
FQDN = f"{HOST}.{SUFFIX}"
STARTED = "Sun Jun 09 12:00:00 2030"
LATER = "Sun Jun 09 12:00:05 2030"

def _jq_version() -> str:
    try:
        return subprocess.run(["jq", "--version"], capture_output=True, text=True,
                              check=False).stdout.strip()
    except OSError:
        return ""


# The port reproduces jq 1.8's parse, print and error rules (measured on
# jq-1.8.2); an older jq on PATH is another reference (jq 1.6 prints 1E+3
# as 1000 and 1.0 as 1, measured), so the comparison is skipped.
pytestmark = pytest.mark.skipif(os.name == "nt" or not _jq_version().startswith("jq-1.8"),
                                reason="the bash reference needs bash and jq 1.8")

FAKE_PS = """#!/bin/sh
[ -n "${FAKE_PS_EXIT:-}" ] && exit "$FAKE_PS_EXIT"
cat "$FAKE_PS_TABLE"
"""

FAKE_SESSION = """#!/bin/sh
echo "$*" >> "$FAKE_SESSION_CALLS"
[ -n "${FAKE_SESSION_JSON:-}" ] || exit 1
cat "$FAKE_SESSION_JSON"
"""

FAKE_POSTMAP = """#!/bin/sh
f="${1#hash:}"
cp "$f" "$f.db"
"""


# ── the two generators ──────────────────────────────────────────────────

@pytest.fixture(scope="module")
def gens(tmp_path_factory) -> dict[str, Path]:
    with bash_generator() as bash:
        yield {"bash": Path(bash), "python": python_shim(tmp_path_factory.mktemp("pygen"))}


def _snapshot(top: Path) -> list[tuple]:
    """Every entry under TOP: path, kind, mode, bytes (a breadcrumb's
    timestamps masked)."""
    if not top.exists():
        return []
    out = []
    for p in sorted(top.rglob("*")):
        rel = str(p.relative_to(top))
        if p.is_symlink():
            out.append((rel, "link", os.readlink(p)))
        elif p.is_dir():
            out.append((rel, "dir", oct(p.stat().st_mode & 0o7777)))
        else:
            data = p.read_bytes()
            if p.name == "regen-failures.log":
                data = re.sub(rb"(?m)^[^\t]*\t", b"<when>\t", data)
            out.append((rel, "file", oct(p.stat().st_mode & 0o7777), data))
    return out


class Rig:
    """One fixture: a tree, an env, and the fakes on PATH."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.root = tmp / "root"
        self.home = tmp / "home"
        self.home.mkdir(parents=True)
        self.smhome = tmp / "sessionmail"
        self.sidecars = tmp / "claude-sessions"
        self.sidecars.mkdir()
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for name, text in (("ps", FAKE_PS), ("session", FAKE_SESSION),
                           ("postmap", FAKE_POSTMAP)):
            (self.bin / name).write_text(text, encoding="utf-8", newline="")
            (self.bin / name).chmod(0o755)
        self.ps_table = tmp / "ps.txt"
        self.ps_table.write_text("", encoding="utf-8", newline="")
        self.maps = tmp / "maps"
        self.env = {
            "PATH": f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(self.home),
            "TMPDIR": str(tmp),
            "LC_ALL": "C",
            "MAGICDNS_SUFFIX": SUFFIX,
            "MAGICDNS_TAILSCALE_BUNDLE": "",
            "SESSION_SIDECAR_DIR": str(self.sidecars),
            "SESSIONMAIL_HOME": str(self.smhome),
            "SESSIONMAIL_POSTCONF": str(tmp / "no-postconf"),
            "FAKE_PS_TABLE": str(self.ps_table),
            "FAKE_SESSION_CALLS": str(tmp / "session-calls"),
        }

    # -- building ----------------------------------------------------------

    def box(self, rel: str) -> Path:
        p = self.root / rel
        for leaf in ("new", "cur", "tmp"):
            (p / leaf).mkdir(parents=True, exist_ok=True)
        return p

    def session(self, pid: int, sid, agent=None, *, start: str = STARTED,
                ps_start: str | None = STARTED, raw: str | None = None, **extra) -> None:
        car = {"pid": pid, "sessionId": sid, "procStart": start, **extra}
        if agent is not None:
            car["agent"] = agent
        (self.sidecars / f"{pid}.json").write_text(raw if raw is not None else json.dumps(car), encoding="utf-8", newline="")
        if ps_start is not None:
            with self.ps_table.open("a") as f:
                f.write(f"{pid:>5} {ps_start}    \n")

    def write(self, path: Path, text: str | bytes) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8", newline="")
        return path

    def tools(self, kind: str, name: str, data, file: str = "mail.json") -> Path:
        """A sessiontools layer: seats/<name> or sessions/<name>, on the fresh rule's leaf."""
        at = self.home / ".sessionkit" / "tools" / "state" / kind / name / "settings"
        if file != "mail.json":
            at = at / "mail.d"
        text = data if isinstance(data, (str, bytes)) else json.dumps(data)
        return self.write(at / file, text)

    # -- running -----------------------------------------------------------

    def run(self, gen: Path, args: list[str], env: dict[str, str],
            interp: str | None = None) -> subprocess.CompletedProcess:
        cmd = [interp, str(gen)] if interp else [str(gen)]
        return subprocess.run([*cmd, *args], capture_output=True, env=env, check=False,
                              timeout=120)

    def both(self, gens: dict[str, Path], args: list[str], *, env_over=None,
             watch: tuple[Path, ...] = (), bash: str | None = None) -> dict[str, tuple]:
        """Run both over this fixture; return each one's (rc, stdout, stderr,
        snapshots of WATCH and the root). The tree is put back between them."""
        env = dict(self.env)
        for k, v in (env_over or {}).items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
        keep = self.tmp.parent / (self.tmp.name + ".keep")
        if keep.exists():
            shutil.rmtree(keep)
        shutil.copytree(self.tmp, keep, symlinks=True)
        got = {}
        for impl in ("bash", "python"):
            done = self.run(gens[impl], args, env, bash if impl == "bash" else None)
            snaps = tuple(_snapshot(w) for w in (*watch, self.root, self.maps))
            got[impl] = (done.returncode, done.stdout.decode("utf-8", "surrogateescape"),
                         done.stderr.decode("utf-8", "surrogateescape"), snaps)
            shutil.rmtree(self.tmp)
            shutil.copytree(keep, self.tmp, symlinks=True)
        shutil.rmtree(keep)
        return got


def assert_same(got: dict[str, tuple]) -> tuple:
    b, p = got["bash"], got["python"]
    assert p[0] == b[0], f"exit: bash {b[0]} python {p[0]}\nbash err: {b[2]}\npy err: {p[2]}"
    assert p[1] == b[1], "stdout differs"
    assert p[2] == b[2], "stderr differs"
    assert p[3] == b[3], "written files differ"
    return b


# ── the fixture trees ───────────────────────────────────────────────────

def tree_empty(r: Rig) -> None:
    (r.root / "agents").mkdir(parents=True)


def tree_no_root(r: Rig) -> None:
    pass


def tree_flat(r: Rig) -> None:
    for name in ("alice", "Bob", "worker.SM-74", "my box", "zoë", "a+b", "x--y", "-dash",
                 "UPPER_case.9", "tab\there"):
        r.box(f"agents/{name}")
    (r.root / "agents" / ".notmuch").mkdir()
    (r.root / "agents" / "README.txt").write_text("not a box\n", encoding="utf-8", newline="")
    (r.root / "agents" / "only-dir").mkdir()
    (r.root / "agents" / "linked").symlink_to(r.root / "agents" / "alice")
    (r.root / "agents" / "dangling").symlink_to(r.root / "agents" / "nowhere")
    (r.root / "agents" / "!!!").mkdir()


def tree_nested(r: Rig) -> None:
    a = r.root / "agents"
    r.box("agents/flat")
    (a / "tm").mkdir(parents=True)
    (a / "tm" / ".tm-store").write_text("", encoding="utf-8", newline="")
    r.box("agents/tm/widget")
    (a / "tm" / "gadget").mkdir()
    (a / "tm" / ".hidden").mkdir()
    (a / "tm" / "Proj Two").mkdir()
    r.box("agents/bx")
    (a / "bx" / ".tm-store").write_text("", encoding="utf-8", newline="")
    (a / "bx" / "p1").mkdir()
    (a / "half").mkdir()
    (a / "half" / ".tm-store").write_text("", encoding="utf-8", newline="")
    (a / "half" / "new").mkdir()
    (a / "half" / "cur").mkdir()
    (a / "half" / "proj").mkdir()
    (a / "empty-store").mkdir()
    (a / "empty-store" / ".tm-store").write_text("", encoding="utf-8", newline="")
    (a / "marker-dir").mkdir()
    (a / "marker-dir" / ".tm-store").mkdir()
    (a / "marker-dir" / "child").mkdir()


def tree_stores(r: Rig) -> None:
    r.box("stores/new-name")
    r.box("agents/old-name")


def tree_old_agents(r: Rig) -> None:
    r.box("agents/old-name")


def tree_fleet(r: Rig) -> None:
    """Every row kind and every skip: the valias fixture."""
    tree_nested(r)
    for name in ("alice", "eve", "s1", "s2", "s3", "s4", "s5x", "s10", "S11", "s 12", "s13",
                 "gadget"):
        r.box(f"agents/{name}")
    (r.root / "agents" / "worker").mkdir()            # a dir, not a maildir: not a box
    r.session(40000, "s1", "alice")
    r.session(40001, "s2", "alice")
    r.session(40002, "s3", "worker")                  # role word: withheld
    r.session(40003, "s4", "Eve")                     # keyed as eve
    r.session(40004, "s5", "bob")                     # no box: skipped
    r.session(40005, "s6", "alice", ps_start=None)    # dead
    r.session(40006, "s7", "eve", ps_start=LATER)     # a reused pid
    r.session(40007, "s8", raw='{"pid": 40007, "sess')
    r.session(40008, "s9", raw="[1, 2]")
    r.session(40009, "s9b", raw="")
    r.session(40010, "s10")                           # no agent
    r.session(40011, "S11", "alice")
    r.session(40012, "s 12", "alice")
    r.session(40014, "s14", "worker")
    r.session(40015, "s15", "nobody")
    r.session(40016, "s16", "../alice")
    r.session(40017, "s17", ".alice")
    # plus addresses
    r.tools("sessions", "s1", {"address": "Widget+TM-123"})
    r.tools("sessions", "s2", {"address": "nope"})
    r.tools("sessions", "s4", "not json")
    r.tools("sessions", "s10", {"address": "  gadget+x "})
    r.tools("sessions", "S11", {"address": "a+b+c"})
    r.write(r.smhome / "sessions" / "s3" / "address", "worker+old\n")
    # seat maps (sessiontools layers), folded with mail.d
    r.tools("seats", "alice.dev", {"subscriptions": {
        "flat": True, "tm/widget": True, "bx": True, "nope": True, "x--y": True,
        "bad\u0001": True, "w+memory": True, "widget+TM-9": True, "f": False,
        "tm/nothere": True, "a/b/c": True, "sp ace": True, "Zoë": True, "s1": 1}})
    r.tools("seats", "alice.dev", {"subscriptions": {"gadget": True, "bx": False}},
            file="50-more.json")
    r.tools("seats", "bad seat.x", {"subscriptions": {"flat": True}})
    r.tools("seats", "plain", {"subscriptions": {"flat": True}})
    r.tools("seats", "broken.x", "{not json")
    r.tools("seats", "list.x", "[1]")
    # sessionmail's state leaves: agents' old folders
    ivan = r.smhome / "seats" / "ivan" / "subscriptions"
    for name, body in (("alice", ""), ("tm--widget", "x\n"), ("eve+x", ""),
                       ("q", "  query: tag:x\n"), ("-bad", ""), ("eve+Memory", ""),
                       ("tm--gadget", ""), ("nostore--p", ""), ("s 1", ""), ("gadget+t", "")):
        r.write(ivan / name, body)
    (ivan / "sub").mkdir()
    (ivan / "gone").symlink_to(ivan / "missing")
    r.write(r.smhome / "seats" / "ivan.x" / "subscriptions" / "alice", "")
    r.write(r.smhome / "seats" / "bad seat" / "subscriptions" / "alice", "")
    r.write(r.smhome / "seats" / "flatonly" / "subscriptions", "a file, not a folder")
    # session layers' subscriptions and old folders
    r.tools("sessions", "s1", {"address": "Widget+TM-123", "subscriptions": {"bx": True,
                                                                           "eve+t": True}})
    r.write(r.smhome / "sessions" / "s1" / "subscriptions" / "alice", "")
    r.tools("sessions", "s 12", {"subscriptions": {"flat": True}})
    # the static file
    r.write(r.root / ".postfix" / "valias.static",
            "# comment\nalice bob@x, carol\neve@testhost   frank\n"
            f"widget@{FQDN} gina\t,hank\n  # indented\n\nUpper@Elsewhere  Ivan\nnodest\n"
            "x@testhost.other.net y\ntrail # dest\r\nz z2")


def tree_many_skips(r: Rig) -> None:
    r.box("agents/alice")
    f = r.smhome / "seats" / "ivan" / "subscriptions"
    for i in range(14):
        r.write(f / f"-bad{i:02d}", "")


def tree_unicode(r: Rig) -> None:
    for name in ("İnfo", "KelvinK", "Ünïcode", "日本"):
        r.box(f"agents/{name}")
    r.box("agents/info")
    r.box("agents/s1")
    r.session(40000, "s1", "İnfo")
    r.session(40001, "s2", "KelvinK")
    r.box("agents/s2")
    r.write(r.root / ".postfix" / "valias.static", "İnfo Ünï\nKELVINK x\n")
    r.write(r.smhome / "seats" / "ivan" / "subscriptions" / "İnfo", "")


def tree_fold_order(r: Rig) -> None:
    """mail.d names whose order differs between C and a UTF-8 collation."""
    for name in ("a1", "a2", "s1"):
        r.box(f"agents/{name}")
    r.session(40000, "s1", "a1")
    r.tools("seats", "x.y", {"subscriptions": {"a1": True}})
    r.tools("seats", "x.y", {"subscriptions": {"a2": True}}, file="a-c.json")
    r.tools("seats", "x.y", {"subscriptions": {"a2": False, "a1": False}}, file="ab.json")
    r.tools("sessions", "s1", {"address": "a1+one"})
    r.tools("sessions", "s1", {"address": "a2+two"}, file="B.json")
    r.tools("sessions", "s1", {"address": "a1+three"}, file="a.json")


def tree_json_edges(r: Rig) -> None:
    """jq's parse and print rules: streams, BOMs, numbers, duplicate keys."""
    for name in ("a1", "a2", "a3", "s1", "40001", "5"):
        r.box(f"agents/{name}")
    r.session(40000, "s1", "a1", raw='{"pid": 40000, "sessionId": "s1", "agent": "a1", '
              f'"procStart": "{STARTED}"}}{{"pid": 40001, "sessionId": "s2"}}')
    r.session(40002, 5, "a1")                                   # a number as the sid
    r.session(40003, "s3", 7)                                   # a number as the agent
    r.session(40004, "s4", "a1", raw=json.dumps({"pid": "40004", "sessionId": "s4",
                                                 "agent": "a2", "procStart": STARTED}))
    r.session(40005, "s5", "a1", raw=json.dumps({"pid": 40005.0, "sessionId": "s5",
                                                 "agent": "a3", "procStart": STARTED}))
    r.session(40006, "s6", "a1", raw='﻿' + json.dumps({"pid": 40006, "sessionId": "s6",
                                                           "agent": "a3",
                                                           "procStart": STARTED}))
    r.session(40007, "s7", None, raw='{"pid": 40007, "sessionId": "s7", "sessionId": "s1", '
              f'"agent": "a2", "procStart": "{STARTED}"}}')
    r.session(40008, "s8", False)
    r.tools("seats", "a.b", '{"subscriptions": {"a1": true}} {"subscriptions": {"a2": true}}')
    r.tools("seats", "c.d", b'\xef\xbb\xbf{"subscriptions": {"a3": true}}')
    r.tools("seats", "e.f", '{"subscriptions": {"a1": true, "a1": false, "a2": true}}')
    r.tools("seats", "g.h", '{"subscriptions": {"\\ud800": true}}')
    r.tools("seats", "i.j", b'{"subscriptions": {"a\xff": true}}')
    r.tools("seats", "k.l", '{"subscriptions": {"a1": true}, "x": NaN}')
    r.tools("seats", "m.n", '{"subscriptions": null}')
    r.tools("seats", "o.p", '{"subscriptions": "a1"}')
    r.tools("seats", "q.r", '')


TREES = {
    "empty": tree_empty, "no-root": tree_no_root, "flat": tree_flat, "nested": tree_nested,
    "stores": tree_stores, "old-agents": tree_old_agents, "fleet": tree_fleet,
    "many-skips": tree_many_skips, "unicode": tree_unicode, "fold-order": tree_fold_order,
    "json-edges": tree_json_edges,
}

PRINT_MODES = {
    "print": ["--print"],
    "print-no-fqdn": ["--print", "--no-fqdn"],
    "print-valias": ["--print-valias"],
    "print-valias-no-fqdn": ["--print-valias", "--no-fqdn"],
}

LOCALES = ["C", "C.UTF-8", "en_GB.UTF-8"]


def _rig(tmp_path: Path, tree: str) -> Rig:
    r = Rig(tmp_path / "t")
    TREES[tree](r)
    return r


@pytest.mark.parametrize("mode", sorted(PRINT_MODES))
@pytest.mark.parametrize("tree", sorted(TREES))
def test_print_modes(gens, tmp_path, tree, mode):
    r = _rig(tmp_path, tree)
    assert_same(r.both(gens, ["--host", HOST, "--root", str(r.root), *PRINT_MODES[mode]]))


def _bash_for(loc: str) -> str | None:
    """A bash that can switch to LOC: the reference must really run in it.
    (On a Homebrew-on-Linux host the first bash on PATH has its own glibc
    and may know no locale beyond C.UTF-8; it then warns and runs in C.)"""
    seen = []
    for d in os.environ.get("PATH", "").split(os.pathsep) + ["/usr/bin", "/bin"]:
        b = os.path.join(d, "bash")
        if os.access(b, os.X_OK) and os.path.realpath(b) not in seen:
            seen.append(os.path.realpath(b))
            done = subprocess.run([b, "-c", ":"], env={"LC_ALL": loc, "PATH": "/usr/bin:/bin"},
                                  capture_output=True, text=True, check=False)
            if "setlocale" not in done.stderr:
                return b
    return None


@pytest.mark.parametrize("loc", LOCALES[1:])
@pytest.mark.parametrize("tree", ["unicode", "fold-order", "fleet", "flat"])
@pytest.mark.parametrize("mode", ["print", "print-valias"])
def test_print_modes_in_other_locales(gens, tmp_path, tree, mode, loc):
    bash = _bash_for(loc)
    if bash is None:
        pytest.skip(f"no bash on this host can set {loc}")
    r = _rig(tmp_path, tree)
    got = r.both(gens, ["--host", HOST, "--root", str(r.root), *PRINT_MODES[mode]],
                 env_over={"LC_ALL": loc}, bash=bash)
    # The bash's own child `magicdns-suffix` runs by `#!/usr/bin/env bash`,
    # the first bash on PATH, which may warn that it cannot set LOC. That is
    # the host's toolchain, not the generator; the port runs no child bash.
    b = got["bash"]
    got["bash"] = (b[0], b[1], "".join(line for line in b[2].splitlines(keepends=True)
                                       if "warning: setlocale" not in line), b[3])
    assert_same(got)


def test_the_fold_order_fixture_sees_a_collation_unlike_c():
    """The control for the en_GB runs: their mail.d names sort differently
    there than in C, so equality above tested the collation."""
    bash = _bash_for("en_GB.UTF-8")
    if bash is None:
        pytest.skip("no bash on this host can set en_GB.UTF-8")
    names = "B.json a.json a-c.json ab.json"
    out = {loc: subprocess.run([bash, "-c", f"printf '%s\\n' {names} | sort"],
                               env={"LC_ALL": loc, "PATH": "/usr/bin:/bin"},
                               capture_output=True, text=True, check=True).stdout
           for loc in ("C", "en_GB.UTF-8")}
    assert out["C"] != out["en_GB.UTF-8"]


def test_the_fleet_fixture_exercises_every_row_kind(gens, tmp_path):
    """The control: the fleet's alias map carries seat, plus, subscription
    and static rows, and its stderr every skip list, so equality above means
    something."""
    r = _rig(tmp_path, "fleet")
    rc, out, err, _ = assert_same(r.both(gens, ["--host", HOST, "--root", str(r.root),
                                                "--print-valias"]))
    assert rc == 0, err
    for needle in (f"alice@{HOST}\talice@{HOST}, s11@{HOST}, s12@{HOST}, s1@{HOST}, s2@{HOST}",
                   f"widget+tm-123@{HOST}\twidget@{HOST}, s1@{HOST}",
                   f"bx@{HOST}\tbx@{HOST}, s1@{HOST}", f"eve@{HOST}\teve@{HOST}, s4@{HOST}, frank",
                   f"widget@{HOST}\twidget@{HOST}, alice.dev@{HOST}, ivan@{HOST}, gina, hank"):
        assert needle in out, needle
    for needle in ("withheld", "plus_rows refused", "could not be read twice",
                   "old address file", "subscriptions: skipped", "and more"):
        assert needle in err, needle


# ── live-session edges ────────────────────────────────────────────────────

def _live(r: Rig) -> None:
    r.box("agents/alice")
    r.box("agents/s1")
    r.session(40000, "s1", "alice")


LIVE_CASES = {
    "no-sidecar-dir": ({"SESSION_SIDECAR_DIR": "/nonexistent/sidecars"}, None),
    "ps-fails": ({"FAKE_PS_EXIT": "1"}, None),
    "ps-silent": ({}, lambda r: r.ps_table.write_text("", encoding="utf-8", newline="")),
    "ps-garbage": ({}, lambda r: r.ps_table.write_text("pid start\n  x\n40000\n", encoding="utf-8", newline="")),
    "self-live": ({"CLAUDE_CODE_SESSION_ID": "s1"}, None),
    "self-gone": ({"CLAUDE_CODE_SESSION_ID": "s-gone"}, None),
    "numeric-start": ({}, lambda r: r.session(40001, "s2", "alice", start=12345)),
    "start-true": ({}, lambda r: r.session(40001, "s2", "alice", start=True)),
    "start-big-number": ({}, lambda r: r.session(40001, "s2", "alice", start=1.5e300)),
    "start-long-array": ({}, lambda r: r.session(40001, "s2", "alice", start=["b" * 40])),
    "start-utf8-object": ({}, lambda r: r.session(40001, "s2", "alice",
                                                  start={"k": "aé" * 20})),
    "start-after-good": ({}, lambda r: (r.session(40001, "s2", "alice"),
                                        r.session(40002, "s3", "alice", start=[]))),
    "ticks-long-newline": ({}, lambda r: r.session(40001, "s2", "alice", start="9" * 20 + "\n")),
    "ticks-newline": ({}, lambda r: r.session(40001, "s2", "alice", start="123\n")),
    "ticks-long": ({}, lambda r: r.session(40001, "s2", "alice", start="9" * 21)),
    "ctime-padded": ({}, lambda r: r.session(40001, "s1b", "alice", start="Sun Jun  9 01:02:03 2030",
                                             ps_start="Sun Jun  9 01:02:03 2030")),
    "ctime-lenient": ({}, lambda r: r.session(40001, "s1b", "alice", start="sunday JUNE 9 1:2:3 2030 z",
                                              ps_start="Sun Jun 09 01:02:03 2030")),
    "ctime-overflow": ({}, lambda r: r.session(40001, "s1b", "alice", start="Sun Jun 31 12:00:00 2030",
                                               ps_start="Tue Jul 01 12:00:00 2030")),
    "ctime-bad": ({}, lambda r: r.session(40001, "s1b", "alice", start="Sun Jun 09 24:00:00 2030")),
    "sidecar-dir-empty": ({}, lambda r: [p.unlink() for p in r.sidecars.iterdir()]),
}


@pytest.mark.parametrize("mode", ["print-valias", "write"])
@pytest.mark.parametrize("case", sorted(LIVE_CASES))
def test_live_session_edges(gens, tmp_path, case, mode):
    r = Rig(tmp_path / "t")
    _live(r)
    over, more = LIVE_CASES[case]
    if more:
        more(r)
    args = ["--print-valias"] if mode == "print-valias" else [
        "--no-postmap", "--out", str(r.maps / "vmailbox")]
    assert_same(r.both(gens, ["--host", HOST, "--root", str(r.root), *args], env_over=over))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="clock-tick procStart is Linux's")
def test_a_clock_tick_procstart_is_read_alike(gens, tmp_path):
    """Linux writes procStart as ticks since boot: btime + ticks // HZ."""
    btime = int(next(line.split()[1] for line in open("/proc/stat", encoding="utf-8") if line.startswith("btime")))
    hz = os.sysconf("SC_CLK_TCK")
    r = Rig(tmp_path / "t")
    _live(r)
    epoch = 1907236800                                  # STARTED
    for pid, ticks in ((40001, (epoch - btime) * hz), (40002, (epoch - btime + 3) * hz)):
        r.box(f"agents/t{pid}")
        r.session(pid, f"t{pid}", "alice", start=str(ticks))
    rc, out, err, _ = assert_same(r.both(gens, ["--host", HOST, "--root", str(r.root),
                                                "--print-valias"]))
    assert "t40001@" in out and "t40002@" not in out, out


# ── writing runs ──────────────────────────────────────────────────────────

WRITE_MODES = {
    "both": ["--no-postmap"],
    "both-postmap": [],
    "valias-only": ["--no-postmap", "--valias-only"],
    "no-valias": ["--no-postmap", "--no-valias"],
    "no-valias-postmap": ["--no-valias"],
    "static-named": ["--no-postmap", "--valias-static", "STATIC"],
    "static-missing": ["--no-postmap", "--valias-static", "MISSING"],
}


@pytest.mark.parametrize("mode", sorted(WRITE_MODES))
@pytest.mark.parametrize("tree", ["empty", "nested", "fleet", "no-root", "unicode"])
def test_writing_runs(gens, tmp_path, tree, mode):
    r = _rig(tmp_path, tree)
    args = [a.replace("STATIC", str(r.root / ".postfix" / "valias.static"))
             .replace("MISSING", str(tmp_path / "missing-static")) for a in WRITE_MODES[mode]]
    got = r.both(gens, ["--host", HOST, "--root", str(r.root), "--out",
                        str(r.maps / "vmailbox"), *args])
    rc, out, err, snaps = assert_same(got)
    assert snaps[-1], "the map dir was written"


def test_a_writing_run_into_an_existing_map_dir_replaces_both_maps(gens, tmp_path):
    r = _rig(tmp_path, "fleet")
    r.write(r.maps / "vmailbox", "old\n")
    r.write(r.maps / "valias", "old\n")
    assert_same(r.both(gens, ["--host", HOST, "--root", str(r.root), "--out",
                              str(r.maps / "vmailbox")]))


def test_a_failing_postmap_stops_the_run_with_its_code(gens, tmp_path):
    r = _rig(tmp_path, "nested")
    (r.bin / "postmap").write_text("#!/bin/sh\necho 'postmap: fatal: no' >&2\nexit 7\n", encoding="utf-8", newline="")
    assert_same(r.both(gens, ["--host", HOST, "--root", str(r.root), "--out",
                              str(r.maps / "vmailbox")]))


def test_a_postmap_that_makes_no_db_stops_at_the_chmod(gens, tmp_path):
    r = _rig(tmp_path, "nested")
    (r.bin / "postmap").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8", newline="")
    got = r.both(gens, ["--host", HOST, "--root", str(r.root), "--out", str(r.maps / "vmailbox"),
                        "--no-valias"])
    # chmod's own words differ by platform; the code and the files must not.
    b, p = got["bash"], got["python"]
    assert (p[0], p[1], p[3]) == (b[0], b[1], b[3]) and b[0] == 1
    assert p[2].startswith("chmod: cannot access") and b[2].startswith("chmod: cannot access")


def test_no_postmap_on_path_dies_before_the_map(gens, tmp_path):
    r = _rig(tmp_path, "nested")
    (r.bin / "postmap").unlink()
    path = os.pathsep.join([str(r.bin), str(Path(shutil.which("jq")).parent), "/usr/bin", "/bin"])
    if shutil.which("postmap", path=path):
        pytest.skip("this host has a postmap on its system PATH")
    assert_same(r.both(gens, ["--host", HOST, "--root", str(r.root), "--out",
                              str(r.maps / "vmailbox")], env_over={"PATH": path}))


@pytest.mark.skipif(MODES_NOT_ENFORCED, reason="root can make any dir")
def test_a_map_dir_that_cannot_be_made(gens, tmp_path):
    r = _rig(tmp_path, "nested")
    locked = r.tmp / "locked"
    locked.mkdir()
    locked.chmod(0o555)
    try:
        for name in ("maps", "a b'c$"):
            assert_same(r.both(gens, ["--host", HOST, "--root", str(r.root), "--out",
                                      str(locked / name / "vmailbox"), "--no-valias"]))
    finally:
        locked.chmod(0o755)


# ── the live-tree guard ───────────────────────────────────────────────────

FAKE_POSTCONF = """#!/bin/sh
case "$2" in
  virtual_mailbox_base) [ -n "$PC_BASE" ] && echo "$PC_BASE" ;;
  virtual_mailbox_maps) echo "hash:$PC_MAPS/vmailbox" ;;
  virtual_alias_maps) echo "hash:$PC_MAPS/valias, regexp:/etc/x" ;;
esac
"""


@pytest.mark.parametrize("case", ["no-postconf", "pinned-default", "postfix-reads-sandbox",
                                  "postfix-serves-root", "base-silent", "base-unresolved",
                                  "scratch-out"])
def test_the_live_tree_guard(gens, tmp_path, case):
    r = _rig(tmp_path, "nested")
    pc = r.write(r.bin / "fake-postconf", FAKE_POSTCONF)
    pc.chmod(0o755)
    r.maps.mkdir()
    over = {"SESSIONMAIL_POSTCONF": str(pc), "PC_MAPS": str(r.maps), "PC_BASE": "/elsewhere"}
    args = ["--host", HOST, "--root", str(r.root), "--no-postmap", "--no-valias",
            "--out", str(r.maps / "vmailbox")]
    if case == "no-postconf":
        over = {"SESSIONMAIL_POSTCONF": str(tmp_path / "none")}
        args = args[:-2]
    elif case == "pinned-default":
        args = args[:-2]
    elif case == "postfix-reads-sandbox":
        (tmp_path / "served").mkdir()
        over["PC_BASE"] = str(tmp_path / "served")
    elif case == "postfix-serves-root":
        over["PC_BASE"] = str(r.root)
    elif case == "base-silent":
        over["PC_BASE"] = ""
    elif case == "base-unresolved":
        over["PC_BASE"] = str(tmp_path / "missing-base")
    elif case == "scratch-out":
        args[-1] = str(tmp_path / "scratch" / "vmailbox")
    rc, out, err, _ = assert_same(r.both(gens, args, env_over=over))
    if case in ("no-postconf", "pinned-default", "postfix-reads-sandbox"):
        assert rc == 5, err


# ── arguments, codecs and the small modes ────────────────────────────────

ARG_CASES = {
    "capabilities": ["--capabilities"],
    "capabilities-then-junk": ["--capabilities", "--bogus"],
    "junk-then-capabilities": ["--bogus", "--capabilities"],
    "help": ["--help"],
    "h": ["-h"],
    "unknown": ["--nope"],
    "host-no-value": ["--host"],
    "root-no-value": ["--root"],
    "out-no-value": ["--out"],
    "static-no-value": ["--valias-static"],
    "plus-rows-short": ["--plus-rows", "a+b"],
    "sub-box-short": ["--subscription-box"],
    "state-leaf-short": ["--state-leaf"],
    "state-leaf-bad": ["--state-leaf", "imap"],
    "state-leaf-seats": ["--state-leaf", "seats"],
    "state-leaf-sessions": ["--state-leaf", "sessions"],
    "tools-leaf-short": ["--tools-leaf"],
    "tools-leaf-bad": ["--tools-leaf", "x"],
    "tools-leaf-seats": ["--tools-leaf", "seats"],
    "tools-leaf-sessions": ["--tools-leaf", "sessions"],
    "valias-only-no-valias": ["--valias-only", "--no-valias"],
    "no-fqdn-writing": ["--no-fqdn", "--no-postmap"],
    "no-fqdn-capabilities": ["--no-fqdn", "--capabilities"],
}


@pytest.mark.parametrize("case", sorted(ARG_CASES))
def test_arguments(gens, tmp_path, case):
    r = _rig(tmp_path, "empty")
    assert_same(r.both(gens, ARG_CASES[case]))


PLUS_TABLE = ["sessionmail+sm-122.foreman", "A+B", "a+b+c", "+a", "a+", "a", "", "a b+c",
              "é+x", "a+b\n", "a+b\n\n", "a.b+c.d.e", "UPPER+Case", "a+b\t", "a_b-c+d_e"]
SID_TABLE = ["s1", "S1", ".s", "", "s/1", "a-b_c.d", "s 1"]


@pytest.mark.parametrize("fqdn", [True, False])
@pytest.mark.parametrize("sid", SID_TABLE)
@pytest.mark.parametrize("address", PLUS_TABLE)
def test_plus_rows(gens, tmp_path, address, sid, fqdn):
    r = _rig(tmp_path, "empty")
    assert_same(r.both(gens, ["--host", HOST, "--plus-rows", address, sid,
                              *([] if fqdn else ["--no-fqdn"])]))


SUB_TABLE = ["atomnote", "work--demo", "a--b--c", "", "a b", "a\tb", "a\nb", "é", ".x", "x--.y",
             "-x", "x-", "x---y", "x----y", "--x", "x--", "Widget+TM-1", "a/b", "~", "a\x7fb"]


@pytest.mark.parametrize("stored", SUB_TABLE)
def test_subscription_box(gens, tmp_path, stored):
    r = _rig(tmp_path, "empty")
    assert_same(r.both(gens, ["--subscription-box", stored]))


@pytest.mark.parametrize("layout", ["fresh", "old", "new", "stranded", "linked", "override",
                                    "override-empty", "sessions-dir", "sessions-dir-tilde",
                                    "verb-answers", "verb-foreign", "verb-relative",
                                    "verb-not-json", "verb-array", "verb-stream"])
@pytest.mark.parametrize("flag", ["--state-leaf", "--tools-leaf"])
@pytest.mark.parametrize("leaf", ["seats", "sessions"])
def test_leaves(gens, tmp_path, layout, flag, leaf):
    r = _rig(tmp_path, "empty")
    h = r.home
    over: dict[str, str | None] = {"SESSIONMAIL_HOME": None}
    answer = None
    if layout == "old":
        (h / ".sessionmail" / leaf).mkdir(parents=True)
        (h / ".session" / leaf).mkdir(parents=True)
    elif layout == "new":
        (h / ".sessionkit" / "mail" / "state" / leaf).mkdir(parents=True)
        (h / ".sessionkit" / "tools" / "state" / leaf).mkdir(parents=True)
    elif layout == "stranded":
        for base in (".sessionmail", ".sessionkit/mail/state", ".session", ".sessionkit/tools/state"):
            (h / base / leaf).mkdir(parents=True)
    elif layout == "linked":
        (h / ".sessionkit" / "mail" / "state" / leaf).mkdir(parents=True)
        (h / ".sessionmail").mkdir()
        (h / ".sessionmail" / leaf).symlink_to(h / ".sessionkit" / "mail" / "state" / leaf)
        (h / ".sessionkit" / "tools" / "state").mkdir(parents=True)
        (h / ".session").symlink_to(h / ".sessionkit" / "tools" / "state")
    elif layout == "override":
        over["SESSIONMAIL_HOME"] = str(tmp_path / "smh")
    elif layout == "override-empty":
        over["SESSIONMAIL_HOME"] = ""
    elif layout == "sessions-dir":
        over["SESSIONS_DIR"] = str(tmp_path / "sd")
    elif layout == "sessions-dir-tilde":
        over["SESSIONS_DIR"] = "~/sd"
    elif layout == "verb-answers":
        answer = json.dumps({leaf: {"path": "/t/state/" + leaf, "source": "new"}})
    elif layout == "verb-foreign":
        answer = json.dumps({leaf: {"path": "/t/x", "source": "guess"}})
    elif layout == "verb-relative":
        answer = json.dumps({leaf: {"path": "t/x", "source": "old"}})
    elif layout == "verb-not-json":
        answer = "unknown verb"
    elif layout == "verb-array":
        answer = "[1]"
    elif layout == "verb-stream":
        answer = (json.dumps({leaf: {"path": "/a", "source": "new"}}) + "\n"
                  + json.dumps({leaf: {"path": "/b", "source": "override"}}))
    if answer is not None:
        r.write(tmp_path / "answer.json", answer)
        over["FAKE_SESSION_JSON"] = str(tmp_path / "answer.json")
    assert_same(r.both(gens, [flag, leaf], env_over=over))


# ── the MagicDNS suffix ───────────────────────────────────────────────────

def _tailscale(r: Rig, body: str) -> None:
    t = r.write(r.bin / "tailscale", "#!/bin/sh\n" + body)
    t.chmod(0o755)


SUFFIX_CASES = {
    "set": ({"MAGICDNS_SUFFIX": "Example.TS.net."}, None),
    "set-bad": ({"MAGICDNS_SUFFIX": "bad suffix!"}, None),
    "set-blank": ({"MAGICDNS_SUFFIX": "  "}, None),
    "unset-none": ({"MAGICDNS_SUFFIX": None}, None),
    "tailscale": ({"MAGICDNS_SUFFIX": None},
                  "printf '{\\n  \"MagicDNSSuffix\": \"Tail.Example.\"\\n}\\n'\n"),
    "tailscale-empty": ({"MAGICDNS_SUFFIX": None}, "printf '{\"MagicDNSSuffix\": \"\"}'\n"),
    "tailscale-bad": ({"MAGICDNS_SUFFIX": None}, "printf '{\"MagicDNSSuffix\": \"a b\"}'\n"),
    "tailscale-fails": ({"MAGICDNS_SUFFIX": None}, "exit 3\n"),
    "tailscale-slow": ({"MAGICDNS_SUFFIX": None, "MAGICDNS_TAILSCALE_TIMEOUT": "1"},
                       "sleep 5\n"),
    "timeout-bad": ({"MAGICDNS_SUFFIX": None, "MAGICDNS_TAILSCALE_TIMEOUT": "1.2.3"}, None),
    "bundle": ({"MAGICDNS_SUFFIX": None, "MAGICDNS_TAILSCALE_BUNDLE": "BUNDLE"}, None),
    "bundle-missing": ({"MAGICDNS_SUFFIX": None, "MAGICDNS_TAILSCALE_BUNDLE": "/no/bundle"},
                       None),
}


@pytest.mark.parametrize("args", [["--print"], ["--print-valias"], ["--plus-rows", "a+b", "s"],
                                  ["--print", "--no-fqdn"], ["--subscription-box", "x"]],
                         ids=["print", "print-valias", "plus-rows", "no-fqdn", "sub-box"])
@pytest.mark.parametrize("case", sorted(SUFFIX_CASES))
def test_the_suffix(gens, tmp_path, case, args):
    r = _rig(tmp_path, "nested")
    over, body = SUFFIX_CASES[case]
    over = dict(over)
    if body:
        _tailscale(r, body)
    if over.get("MAGICDNS_TAILSCALE_BUNDLE") == "BUNDLE":
        b = r.write(tmp_path / "Tailscale", "#!/bin/sh\nprintf '{\"MagicDNSSuffix\":\"b.net\"}'\n")
        b.chmod(0o755)
        over["MAGICDNS_TAILSCALE_BUNDLE"] = str(b)
    assert_same(r.both(gens, ["--host", HOST, "--root", str(r.root), *args], env_over=over))


# ── the mail root and the host ────────────────────────────────────────────

@pytest.mark.parametrize("case", ["sessionmail-root", "tilde", "tilde-slash", "message",
                                  "message-fails", "default", "mail-root-retired"])
def test_the_mail_root(gens, tmp_path, case):
    r = _rig(tmp_path, "nested")
    over: dict[str, str | None] = {}
    if case == "sessionmail-root":
        over["SESSIONMAIL_ROOT"] = str(r.root)
    elif case == "tilde":
        over["SESSIONMAIL_ROOT"] = "~"
        r.box("home/agents/at-home")
        shutil.copytree(r.root / "agents", r.home / "agents", dirs_exist_ok=True)
    elif case == "tilde-slash":
        over["SESSIONMAIL_ROOT"] = "~/mailroot"
        shutil.copytree(r.root, r.home / "mailroot")
    elif case in ("message", "message-fails"):
        m = r.write(r.bin / "message", f"#!/bin/sh\necho '{r.root}'\n"
                    + ("exit 1\n" if case == "message-fails" else ""))
        m.chmod(0o755)
    elif case == "default":
        shutil.copytree(r.root, r.home / ".sessionkit" / "mail")
    elif case == "mail-root-retired":
        over["MAIL_ROOT"] = str(r.root)
    if case not in ("message", "message-fails"):
        nomsg = r.write(r.bin / "message", "#!/bin/sh\nexit 1\n")
        nomsg.chmod(0o755)
    assert_same(r.both(gens, ["--host", HOST, "--print"], env_over=over))


def test_the_host_defaults_to_the_short_hostname(gens, tmp_path):
    r = _rig(tmp_path, "nested")
    assert_same(r.both(gens, ["--root", str(r.root), "--print"]))
    assert_same(r.both(gens, ["--root", str(r.root), "--print", "--host", ""]))


@pytest.mark.parametrize("host", ["Mixed", "a\\tb", "x.y", "h\\101", "back\\q"])
def test_an_odd_host_is_keyed_alike(gens, tmp_path, host):
    """awk reads `-v host=...` with its escapes processed; so does the port."""
    r = _rig(tmp_path, "fleet")
    for mode in (["--print"], ["--print-valias"]):
        got = r.both(gens, ["--host", host, "--root", str(r.root), *mode])
        b, p = got["bash"], got["python"]
        assert (p[0], p[1]) == (b[0], b[1])
        # gawk warns about an unknown escape (`\\q`) once per awk it runs;
        # the port does not repeat the warning.
        assert p[2] == "".join(line for line in b[2].splitlines(keepends=True)
                               if "escape sequence" not in line)


# ── the coalescing protocol, half by half ─────────────────────────────────

def _learn_key(gen: Path, r: Rig, env: dict[str, str], args: list[str]) -> str:
    """The request key GEN files for ARGS: hold the lock, start it, read its
    request's name, answer it, and let it go."""
    import time
    lock = r.maps / ".vmailbox-gen.lock"
    lock.mkdir(parents=True)
    proc = subprocess.Popen([str(gen), *args], env={**env, "CLAUDE_CODE_SESSION_ID": "s-learn"},
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    req = r.maps / ".vmailbox-gen.req"
    deadline = time.monotonic() + 20
    while not (req.is_dir() and any(req.iterdir())):
        assert time.monotonic() < deadline, "the run filed no request"
        time.sleep(0.02)
    name = next(req.iterdir()).name
    (r.maps / ".vmailbox-gen.done" / name).write_text("0 learned\n", encoding="utf-8", newline="")
    assert proc.wait(timeout=20) == 0
    lock.rmdir()
    return name.split(".", 1)[0]


@pytest.mark.parametrize("valias_state", ["live", "refused"])
@pytest.mark.parametrize("own", ["none", "s1", "s-gone"])
def test_a_holder_answers_the_requests_it_listed_alike(gens, tmp_path, own, valias_state):
    """Requests filed before the holder's listing (made here as files, the
    way waiters file them) are answered with the same codes and lines."""
    answers = {}
    for impl in ("bash", "python"):
        r = Rig(tmp_path / impl)
        _live(r)
        env = dict(r.env)
        if valias_state == "refused":
            env["FAKE_PS_EXIT"] = "1"
        args = ["--host", HOST, "--root", str(r.root), "--out", str(r.maps / "vmailbox"),
                "--no-postmap"]
        key = _learn_key(gens[impl], r, env, args)
        req = r.maps / ".vmailbox-gen.req"
        for i, (maps, sid) in enumerate([("ma", "s1"), ("a", "s-ghost"), ("m", "-"), ("a", "-"),
                                         ("ma", "s.dotted"), ("m", "s1")]):
            (req / f"{key}.{maps}.{sid}.{900 + i}.{i}").write_text("", encoding="utf-8", newline="")
        (req / "0-0.ma.-.999.9").write_text("", encoding="utf-8", newline="")              # another key: not served
        if own != "none":
            env["CLAUDE_CODE_SESSION_ID"] = own
        done = subprocess.run([str(gens[impl]), *args], env=env, capture_output=True, text=True,
                              check=False, timeout=60)
        def norm(text: str) -> str:
            return re.sub(r"run \d+", "run PID", text).replace(str(r.tmp), "TMP")
        result = {p.name.replace(key, "KEY"): norm(p.read_text(encoding="utf-8"))
                  for p in (r.maps / ".vmailbox-gen.done").iterdir()}
        left = sorted(p.name.replace(key, "KEY") for p in req.iterdir())
        out = norm(done.stdout)
        answers[impl] = (done.returncode, out, done.stderr.replace(str(r.tmp), "TMP"),
                         result, left)
    assert answers["python"] == answers["bash"]
    assert answers["bash"][3], "the holder answered nothing: the fixture is wrong"


@pytest.mark.parametrize("answer", ["0 run 7 wrote it", "3 ⚠ valias NOT regenerated", "garbage",
                                    "", "300 big", "0", "5 multi word reason"])
def test_a_waiter_reads_its_answer_alike(gens, tmp_path, answer):
    import time
    got = {}
    for impl in ("bash", "python"):
        r = Rig(tmp_path / impl)
        _live(r)
        lock = r.maps / ".vmailbox-gen.lock"
        lock.mkdir(parents=True)
        proc = subprocess.Popen([str(gens[impl]), "--host", HOST, "--root", str(r.root),
                                 "--out", str(r.maps / "vmailbox"), "--no-postmap"],
                                env={**r.env, "CLAUDE_CODE_SESSION_ID": "s1"},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        req = r.maps / ".vmailbox-gen.req"
        deadline = time.monotonic() + 20
        while not (req.is_dir() and any(req.iterdir())):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        name = next(req.iterdir()).name
        (r.maps / ".vmailbox-gen.done" / name).write_text(answer + "\n", encoding="utf-8", newline="")
        out, err = proc.communicate(timeout=20)
        got[impl] = (proc.returncode, out, err, sorted(p.name for p in req.iterdir()),
                     lock.is_dir())
    assert got["python"] == got["bash"]


def test_a_waiter_whose_lock_is_never_freed_gives_up_alike(gens, tmp_path):
    got = {}
    for impl in ("bash", "python"):
        r = Rig(tmp_path / impl)
        _live(r)
        (r.maps / ".vmailbox-gen.lock").mkdir(parents=True)
        done = subprocess.run([str(gens[impl]), "--host", HOST, "--root", str(r.root),
                               "--out", str(r.maps / "vmailbox"), "--no-postmap"],
                              env=r.env, capture_output=True, text=True, timeout=60)
        got[impl] = (done.returncode, done.stdout, done.stderr.replace(str(r.tmp), "TMP"),
                     _snapshot(r.maps))
    assert got["python"] == got["bash"]
    assert got["bash"][0] == 2


# ── the drop, end to end ──────────────────────────────────────────────────

def _path_without_bash(tmp: Path) -> str:
    farm = tmp / "path-without-bash"
    farm.mkdir()
    for d in os.environ.get("PATH", "/usr/bin:/bin").split(os.pathsep):
        if not d or not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            if name == "bash" or (farm / name).exists() or (farm / name).is_symlink():
                continue
            src = os.path.join(d, name)
            if os.path.isfile(src) and os.access(src, os.X_OK):
                (farm / name).symlink_to(src)
    return str(farm)


@pytest.mark.parametrize("which", ["mailbox", "alias"])
def test_the_drop_reads_the_same_maps_through_the_port(tmp_path, which, monkeypatch):
    """`message send`'s drop finds the packaged generator; on a PATH with no
    bash it runs the port. The maps it reads are the bash's, row for row."""
    from sessionmail import _drop, _generator
    r = _rig(tmp_path, "fleet")
    env = {**r.env, "SESSIONMAIL_ROOT": str(r.root), "SESSIONMAIL_HOST": HOST,
           _generator.VAR: str(_generator.PACKAGED)}
    with_bash = _drop.print_map(env, which)
    nobash = {**env, "PATH": f"{r.bin}:{_path_without_bash(tmp_path)}"}
    assert shutil.which("bash", path=nobash["PATH"]) is None
    monkeypatch.setattr(_generator, "BASH_FALLBACK", str(tmp_path / "no-bash"))
    assert _generator.argv(str(_generator.PACKAGED), [], nobash)[:3] == _generator.PORT
    assert _drop.print_map(nobash, which) == with_bash
    assert with_bash.strip(), "the fixture gave the drop no rows"


# ── jq's words, where the port speaks them itself ─────────────────────────

JQ_VALUES = ['12345', 'true', '[]', '{}', '[1,2]', '1.5e300', '-0.0', '1E2', '9' * 60,
             '["' + 'b' * 25 + '"]', '["' + 'b' * 26 + '"]', '["' + 'é' * 20 + '"]',
             '["a' + 'é' * 20 + '"]', '{"k":"' + '😀' * 10 + '"}', '[[[[[[[[[[[[[[1]]]]]]]]]]]]]]',
             '{"a":{"b":{"c":"' + 'x' * 30 + '"}}}', '["\\u0001\\u007f\\u2028"]']


@pytest.mark.parametrize("raw", JQ_VALUES)
def test_a_non_string_procstart_is_named_in_jqs_words(raw):
    """The live-session jq stops on a procStart that is not a string, and
    its message reaches stderr; the port prints the same line."""
    from sessionmail import _vmailbox_gen as gen
    done = subprocess.run(["jq", "-s", ".[] | test(\"a\")"], input=raw + "\n", text=True,
                          capture_output=True, check=False)
    v = gen._jq_values(raw.encode())[0]
    with pytest.raises(gen._JqError) as e:
        gen._claimed(v, "1", "100")
    assert done.stderr == f"jq: error (at <stdin>:1): {e.value}\n"


def test_home_unset_stops_both_with_exit_1(gens, tmp_path):
    """bash dies on `set -u` (its words name a line number); the port says
    the same in its own words. Code, stdout and files are held equal."""
    r = _rig(tmp_path, "nested")
    got = r.both(gens, ["--host", HOST, "--root", str(r.root), "--print"],
                 env_over={"HOME": None})
    b, p = got["bash"], got["python"]
    assert (p[0], p[1], p[3]) == (b[0], b[1], b[3]) and b[0] == 1
    assert "HOME" in b[2] and "HOME" in p[2]

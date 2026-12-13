"""The bash glue of the MHS oracle and its Python port (`mhs/bashless.py`)
answer alike: same stdout, same stderr, same exit code, over many cases.

The bash files are the reference and stay shipped:

  session-mail-verify   <->  `bashless.py verify`
  mail-box.lib.sh       <->  `bashless.py mail-box`
  mail-ext.lib.sh       <->  `bashless.py mail-ext`  (`version`, `classify`)
  session-mail-ls|tree|cat   (each is `exec python mhs-thread VERB "$@"`)
                        <->  `mhs-thread VERB`, which is all they run

Each case runs the reference and then the port in ONE environment and compares
everything they printed. The roots are built here, in temp dirs; nothing reads
a real mail root. Where the answer depends on the caller's collation (a glob's
order) both run under the C locale and under a UTF-8 one.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent.parent.parent / "src" / "sessionmail" / "mhs"
BASHLESS = HERE / "bashless.py"
PORT_BOX = [sys.executable, "-I", str(BASHLESS), "mail-box"]
PORT_EXT = [sys.executable, "-I", str(BASHLESS), "mail-ext"]
PORT_VERIFY = [sys.executable, "-I", str(BASHLESS), "verify"]

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="the reference is bash")

UUID = "0123abcd-1234-5678-9abc-def012345678"
LOCALES = ["C", "en_GB.utf8"]


def run(cmd, env, *, stdin=b"", cwd=None):
    done = subprocess.run(cmd, capture_output=True, env=env, input=stdin, cwd=cwd, check=False,
                          timeout=120)
    dec = lambda b: b.decode("utf-8", "surrogateescape")     # noqa: E731
    return dec(done.stdout), dec(done.stderr), done.returncode


def base_env(tmp_path: Path, locale_name: str = "C", **extra: str) -> dict[str, str]:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path / "home"), "LC_ALL": locale_name,
           "SESSIONMAIL_PYTHON": sys.executable}
    env.update(extra)
    return env


# ── mail-box ──────────────────────────────────────────────────────────────

def tree(root: Path, spec: str) -> Path:
    """Build ROOT from SPEC: a line `d path` makes a directory, `f path` a file,
    `l path -> target` a symlink; paths are under ROOT."""
    root.mkdir(parents=True, exist_ok=True)
    for line in spec.strip().splitlines():
        kind, _, rest = line.strip().partition(" ")
        if kind == "d":
            (root / rest).mkdir(parents=True, exist_ok=True)
        elif kind == "f":
            (root / rest).parent.mkdir(parents=True, exist_ok=True)
            (root / rest).write_text("", encoding="utf-8")
        elif kind == "l":
            name, _, target = rest.partition(" -> ")
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).symlink_to(target)
        else:
            raise AssertionError(line)
    return root


MAILDIR = lambda name: f"d {name}/new\nd {name}/cur\nd {name}/tmp"      # noqa: E731
STORE = lambda name: f"f {name}/.tm-store"                               # noqa: E731

LAYOUTS = {
    "empty": "",
    "flat": MAILDIR("alice"),
    "flat-half": "d bob/new",
    "flat-no-maildir": "d carol",
    "flat-upper": MAILDIR("Dave") + "\n" + MAILDIR("ZED"),
    "flat-upper-and-lower": MAILDIR("Eve") + "\n" + MAILDIR("eve"),
    "store": STORE("st") + "\n" + MAILDIR("st/proj"),
    "store-plain-dir": STORE("st") + "\nd st/proj",
    "store-unmarked": MAILDIR("st/proj"),
    "store-and-flat": STORE("st") + "\n" + MAILDIR("st/alice") + "\n" + MAILDIR("alice"),
    "store-and-flat-bare": STORE("st") + "\nd st/alice\nd alice",
    "two-stores": (STORE("s1") + "\n" + STORE("s2") + "\n" + MAILDIR("s1/p") + "\n"
                   + MAILDIR("s2/p")),
    "three-boxes": (STORE("s1") + "\n" + STORE("s2") + "\n" + MAILDIR("s1/p") + "\n"
                    + MAILDIR("s2/p") + "\n" + MAILDIR("p")),
    "stores-sort-after": STORE("zz") + "\n" + MAILDIR("zz/proj") + "\n" + MAILDIR("proj"),
    "hidden-store": STORE(".hid") + "\n" + MAILDIR(".hid/proj"),
    "uuid": MAILDIR(UUID),
    "uuid-upper": MAILDIR(UUID.upper()),
    "uuid-and-history": MAILDIR(UUID) + "\n" + MAILDIR("0123abcd"),
    "uuid-history-only": MAILDIR("0123abcd"),
    "uuid-two": MAILDIR(UUID) + "\n" + MAILDIR("0123abce-1234-5678-9abc-def012345678"),
    "uuid-many": "\n".join(MAILDIR(f"0123abc{c}-1234-5678-9abc-def01234567{i}")
                           for i, c in enumerate("0123456789")),
    "uuid-six": "\n".join(MAILDIR(f"{i:08x}-1234-5678-9abc-def012345678") for i in range(6)),
    "uuid-in-store": STORE("st") + "\n" + MAILDIR(f"st/{UUID}"),
    "uuid-like-not-uuid": MAILDIR("0123abcd-1234-5678-9abc-def01234567") + "\n"
                          + MAILDIR("0123abcdz"),
    "long-hex": MAILDIR("0123456789abcdef0123456789abcdef"),
    "collation": "\n".join(MAILDIR(n) for n in ("a-b", "ab", "Ab", "_x", "Zeta", "alpha", "b")),
    "dotdirs": "d .hidden/new\nd .hidden/cur",
    "plus-base": MAILDIR("alice"),
    "plus-dir-itself": MAILDIR("alice") + "\n" + "d alice+boot",
    "link-box": MAILDIR("real") + "\nl alias -> real",
    "link-store": STORE("real") + "\n" + MAILDIR("real/proj") + "\nl lnk -> real",
    "dangling-link": "l gone -> nowhere",
    "file-not-dir": "f alice",
    "spaces": MAILDIR("a b") + "\n" + STORE("my store") + "\n" + MAILDIR("my store/p q"),
    "glob-chars": MAILDIR("a*b") + "\n" + MAILDIR("a?b") + "\n" + MAILDIR("[ab]") + "\n"
                  + MAILDIR("ab"),
    "newline-name": MAILDIR("alice"),
    "unicode": MAILDIR("café") + "\n" + MAILDIR("ÉCOLE"),
}

NAMES = [
    "alice", "ALICE", "Alice", "bob", "carol", "dave", "Dave", "zed", "eve", "EVE", "proj", "PROJ",
    "p", "nope", "", "a b", "my store", "p q", "a*b", "a?b", "[ab]", "a*", "?", "*", ".",
    "..", "a/b", "../alice", "st/proj", "st", "s1", "alice+boot", "ALICE+Boot", "nope+x", "+",
    "+x", "carol+x", UUID, UUID.upper(), "0123abcd", "0123ABCD", "0123", "012", "0123abc",
    "0123abcd-1234", "0123abcd-1234-5678-9abc-def012345678x", "0123abc0", "abcd", "ffff",
    "0123456789abcdef0123456789abcdef", "0123456789abcdef", "00000000", "0", "real", "alias",
    "lnk", "gone", "ab", "AB", "a-b", "Zeta", "_x", ".hidden", "café", "CAFÉ",
    "école", "alice\nbob", "0123abcd\nzz", "zz\n0123abcd", "x\n" + UUID, "a\tb", " ",
    " alice", "alice ", "alice\n", "\nalice",
]


def case_id(layout, name):
    return f"{layout}:{name!r}"


#: The layouts whose answer depends on a glob's ORDER, which is the locale's.
ORDERED = ("collation", "uuid-many", "uuid-six", "uuid-two", "plus-dir-itself", "two-stores",
           "three-boxes", "spaces", "glob-chars", "unicode", "flat-upper-and-lower", "store-and-flat")
CASES = [(layout, "C") for layout in sorted(LAYOUTS)] + [(l, "en_GB.utf8") for l in ORDERED]


@pytest.mark.parametrize("layout,loc", CASES, ids=[f"{l}-{c}" for l, c in CASES])
def test_mail_box_resolves_every_name_alike(tmp_path, layout, loc):
    root = tree(tmp_path / "root", LAYOUTS[layout])
    env = base_env(tmp_path, loc)
    for name in NAMES:
        ref = run(["bash", str(HERE / "mail-box.lib.sh"), name, str(root)], env)
        got = run([*PORT_BOX, name, str(root)], env)
        assert got == ref, (layout, name)


@pytest.mark.parametrize("root_form", [
    "{root}", "{root}/", "{root}//", "{root}/./", "{root}/missing", "{root}/file", "rel",
    "{root}/with space", "{root}/glob[a]*", "",
])
def test_the_root_argument_is_read_alike(tmp_path, root_form):
    root = tree(tmp_path / "root", MAILDIR("alice") + "\n" + STORE("st") + "\n" + MAILDIR("st/p")
                + "\nf file\n" + MAILDIR("with space/alice") + "\n" + MAILDIR("glob[a]x/alice"))
    env = base_env(tmp_path)
    arg = root_form.format(root=root)
    for name in ("alice", "p", "nope", UUID):
        ref = run(["bash", str(HERE / "mail-box.lib.sh"), name, arg], env, cwd=tmp_path)
        got = run([*PORT_BOX, name, arg], env, cwd=tmp_path)
        assert got == ref, (root_form, name)


def message_on_path(tmp_path: Path, prints: str | None, rc: int = 0) -> str:
    """A PATH whose `message` prints PRINTS for `path --root` (None: no `message`)."""
    bins = tmp_path / "bin"
    bins.mkdir(exist_ok=True)
    if prints is not None:
        m = bins / "message"
        m.write_text(f'#!/bin/sh\n[ "$*" = "path --root" ] || exit 64\nprintf \'%s\\n\' \'{prints}\'\n'
                     f"exit {rc}\n", encoding="utf-8")
        m.chmod(0o755)
    return f"{bins}:/usr/bin:/bin"


ROOT_VARS = [
    {},
    {"SESSIONMAIL_ROOT": "{t}/r1"},
    {"SESSIONMAIL_ROOT": "{t}/r1/"},
    {"SESSIONMAIL_ROOT": "~"},
    {"SESSIONMAIL_ROOT": "~/mailroot"},
    {"SESSIONMAIL_ROOT": "~x"},
    {"SESSIONMAIL_ROOT": ""},
    {"SESSIONMAIL_ROOT": "{t}/agents-only"},
    {"SESSIONMAIL_ROOT": "{t}/both"},
    {"SESSIONMAIL_ROOT": "{t}/missing"},
    {"SESSIONMAIL_ROOT": "relative/root"},
    {"SESSION_MAIL_ROOT": "{t}/retired"},
]


@pytest.mark.parametrize("given", ROOT_VARS, ids=lambda g: ",".join(f"{k}={v}" for k, v in g.items())
                         or "none")
@pytest.mark.parametrize("home", ["set", "unset", "empty"])
@pytest.mark.parametrize("message", ["none", "r1", "agents", "fails", "empty"])
def test_the_env_root_is_read_alike(tmp_path, given, home, message):
    t = tmp_path
    tree(t / "r1" / "stores", MAILDIR("alice"))
    tree(t / "agents-only" / "agents", MAILDIR("alice"))
    tree(t / "both" / "stores", MAILDIR("alice"))
    tree(t / "both" / "agents", MAILDIR("alice"))
    tree(t / "home" / ".sessionkit" / "mail" / "stores", MAILDIR("alice"))
    tree(t / "home" / "mailroot" / "agents", MAILDIR("alice"))
    prints = {"none": None, "r1": f"{t}/r1", "agents": f"{t}/agents-only", "fails": f"{t}/r1",
              "empty": ""}[message]
    env = base_env(t, PATH=message_on_path(t, prints, rc=1 if message == "fails" else 0))
    env.update({k: v.format(t=t) for k, v in given.items()})
    if home == "unset":
        del env["HOME"]
    elif home == "empty":
        env["HOME"] = ""
    for args in (["--env-root"], ["alice"], ["nope"], [], ["alice", ""]):
        ref = run(["bash", str(HERE / "mail-box.lib.sh"), *args], env, cwd=t)
        got = run([*PORT_BOX, *args], env, cwd=t)
        assert got == ref, args


def test_mail_box_usage_alike(tmp_path):
    env = base_env(tmp_path)
    for args in ([], ["--env-root", "extra"], ["a", "b", "c"], ["--bogus"], ["-h"]):
        ref = run(["bash", str(HERE / "mail-box.lib.sh"), *args], env)
        got = run([*PORT_BOX, *args], env)
        assert got == ref, args


# ── mail-ext ──────────────────────────────────────────────────────────────

CLASSIFY_INPUTS = [
    b"",
    b"\n",
    b"\n\n\n",
    b"boot\n",
    b"boot",
    b"boot\nwork\n",
    b"boot\r\nwork\r\n",
    b"Boot.Tag\nBOOT\n",
    (b"." + UUID.encode() + b"\n"),
    (b"foo." + UUID.encode() + b"\n"),
    (b"foo." + UUID.upper().encode() + b"\n"),
    (b"a.b." + UUID.encode() + b"\nx." + UUID.encode() + b"\n"),
    (b"foo." + UUID.encode() + b".bar\n"),
    (b"foo." + UUID.encode()[:-1] + b"\n"),
    (b"foo." + UUID.encode() + b"0\n"),
    (b"foo." + UUID.encode()),
    b"a.\n",
    b".\n",
    b"..\n",
    b"seat+boot.0123abcd\n",
    b"caf\xc3\xa9\n\xc3\x89COLE.x\n",
    b"bad\xff\xfe bytes.tail\n",
    b"tab\there\n",
    b"  spaced  \n  \n",
    b"back\\slash\n",
    b"-n\n-e\n",
    b"x\n" * 500,
    b"one\n\ntwo\n\n",
    b"z" * 5000 + b"\n",
]

SIDS = [None, "", UUID, UUID.upper(), "other", "0123abcd", "x y"]


@pytest.mark.parametrize("sid", SIDS, ids=repr)
@pytest.mark.parametrize("given_by", ["arg", "code-env", "plain-env", "both-env", "none"])
def test_classify_every_input_alike(tmp_path, sid, given_by):
    env = base_env(tmp_path)
    extra: list[str] = []
    if given_by == "arg" and sid is not None:
        extra = [sid]
    elif given_by == "code-env" and sid is not None:
        env["CLAUDE_CODE_SESSION_ID"] = sid
    elif given_by == "plain-env" and sid is not None:
        env["CLAUDE_SESSION_ID"] = sid
    elif given_by == "both-env" and sid is not None:
        env["CLAUDE_CODE_SESSION_ID"] = sid
        env["CLAUDE_SESSION_ID"] = "ignored-when-the-first-is-set"
    for data in CLASSIFY_INPUTS:
        ref = run(["bash", str(HERE / "mail-ext.lib.sh"), "classify", *extra], env, stdin=data)
        got = run([*PORT_EXT, "classify", *extra], env, stdin=data)
        assert got == ref, (data[:60], sid, given_by)


def test_classify_names_mine_when_the_tail_is_the_sid(tmp_path):
    env = base_env(tmp_path, CLAUDE_CODE_SESSION_ID=UUID.upper())
    data = f"x.{UUID}\ny.{UUID[:-1]}0\nz\nboot\n".encode()
    ref = run(["bash", str(HERE / "mail-ext.lib.sh"), "classify"], env, stdin=data)
    assert run([*PORT_EXT, "classify"], env, stdin=data) == ref
    assert [l.split("\t")[1] for l in ref[0].splitlines()] == ["mine", "other-session", "tag",
                                                               "tag"]


def test_the_session_id_given_as_an_empty_argument_is_no_session(tmp_path):
    env = base_env(tmp_path, CLAUDE_CODE_SESSION_ID=UUID)
    data = f"x.{UUID}\n".encode()
    ref = run(["bash", str(HERE / "mail-ext.lib.sh"), "classify", ""], env, stdin=data)
    assert run([*PORT_EXT, "classify", ""], env, stdin=data) == ref
    assert ref[0].strip().endswith("other-session")


def test_version_alike(tmp_path):
    env = base_env(tmp_path)
    ref = run(["bash", str(HERE / "mail-ext.lib.sh"), "version"], env)
    assert run([*PORT_EXT, "version"], env) == ref == ("1\n", "", 0)


@pytest.mark.parametrize("args", [[], ["bogus"], ["version", "extra"], ["VERSION"], ["classify", "a", "b"]])
def test_mail_ext_usage_alike(tmp_path, args):
    env = base_env(tmp_path)
    ref = run(["bash", str(HERE / "mail-ext.lib.sh"), *args], env, stdin=b"x\n")
    got = run([*PORT_EXT, *args], env, stdin=b"x\n")
    assert got == ref, args


@pytest.mark.parametrize("sub", ["cache-path", "map", "derive"])
def test_the_modes_nothing_calls_are_refused_not_guessed(tmp_path, sub):
    """The ONE place the port differs on purpose: these served the retired
    `session-mail-list`; no script or package code calls them."""
    out, err, rc = run([*PORT_EXT, sub, "box"], base_env(tmp_path))
    assert (out, rc) == ("", 2) and "not ported" in err
    callers = [p for p in HERE.parent.rglob("*") if p.is_file() and p.suffix in ("", ".py")
               and p.name != "bashless.py" and "__pycache__" not in p.parts]
    for p in callers:
        text = p.read_text(errors="replace", encoding="utf-8")
        assert not re.search(rf"mail-ext\.lib\.sh[\"', ]+\s*{sub}\b", text), p


# ── the shims: ls, tree, cat ──────────────────────────────────────────────

@pytest.mark.parametrize("verb", ["ls", "tree", "cat"])
def test_a_shim_is_exactly_exec_python_mhs_thread_verb(verb):
    """The port's whole argument: the shim does nothing else. A change to a
    shim that adds a line fails here, before the port can drift."""
    lines = [l for l in (HERE / f"session-mail-{verb}").read_text(encoding="utf-8").splitlines()
             if l and not l.startswith("#")]
    assert lines == ['exec ${SESSIONMAIL_PYTHON:+"$SESSIONMAIL_PYTHON"} '
                     f'"$(dirname "$(realpath "${{BASH_SOURCE[0]}}")")/mhs-thread" {verb} "$@"']


@pytest.mark.parametrize("verb", ["ls", "tree", "cat"])
@pytest.mark.parametrize("args", [
    ["--help"], ["-h"], ["/"], ["/", "--depth", "1"], ["/NOPE"], ["--bogus"], ["/", "--box", "x"],
    ["/ASKS", "--json"], [],
])
@pytest.mark.parametrize("rooted", [False, True])
def test_a_shim_and_its_port_answer_alike(tmp_path, verb, args, rooted):
    root = tree(tmp_path / "root" / "stores", MAILDIR("alice"))
    bins = tmp_path / "bin"
    bins.mkdir()
    nm = bins / "notmuch"
    nm.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    nm.chmod(0o755)
    env = base_env(tmp_path, PATH=f"{bins}:/usr/bin:/bin", CLAUDE_CODE_AGENT="alice",
                   NOTMUCH_CONFIG=str(tmp_path / "nm.cfg"))
    if rooted:
        env["SESSIONMAIL_ROOT"] = str(root.parent)
        env["ALICE_ROOT"] = str(root)
    from sessionmail import _mhs
    ref = run([str(HERE / f"session-mail-{verb}"), *args], env, cwd=tmp_path)
    got = run([*_mhs.bashless().shim_argv(verb), *args], env, cwd=tmp_path)
    assert got == ref


# ── verify ────────────────────────────────────────────────────────────────

needs_keygen = pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="needs ssh-keygen")


@pytest.fixture(scope="module")
def corpus(tmp_path_factory):
    from test_inproc_verify import build_corpus
    d = str(tmp_path_factory.mktemp("bashless-verify"))
    return build_corpus(d)


VERIFY_FLAGS = [[], ["--quiet"], ["--json"], ["--trust"], ["--trust", "--json"],
                ["--trust", "--require-blessing"], ["--quiet", "--json"], ["--bogus"]]


@needs_keygen
def test_verify_every_mail_alike(corpus, tmp_path):
    """Every mail of the in-process verifier's own corpus (every way a
    signature can be right or wrong, v1 and v2), under each flag."""
    env = base_env(tmp_path)
    n = 0
    for name, (path, _) in corpus.items():
        for flags in VERIFY_FLAGS:
            ref = run([str(HERE / "session-mail-verify"), path, *flags], env)
            got = run([*PORT_VERIFY, path, *flags], env)
            assert got == ref, (name, flags)
            n += 1
    assert n >= 8 * 50, f"the corpus shrank: {n} runs"


@needs_keygen
def test_verify_the_corpus_carries_every_verdict(corpus, tmp_path):
    """The differential above is worth something only if the corpus spans the
    answers: good, bad, unsigned and the could-not-decide bucket."""
    env = base_env(tmp_path)
    codes = {run([*PORT_VERIFY, path], env)[2] for path, _ in corpus.values()}
    assert {0, 1, 2} <= codes, codes


@pytest.mark.parametrize("args", [
    [], ["--help"], ["-h"], ["--bogus"], ["/no/such/file"], ["{dir}"], ["{empty}"], ["{binary}"],
    ["{empty}", "--json"], ["{dir}", "--trust"], ["a", "b"], ["--quiet"], ["--trust", "--json"],
])
def test_verify_usage_and_unreadable_files_alike(tmp_path, args):
    (tmp_path / "d").mkdir()
    (tmp_path / "empty").write_bytes(b"")
    (tmp_path / "binary").write_bytes(b"\xff\xfe\x00\x01 not mail")
    subst = {"{dir}": str(tmp_path / "d"), "{empty}": str(tmp_path / "empty"),
             "{binary}": str(tmp_path / "binary")}
    args = [subst.get(a, a) for a in args]
    env = base_env(tmp_path)
    ref = run([str(HERE / "session-mail-verify"), *args], env, cwd=tmp_path)
    got = run([*PORT_VERIFY, *args], env, cwd=tmp_path)
    assert got == ref


@needs_keygen
def test_verify_with_a_registry_alike(corpus, tmp_path):
    """--trust against a registry directory (here: an empty one, and a missing
    one), the legs past the signature."""
    (tmp_path / "reg").mkdir()
    for reg in (str(tmp_path / "reg"), str(tmp_path / "missing"), ""):
        env = base_env(tmp_path, SESSION_REGISTRY=reg)
        for name, (path, _) in list(corpus.items())[:25]:
            ref = run([str(HERE / "session-mail-verify"), path, "--trust"], env)
            got = run([*PORT_VERIFY, path, "--trust"], env)
            assert got == ref, (name, reg)


def test_verify_runs_in_the_isolated_mode_the_wrapper_runs_in(tmp_path):
    """`-I` is the wrapper's security line: a `subprocess.py` planted in the
    caller's directory must not be imported by the port either."""
    (tmp_path / "subprocess.py").write_text("raise SystemExit(99)\n", encoding="utf-8")
    (tmp_path / "m.eml").write_text("From: a@b\nTo: c@d\nSubject: s\n\nbody\n", encoding="utf-8")
    env = base_env(tmp_path)
    out, err, rc = run([*PORT_VERIFY, str(tmp_path / "m.eml")], env, cwd=tmp_path)
    assert rc == 2, (out, err)       # unsigned: not 99


def test_verify_reads_a_checkout_whose_lines_ended_in_crlf(tmp_path):
    """git's autocrlf on Windows rewrites the wrapper's here-document with CR
    LF; the Python inside is the same, and the port must still find its end."""
    inst = tmp_path / "sessionmail"
    (inst / "mhs").mkdir(parents=True)
    shutil.copy(HERE.parent / "_sig.py", inst / "_sig.py")
    shutil.copy(BASHLESS, inst / "mhs" / "bashless.py")
    text = (HERE / "session-mail-verify").read_bytes()
    (inst / "mhs" / "session-mail-verify").write_bytes(text.replace(b"\n", b"\r\n"))
    mail = tmp_path / "m.eml"
    mail.write_text("From: a@b\nTo: c@d\nSubject: s\n\nbody\n", encoding="utf-8")
    env = base_env(tmp_path)
    cmd = [sys.executable, "-I", str(inst / "mhs" / "bashless.py"), "verify", str(mail)]
    got = run(cmd, env, cwd=tmp_path)
    assert got[2] == 2 and "unsigned" in got[0].lower() + got[1].lower(), got
    ref = run([*PORT_VERIFY, str(mail)], env, cwd=tmp_path)
    assert got[2] == ref[2]


def test_verify_port_names_the_script_it_stands_for(tmp_path):
    """The wrapper sets SESSIONMAIL_VERIFY_SELF to its own path, which the
    verifier reads to load `_sig.py` from its install."""
    src = (HERE / "session-mail-verify").read_text(encoding="utf-8")
    assert 'SESSIONMAIL_VERIFY_SELF="${BASH_SOURCE[0]}" exec' in src
    sys.path.insert(0, str(HERE))
    try:
        import importlib
        bl = importlib.import_module("bashless")
    finally:
        sys.path.pop(0)
    assert "PYEOF" not in bl.verifier_source(src)
    assert bl.verifier_source(src).startswith("import base64")


# ── the rule for when the port runs ───────────────────────────────────────

@pytest.fixture
def bl():
    import importlib.util
    spec = importlib.util.spec_from_file_location("bashless_under_test", BASHLESS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_ports_run_on_windows_whatever_is_on_path(bl, monkeypatch):
    monkeypatch.setattr(bl, "WINDOWS", True)
    assert bl.ports_wanted({"PATH": "/usr/bin:/bin"}) is True


def test_ports_do_not_run_where_bash_is_on_path(bl, monkeypatch):
    monkeypatch.setattr(bl, "WINDOWS", False)
    assert bl.ports_wanted({"PATH": "/usr/bin:/bin"}) is False


def test_ports_run_where_there_is_no_bash(bl, monkeypatch, tmp_path):
    monkeypatch.setattr(bl, "WINDOWS", False)
    assert bl.ports_wanted({"PATH": str(tmp_path)}) is True
    assert bl.ports_wanted({"PATH": str(tmp_path)}, bash="/no/such/bash") is True
    assert bl.ports_wanted({"PATH": str(tmp_path)}, bash="/bin/sh") is False


def test_the_knob_forces_the_ports_and_nothing_else_does(bl, monkeypatch):
    monkeypatch.setattr(bl, "WINDOWS", False)
    assert bl.ports_wanted({"PATH": "/usr/bin:/bin", bl.KNOB: "1"}) is True
    for v in ("0", "", "yes", "true"):
        assert bl.ports_wanted({"PATH": "/usr/bin:/bin", bl.KNOB: v}) is False


# ── wake, end to end, on the port ─────────────────────────────────────────

def wake_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    return base_env(tmp_path, **extra)


@pytest.mark.parametrize("layout", ["flat", "store", "store-and-flat", "uuid", "uuid-two",
                                    "uuid-history-only", "empty"])
@pytest.mark.parametrize("box", ["alice", "proj", "ALICE+boot", UUID[:8], UUID, "nope"])
def test_wake_prints_the_same_with_the_ports_forced(tmp_path, layout, box):
    """`session-mail-wake` through bash's libraries and through the ports: the
    briefing, the refusal and the exit are the same."""
    root = tree(tmp_path / "root" / "stores", LAYOUTS[layout])
    env = wake_env(tmp_path, SESSIONMAIL_ROOT=str(root.parent))
    wake = [sys.executable, str(HERE / "session-mail-wake"), box, "--dry-run"]
    ref = run(wake, env, cwd=tmp_path)
    got = run(wake, {**env, "SESSIONMAIL_BASH_PORTS": "1"}, cwd=tmp_path)
    assert got == ref
    assert ref[2] in (0, 1, 2), ref

#!/usr/bin/env python3
"""The bash glue of the MHS oracle, in Python: what a host without bash runs.

The oracle's scripts are Python, but four small pieces of it are bash, and
native Windows cannot exec bash. The bash files stay in this directory as the
REFERENCE; this file is their port, one to one, and
`tests/mhs/test_bashless_differential.py` runs both over many cases and holds
stdout, stderr, exit code (and every file written) equal.

  verify    <- `session-mail-verify`, the bash wrapper that execs
               `python -I -` on the Python it carries as a heredoc. The port
               extracts the same heredoc and runs it in this interpreter, in
               the wrapper's own isolated mode (callers start this file with
               `-I`; the reference's `-I` is a security line, see its header).
  mail-box  <- `mail-box.lib.sh` run as a command (`<name> [root]`,
               `--env-root`): the box rail wake resolves through.
  mail-ext  <- `mail-ext.lib.sh` run as a command: `version` and `classify`,
               the only two modes any script calls (`map`, `derive` and
               `cache-path` served the retired `session-mail-list` and are
               refused here, exit 2, saying so).

The `session-mail-ls|tree|cat` shims need no port: each is `exec python
mhs-thread VERB "$@"`, so a host without bash starts `mhs-thread VERB`
directly (`shim_argv`).

WHEN THE PORT RUNS (`ports_wanted`): always on native Windows; on any host with
no bash on PATH; and wherever $SESSIONMAIL_BASH_PORTS is "1" (a seam for the
tests, and for an operator comparing the two). Everywhere else the bash files
run as they always did, and this file is not started.

Standard library only, and loaded or started BY PATH like the scripts around
it: it never imports the package. (`sessionplatform.paths.native` is used when
it is there, so a mail root deeper than Windows' 260 characters opens; without
it, paths go to the OS as they are.) `-I` (callers pass it) keeps the caller's
working directory and PYTHON* variables out, as the verifier's wrapper does.
"""

from __future__ import annotations

import locale
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
SELF = os.path.join(HERE, "bashless.py")

#: The seam: "1" runs the ports on a host that has bash.
KNOB = "SESSIONMAIL_BASH_PORTS"

#: True on native Windows (a constant so a test can play it).
WINDOWS = os.name == "nt"
# A Windows pipe is in the machine's code page unless Python starts in UTF-8 mode.
UTF8 = ["-X", "utf8"] if WINDOWS else []

_ENC, _ERRS = "utf-8", "surrogateescape"

try:
    from sessionplatform.paths import native as _native
except ImportError:                      # a bare copy of this file: paths as they are
    def _native(path):
        return str(path)


def _isdir(path):
    return os.path.isdir(_native(path))


def _isfile(path):
    return os.path.isfile(_native(path))


# ── who runs what ─────────────────────────────────────────────────────────

def ports_wanted(env=None, bash=None):
    """Whether the bash files must run as their ports here: $SESSIONMAIL_BASH_PORTS
    is "1", or this is native Windows, or there is no bash. BASH, when given,
    is the bash the caller would run (an executable path); else it is the
    `bash` on ENV's PATH, which is what `#!/usr/bin/env bash` finds."""
    env = os.environ if env is None else env
    if env.get(KNOB) == "1" or WINDOWS:
        return True
    if bash is not None:
        return not os.access(bash, os.X_OK)
    return shutil.which("bash", path=env.get("PATH", os.defpath)) is None


def verify_argv(python=None):
    """The command that stands for `session-mail-verify`, minus the mail:
    this interpreter, isolated, on this file's `verify`."""
    return [python or sys.executable, *UTF8, "-I", SELF, "verify"]


def shim_argv(verb, python=None):
    """The command that stands for the `session-mail-VERB` shim (ls, tree,
    cat): mhs-thread's own verb, which is all the shim ever ran."""
    return [python or sys.executable, *UTF8, os.path.join(HERE, "mhs-thread"), verb]


def lib_argv(lib, python=None):
    """The command that stands for `<lib>.lib.sh` run as a command: `mail-box`
    or `mail-ext`. The caller appends the library's own arguments."""
    return [python or sys.executable, *UTF8, "-I", SELF, lib]


# ── output ────────────────────────────────────────────────────────────────

def _write(stream, text):
    """TEXT as bytes, no newline translation (Windows would add CRs)."""
    stream.buffer.write(text.encode(_ENC, _ERRS))
    stream.flush()


def _out(text):
    _write(sys.stdout, text)


def _err(text):
    _write(sys.stderr, text)


# ── verify ────────────────────────────────────────────────────────────────

HEREDOC_HEAD = "<<'PYEOF'\n"
HEREDOC_END = "\nPYEOF\n"


def verifier_source(text):
    """The Python the wrapper hands its interpreter: what lies between the
    `<<'PYEOF'` line and the line `PYEOF`, as bash reads a quoted here-document
    (every byte, no expansion). Raises ValueError for a script without one."""
    i = text.index(HEREDOC_HEAD) + len(HEREDOC_HEAD)
    return text[i:text.index(HEREDOC_END, i) + 1]


def verify(args):
    """Run `session-mail-verify` ARGS as its wrapper does: its Python, in this
    process, with argv as the wrapper's `python -I - "$@"` gives it and
    SESSIONMAIL_VERIFY_SELF set to the script (the wrapper's own line). The
    script's exit is this process's. A broken install is the wrapper's own
    broken-install answer: exit 3."""
    script = os.path.join(HERE, "session-mail-verify")
    try:
        with open(script, "rb") as fh:
            # A checkout that turned LF into CRLF (git's autocrlf on Windows)
            # still holds the same Python: it is the here-document's lines that
            # end differently, and Python's own source reader takes either.
            source = verifier_source(fh.read().decode(_ENC).replace("\r\n", "\n"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        _err(f"session-mail-verify: cannot read the verifier at {script} ({exc}) - "
             f"broken install\n")
        return 3
    os.environ["SESSIONMAIL_VERIFY_SELF"] = script
    sys.argv = ["-", *args]
    code = compile(source, "<stdin>", "exec")
    exec(code, {"__name__": "__main__", "__builtins__": __builtins__})
    return 0


# ── mail-box ──────────────────────────────────────────────────────────────

UUID_BODY = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
UUID_RE = re.compile(UUID_BODY)
SHORT_RE = re.compile(r"[0-9a-f]{4,31}")
STORE_MARKER = ".tm-store"

_UPPER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _lc(text):
    """`tr '[:upper:]' '[:lower:]'`: ASCII only (a byte-wise tr leaves the rest)."""
    return text.translate(_UPPER)


def _lc_sub(text):
    """`$(_mbl_lc "$text")`: the same, and a command substitution drops the
    trailing newlines."""
    return _lc(text).rstrip("\n")


def _any_line(rx, text):
    """`printf '%s' TEXT | grep -Eq '^RE$'`: a line of TEXT matches."""
    return any(rx.fullmatch(line) for line in text.split("\n"))


def _collate(name):
    """A glob's sort key: the caller's collation (LC_COLLATE), as bash's is."""
    try:
        return (0, locale.strxfrm(name))
    except (ValueError, OSError):
        return (1, name.encode(_ENC, _ERRS))


def _stores(root):
    """`"$root"/*/` as bash expands it: each non-hidden entry of ROOT that is a
    directory (a link to one too), as `ROOT/NAME/`, in collation order. An
    unreadable or absent ROOT has none."""
    try:
        names = os.listdir(_native(root))
    except OSError:
        return []
    keep = [n for n in names if not n.startswith(".") and _isdir(f"{root}/{n}")]
    # The sort is of the whole word, trailing slash and all: `a+b/` before `a/`.
    return [f"{root}/{n}/" for n in sorted(keep, key=lambda n: _collate(n + "/"))]


def _c_sorted(lines):
    """`LC_ALL=C sort`: by the bytes."""
    return sorted(lines, key=lambda s: s.encode(_ENC, _ERRS))


def two_boxes(root, me):
    """`_mbl_two_boxes`: when ME names two boxes (`ROOT/ME` and one in a marked
    store), the one postfix delivers to, with the refusal line on stderr. The
    path, or None."""
    rels = []
    if _isdir(f"{root}/{me}"):
        rels.append(f"{me}/")
    for store in _stores(root):
        c = f"{store}{me}/"
        if not _isdir(c):
            continue
        s = c[:-1]                      # the store directory: `${c%/}`, then `${s%/*}`
        s = s[:s.rfind("/")] if "/" in s else s
        if not _isfile(f"{s}/{STORE_MARKER}"):
            continue
        rels.append(f"{s.rsplit('/', 1)[-1]}/{me}/")
    if len(rels) < 2:
        return None
    ordered = [c for c in _c_sorted("\n".join(rels).split("\n")) if c]
    first, others = "", ""
    for c in ordered:
        if not first:
            first = c
            continue
        others = (others + ", " if others else "") + f"{root}/{c[:-1]}"
    path = f"{root}/{first[:-1]}"
    _err(f"mail-box: '{me}' is {len(rels)} boxes; postfix delivers to the first in C order, "
         f"{path}, so it resolves there. Never delivered to: {others}. Move it aside.\n")
    return path


def resolve(name, root):
    """`mail_box_resolve`: (path, "") or ("", the refusal). The two-box line is
    written to stderr as it is found."""
    if not name:
        return "", (f"no box name given — an empty name is not a mailbox ({root} is the root "
                    f"directory, not a box). Name the box you mean.")
    me = _lc_sub(name)
    path = two_boxes(root, me)
    if path is not None:
        return path, ""
    if _isdir(f"{root}/{me}/new") and _isdir(f"{root}/{me}/cur"):
        return f"{root}/{me}", ""
    for store in _stores(root):
        if _isfile(f"{store}{STORE_MARKER}") and _isdir(f"{store}{me}"):
            return f"{store}{me}", ""
    want_expand = _any_line(SHORT_RE, me)
    hits, hit, cands = 0, "", ""
    if _isdir(root):
        for d in _stores(root):
            b = d[:-1].rsplit("/", 1)[-1]
            n = _lc_sub(b) if b != _lc(b) else b      # `*[[:upper:]]*` only
            if n == me:
                return d[:-1], ""
            if not want_expand:
                continue
            if not UUID_RE.fullmatch(n):
                continue
            if n.startswith(me):
                hits += 1
                hit = d[:-1]
                if hits <= 4:
                    cands = (cands + ", " if cands else "") + n
    if want_expand:
        if hits == 1:
            return hit, ""
        if hits > 1:
            more = ", …" if hits > 4 else ""
            return "", (f"ambiguous box '{name}' under {root} — {hits} session boxes start "
                        f"with it ({cands}{more}). Name one in full; a short form must "
                        f"identify exactly one box.")
    hint = ""
    if "+" in me:
        base = me.split("+", 1)[0]
        if _isdir(f"{root}/{base}"):
            hint = (f" '{me}' is a +extension ADDRESS, not a box — its mail is delivered "
                    f"to '{base}', which does exist; read that.")
        else:
            hint = (f" ('{me}' is a +extension address, not a box — mail to it is "
                    f"delivered to '{base}').")
    elif _any_line(UUID_RE, me) and _isdir(f"{root}/{me[:8]}"):
        hint = (f" A HISTORY box '{me[:8]}' exists (retired sessions keep their short names) "
                f"— use that name.")
    if not hint:
        for store in _stores(root):
            if _isfile(f"{store}{STORE_MARKER}"):
                continue
            if _isdir(f"{store}{me}"):
                hint = (f" A directory '{store}{me}' exists, but '{store[:-1]}' carries no "
                        f"{STORE_MARKER} marker — so it is a flat box, not a store, and its "
                        f"subdirectories are not mailboxes (nothing is delivered to them). If "
                        f"it IS a store, mark it: touch '{store}{STORE_MARKER}'.")
                break
    return "", f"no such mailbox '{name}' under {root} — nothing has ever been delivered there.{hint}"


def env_root(env=None):
    """`mail_box_env_root`: the boxes root, by the rail's order, or None.
    $SESSIONMAIL_ROOT (a leading `~` is $HOME), else `message path --root`,
    else $HOME/.sessionkit/mail; `/stores`, or `/agents` where only that
    exists."""
    env = os.environ if env is None else env
    r, h = env.get("SESSIONMAIL_ROOT", ""), env.get("HOME", "")
    if r == "~":
        if not h:
            return None
        r = h
    elif r.startswith("~/"):
        if not h:
            return None
        r = f"{h}/{r[2:]}"
    if not r and shutil.which("message", path=env.get("PATH", os.defpath)):
        try:
            done = subprocess.run(["message", "path", "--root"], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, env=dict(env), check=False)
            r = done.stdout.decode(_ENC, _ERRS).rstrip("\n") if done.returncode == 0 else ""
        except OSError:
            r = ""
    if not r:
        if not h:
            return None
        r = f"{h}/.sessionkit/mail"
    if not _isdir(f"{r}/stores") and _isdir(f"{r}/agents"):
        return f"{r}/agents"
    return f"{r}/stores"


def mail_box(args):
    """`mail-box.lib.sh <name> [root] | --env-root`, run as a command."""
    no_root = "mail-box.lib.sh: no root — pass one, or set SESSIONMAIL_ROOT or HOME"
    if not args:
        _err("mail-box.lib.sh: usage: mail-box.lib.sh <name> [root] | --env-root\n")
        return 2
    if args[0] == "--env-root":
        r = env_root()
        if r is None:
            _err(no_root + "\n")
            return 2
        _out(r + "\n")
        return 0
    root = args[1] if len(args) > 1 and args[1] else (env_root() or "")
    if not root:
        _err(no_root + "\n")
        return 2
    path, why = resolve(args[0], root)
    if why:
        _err(why + "\n")
        return 2
    _out(path + "\n")
    return 0


# ── mail-ext ──────────────────────────────────────────────────────────────

MAIL_EXT_VERSION = "1"


def classify_for_list(ext, mine):
    """`classify_for_list`: bare / mine / other-session / tag."""
    if not ext:
        return "bare"
    ext, mine = _lc(ext), _lc(mine)
    tail = ext.rsplit(".", 1)[-1]
    if _any_line(UUID_RE, tail):
        return "mine" if mine and tail == mine else "other-session"
    return "tag"


def mail_ext(args):
    """`mail-ext.lib.sh version | classify [<my-sid>]`, run as a command."""
    prog = "mail-ext.lib.sh"
    if not args:
        _err(f"{prog}: usage: {prog} version|cache-path <box>|map <box>|derive <box>|classify "
             f"[<my-sid>]\n")
        return 2
    sub = args[0]
    if sub == "version":
        _out(MAIL_EXT_VERSION + "\n")
        return 0
    if sub == "classify":
        if len(args) > 1:
            mine = args[1]
        else:
            mine = _lc(os.environ.get("CLAUDE_CODE_SESSION_ID")
                       or os.environ.get("CLAUDE_SESSION_ID") or "")
        data = sys.stdin.buffer.read().decode(_ENC, _ERRS)
        lines = data.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        _out("".join(f"{ext}\t{classify_for_list(ext, mine)}\n" for ext in lines))
        return 0
    if sub in ("cache-path", "map", "derive"):
        _err(f"{prog}: '{sub}' is not ported: it served the retired session-mail-list, and "
             f"nothing in this package calls it\n")
        return 2
    _err(f"{prog}: unknown subcommand '{sub}' (want version|cache-path|map|derive|classify)\n")
    return 2


# ── the command line ──────────────────────────────────────────────────────

def main(argv=None):
    """`bashless.py verify|mail-box|mail-ext ARGS...`: the exit code."""
    args = sys.argv[1:] if argv is None else list(argv)
    try:
        locale.setlocale(locale.LC_COLLATE, "")
    except locale.Error:
        pass
    if not args or args[0] not in ("verify", "mail-box", "mail-ext"):
        _err("bashless.py: usage: bashless.py verify|mail-box|mail-ext ARGS...\n")
        return 2
    sub, rest = args[0], args[1:]
    if sub == "verify":
        return verify(rest)
    return mail_box(rest) if sub == "mail-box" else mail_ext(rest)


if __name__ == "__main__":
    sys.exit(main())

"""`vmailbox-gen` in Python: the map generator, one to one, for hosts with no bash.

`postfix/vmailbox-gen` (bash) is the REFERENCE. This module is a port of it,
flag for flag, byte for byte and exit code for exit code, so a host that
cannot run a bash script (native Windows: `message send` failed there with
WinError 193, V135) still gets the maps the drop reads. Its header is the
manual: `--help` prints it from the shipped script. Run as::

    python -m sessionmail._vmailbox_gen [the script's arguments]

`tests/test_vmailbox_gen_differential.py` runs both implementations over
the same fixture trees and holds their stdout, stderr, exit code and written
files equal; the generator suites run against both.

What the port replaces, and how:

- `jq` -> `json`, with jq 1.8's semantics where they shape a result (an
  older jq prints numbers differently, so the reference is jq 1.8): a file is
  a STREAM of values (`{}{}` is two), a BOM is skipped, invalid UTF-8 reads
  as U+FFFD, a lone surrogate escape is a parse error, numbers keep their
  literal (`1e3` prints `1E+3`), `*` merges objects recursively, `//`
  treats null and false alike, `[[:cntrl:]]` is category Cc and `\\s` is
  Unicode White_Space. Where the script's live-session jq stops on a
  procStart that is not a string, the port prints jq's own error line.
  Because nothing here needs jq, the bash refusal
  "no 'jq' on PATH" has no counterpart, and `session path --json` is asked
  whenever `session` is on PATH (bash also needs jq for it).
- `awk`/`sort`/`tr` -> string code with the same rules: `LC_ALL=C sort`
  is a sort on the UTF-8 bytes, awk's `-v` escapes are processed for the
  values that reach the output, and awk's `tolower` follows gawk: Unicode
  in a UTF-8 locale, ASCII otherwise.
- `ps -axo pid=,lstart=` stays the `ps` on PATH on POSIX (asked in UTC, the
  C locale), read by the same rule. Windows has no `ps`: each sidecar's pid
  is asked of the kernel (`GetProcessTimes`), so the list is never refused
  for "'ps' failed" there.
- `magicdns-suffix` (bash) -> `_suffix` below, the same order and the same
  messages, so no helper file is needed; `postmap` and `postconf` stay
  external commands, as does `message path --root` and `session path`.
- the mkdir lock, the request/answer files and every message are kept: a
  bash writer and a Python writer on one host exclude each other through
  the same lock directory. Their request keys differ (each hashes its own
  file), so neither answers the other's request.
- `glob` order follows the collation of the caller's locale
  (`locale.strxfrm`), as bash's does; it decides the fold order of
  `mail.d/*.json` and the order of stderr lists.

Known gaps: a POSIX run with HOME unset exits 1 as bash does but with its
own wording; pathname expansion of postconf's map list is not done; a
`-mmin +2` age is read as "older than 120 s"; a warning a child bash prints
(the script's `magicdns-suffix`, say, when it cannot set the caller's
locale) has no counterpart, as there is no child bash.
"""
from __future__ import annotations

import json
import errno
import locale
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sessionplatform.paths import native

#: The name every message is signed with.
PROG = "vmailbox-gen"
#: The bash reference, shipped beside this module: `--help` prints its header.
SCRIPT = Path(__file__).parent / "postfix" / "vmailbox-gen"
#: The PINNED default target (system space): the script's DEFAULT_MAP.
DEFAULT_MAP = "/usr/local/etc/postfix-agents/vmailbox"
#: The STORE DIRECTORY marker (nested-v1); read, never written.
STORE_MARKER = ".tm-store"
CAPABILITIES = "nested-v1\nvalias-v1\nstore-box-v1\nplus-v1\nno-fqdn-v1\n"
#: The subscription codec's letters (the script's SUB_CHARS).
SUB_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_."
SUBS_SHOWN_MAX = 10
SIDECAR_REREAD_PAUSE = 0.05
SUB_NOT_CONVERTED = ("a seat's old folder, never converted: its subscriptions are read from "
                     "~/.session/seats/<seat>/settings/mail.json now, and `pager settings "
                     "migrate` moves this one")
SUB_NOT_CONVERTED_SESSION = ("a session's old folder, never converted: its subscriptions are "
                             "read from ~/.session/sessions/<sid>/settings/mail.json now, and "
                             "`pager settings migrate` (or the session's next `pager listen`) "
                             "moves this one")
#: The postconf locations asked when none is on PATH (`_sig.POSTCONF_FALLBACK`).
POSTCONF_FALLBACK = ("/usr/sbin/postconf", "/opt/homebrew/sbin/postconf")
#: magicdns-suffix's own default for the macOS app bundle's CLI.
BUNDLE_DEFAULT = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"

#: True on native Windows (a module constant so a test can play Windows).
WINDOWS = os.name == "nt"

_ENC = "utf-8"
_ERRS = "surrogateescape"


class _Exit(Exception):
    """`exit CODE` in the script: unwinds to `main`, running every cleanup."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


# ── output ────────────────────────────────────────────────────────────────

def _write(stream, text: str) -> None:
    """TEXT as bytes, no newline translation (Windows would add CRs)."""
    stream.buffer.write(text.encode(_ENC, _ERRS))
    stream.flush()


def _out(text: str) -> None:
    _write(sys.stdout, text)


def _err(text: str) -> None:
    _write(sys.stderr, text)


def _die(msg: str) -> None:
    _err(f"{PROG}: error: {msg}\n")
    raise _Exit(2)


def _b(text: str) -> bytes:
    return text.encode(_ENC, _ERRS)


def _c_sorted(lines) -> list[str]:
    """`LC_ALL=C sort`: by the bytes."""
    return sorted(lines, key=_b)


# ── the shell's small pieces ─────────────────────────────────────────────

def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _set(name: str) -> bool:
    return name in os.environ


def _which(name: str) -> str | None:
    """`command -v NAME`, on the PATH this run was given."""
    return shutil.which(name, path=os.environ.get("PATH", os.defpath))


def _strip_nl(text: str) -> str:
    """`$( ... )`: trailing newlines dropped."""
    return text.rstrip("\n")


#: Seconds for one program the generator asks (`ps`, `postconf`, `session`,
#: `message`): under _drop.GEN_TIMEOUT, which cannot stop a port run in-process.
RUN_TIMEOUT = 20.0


def _run(argv: list[str], *, stdin=None, stderr=subprocess.DEVNULL, env=None,
         timeout: float | None = RUN_TIMEOUT) -> tuple[int, str]:
    """ARGV's exit code and stdout. 127 when it cannot be run, as a shell says.
    One that does not answer in time raises TimeoutExpired: taken for "no answer"
    it would mean another mail root, or no postfix to look out for."""
    try:
        done = subprocess.run(argv, stdin=stdin, stdout=subprocess.PIPE, stderr=stderr,
                              env=env, timeout=timeout, check=False)
    except OSError:
        return 127, ""
    return _rc(done.returncode), done.stdout.decode(_ENC, _ERRS)


def _session_path() -> tuple[int, str] | None:
    """What `session path --json` answers, asked of sessiontools in this process
    on Windows, where one more Python child costs about half a second. None
    (ask the command) elsewhere, and when sessiontools cannot say."""
    if not WINDOWS:
        return None
    try:
        from sessiontools import paths
        return 0, json.dumps(paths.report(None))
    except Exception:  # noqa: BLE001 - an older or missing sessiontools: the command answers
        return None


def _rc(code: int) -> int:
    """A child's status as `$?` reads it: 128 + N for a signal N."""
    return 128 - code if code < 0 else code


def _isdir(p: str) -> bool:
    return bool(p) and os.path.isdir(native(p))


def _isfile(p: str) -> bool:
    return bool(p) and os.path.isfile(native(p))


def _exists(p: str) -> bool:
    return bool(p) and os.path.exists(native(p))


def _islink(p: str) -> bool:
    return bool(p) and os.path.islink(native(p))


def _access(p: str, mode: int) -> bool:
    return bool(p) and os.access(native(p), mode)


def _nonempty(p: str) -> bool:
    """`[ -s P ]`."""
    try:
        return os.path.getsize(native(p)) > 0
    except OSError:
        return False


def _same(a: str, b: str) -> bool:
    """`[ A -ef B ]`: one file, both there."""
    try:
        return os.path.samefile(native(a), native(b))
    except (OSError, ValueError):
        return False


def _collate_key(name: str):
    try:
        return (0, locale.strxfrm(name))
    except (ValueError, OSError):
        return (1, _b(name))


def _glob(base: str, *, dirs: bool = False, suffix: str = "") -> list[str]:
    """`"BASE"/*` (with DIRS, `"BASE"/*/`; with SUFFIX, `"BASE"/*SUFFIX`): the
    names, hidden ones left out, in the caller's collation order, as bash
    expands it. Nothing when BASE is not a directory."""
    try:
        names = os.listdir(native(base)) if base else []
    except OSError:
        return []
    names = [n for n in names if not n.startswith(".") and n.endswith(suffix)]
    if dirs:
        names = [n for n in names if os.path.isdir(native(f"{base}/{n}"))]
    return sorted(names, key=_collate_key)


def _dirname(p: str) -> str:
    """`dirname P`."""
    if p == "":
        return "."
    s = p.rstrip("/")
    if s == "":
        return "/"
    i = s.rfind("/")
    if i < 0:
        return "."
    s = s[:i].rstrip("/")
    return s if s else "/"


def _tilde(value: str, home: str, *, bare: bool) -> str:
    """A leading `~/` (and, with BARE, a lone `~`) as HOME's."""
    if bare and value == "~":
        return home
    if value.startswith("~/"):
        return f"{home}/{value[2:]}"
    return value


def _ascii_lower(s: str) -> str:
    """`LC_ALL=C tr '[:upper:]' '[:lower:]'`."""
    return s.translate(_ASCII_LOWER)


_ASCII_LOWER = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}


def _utf8_locale() -> bool:
    """Whether the caller's character locale is UTF-8 (gawk's `tolower` then
    folds every letter, not only ASCII)."""
    for var in ("LC_ALL", "LC_CTYPE", "LANG"):
        value = os.environ.get(var)
        if value:
            return bool(re.search(r"utf-?8", value, re.I))
    return False


def _awk_lower(s: str, utf8: bool) -> str:
    """awk's `tolower`: towlower per character in a UTF-8 locale, else ASCII."""
    if not utf8:
        return _ascii_lower(s)
    return "".join("i" if c == "İ" else (c.lower() if len(c.lower()) == 1 else c)
                   for c in s)


_SAN_DROP = re.compile(r"[^a-z0-9_.-]")


def _san(s: str, utf8: bool) -> str:
    """awk's `san`: tolower, then keep only [a-z0-9_.-]."""
    return _SAN_DROP.sub("", _awk_lower(s, utf8))


_AWK_ESC = {"\\": "\\", '"': '"', "/": "/", "a": "\a", "b": "\b", "f": "\f", "n": "\n",
            "r": "\r", "t": "\t", "v": "\v"}


def _awk_var(value: str) -> str:
    """An `awk -v NAME=VALUE` value as awk reads it: its escapes processed."""
    if "\\" not in value:
        return value
    out, i = [], 0
    while i < len(value):
        c = value[i]
        if c != "\\" or i + 1 >= len(value):
            out.append(c)
            i += 1
            continue
        n = value[i + 1]
        if n in "01234567":
            j = i + 1
            while j < len(value) and j < i + 4 and value[j] in "01234567":
                j += 1
            out.append(chr(int(value[i + 1:j], 8) & 0xFF))
            i = j
            continue
        out.append(_AWK_ESC.get(n, n))
        i += 2
    return "".join(out)


def _shell_quote(s: str) -> str:
    """`printf '%q' S`, as bash writes it."""
    if s == "":
        return "''"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in s):
        esc = {"\a": "\\a", "\b": "\\b", "\x1b": "\\E", "\f": "\\f", "\n": "\\n", "\r": "\\r",
               "\t": "\\t", "\v": "\\v", "\\": "\\\\", "'": "\\'"}
        body = "".join(esc.get(c) or (f"\\{ord(c):03o}" if ord(c) < 0x20 or ord(c) == 0x7F
                                      else c) for c in s)
        return f"$'{body}'"
    out = []
    for i, c in enumerate(s):
        if c in " \t\n'\"\\|&;()<>!{}*[?]^$`,":
            out.append("\\" + c)
        elif c == "#" and i == 0:
            out.append("\\#")
        elif c == "~" and (i == 0 or s[i - 1] in "=:"):
            out.append("\\~")
        else:
            out.append(c)
    return "".join(out)


def _cksum(data: bytes) -> str:
    """`cksum | tr ' ' '-'`: the POSIX CRC and the byte count."""
    crc = 0
    for byte in data:
        crc = _CRC_TABLE[((crc >> 24) ^ byte) & 0xFF] ^ ((crc << 8) & 0xFFFFFFFF)
    n = len(data)
    while n:
        crc = _CRC_TABLE[((crc >> 24) ^ (n & 0xFF)) & 0xFF] ^ ((crc << 8) & 0xFFFFFFFF)
        n >>= 8
    return f"{(~crc) & 0xFFFFFFFF}-{len(data)}"


def _crc_table() -> list[int]:
    table = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ 0x04C11DB7) if c & 0x80000000 else (c << 1)
        table.append(c & 0xFFFFFFFF)
    return table


_CRC_TABLE = _crc_table()


# ── jq, as far as the script uses it ─────────────────────────────────────

class _Num:
    """A JSON number, kept as jq prints it (its literal, canonicalised)."""
    __slots__ = ("text",)

    def __init__(self, text: str) -> None:
        self.text = text


class _JSONError(Exception):
    """A parse error; VALUES holds what parsed before it, as jq emits it."""

    def __init__(self, values: list) -> None:
        super().__init__("not JSON")
        self.values = values


def _num(literal: str) -> _Num:
    try:
        return _Num(str(Decimal(literal)))
    except InvalidOperation:
        return _Num(literal)


_CONSTANTS = {"NaN": None, "Infinity": _Num("1.7976931348623157e+308"),
              "-Infinity": _Num("-1.7976931348623157e+308")}
_DECODER = json.JSONDecoder(parse_float=_num, parse_int=_num,
                            parse_constant=lambda name: _CONSTANTS[name])
_SURROGATE = re.compile("[\ud800-\udfff]")


def _has_surrogate(v) -> bool:
    if isinstance(v, str):
        return bool(_SURROGATE.search(v))
    if isinstance(v, dict):
        return any(_has_surrogate(k) or _has_surrogate(x) for k, x in v.items())
    if isinstance(v, list):
        return any(_has_surrogate(x) for x in v)
    return False


def _jq_values(data: bytes) -> list:
    """Every JSON value in DATA, in order, as jq reads a file: a stream."""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    text = data.decode("utf-8", "replace")
    values: list = []
    i, n = 0, len(text)
    while True:
        while i < n and text[i] in " \t\n\r":
            i += 1
        if i >= n:
            return values
        try:
            value, i = _DECODER.raw_decode(text, i)
        except (ValueError, KeyError, RecursionError):
            raise _JSONError(values) from None
        if _has_surrogate(value):
            raise _JSONError(values)
        values.append(value)


def _jq_read(path: str) -> list:
    """jq's values of the file at PATH; _JSONError when it cannot be read."""
    try:
        with open(native(path), "rb") as f:
            data = f.read()
    except OSError:
        raise _JSONError([]) from None
    return _jq_values(data)


def _jq_merge(a: dict, b: dict) -> dict:
    """jq's `a * b`."""
    out = dict(a)
    for k, v in b.items():
        if isinstance(out.get(k), dict) and isinstance(v, dict):
            out[k] = _jq_merge(out[k], v)
        else:
            out[k] = v
    return out


def _alt(v, default=""):
    """jq's `v // default`."""
    return default if v is None or v is False else v


_JQ_ESC = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r",
           "\t": "\\t"}


def _jq_str(s: str) -> str:
    out = []
    for c in s:
        e = _JQ_ESC.get(c)
        if e is not None:
            out.append(e)
        elif ord(c) < 0x20 or ord(c) == 0x7F:
            out.append(f"\\u{ord(c):04x}")
        else:
            out.append(c)
    return '"' + "".join(out) + '"'


def _jq_dump(v, indent: int | None = None, level: int = 0) -> str:
    """V as jq prints it: compact (`-c`, `tostring`) or with INDENT."""
    if v is None:
        return "null"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, _Num):
        return v.text
    if isinstance(v, str):
        return _jq_str(v)
    if isinstance(v, (dict, list)):
        items = list(v.items()) if isinstance(v, dict) else list(v)
        if not items:
            return "{}" if isinstance(v, dict) else "[]"
        open_, close = ("{", "}") if isinstance(v, dict) else ("[", "]")

        def one(item) -> str:
            if isinstance(v, dict):
                k, x = item
                sep = ": " if indent is not None else ":"
                return _jq_str(k) + sep + _jq_dump(x, indent, level + 1)
            return _jq_dump(item, indent, level + 1)
        if indent is None:
            return open_ + ",".join(one(x) for x in items) + close
        pad = " " * (indent * (level + 1))
        return (open_ + "\n" + ",\n".join(pad + one(x) for x in items) + "\n"
                + " " * (indent * level) + close)
    return str(v)


def _tostring(v) -> str:
    """jq's `tostring` and `"\\(v)"`."""
    return v if isinstance(v, str) else _jq_dump(v)


def _raw(v) -> str:
    """V as `jq -r` prints it (without its newline)."""
    return v if isinstance(v, str) else _jq_dump(v, indent=2)


def _cntrl(s: str) -> bool:
    """jq's `test("[[:cntrl:]]")`: category Cc."""
    return any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in s)


_WS = "\t\n\v\f\r \x85\xa0          " \
      "      　"


# ── C strptime, as jq's `strptime("%a %b %d %H:%M:%S %Y") | mktime` ──────

_DAYS = [("sunday", "sun"), ("monday", "mon"), ("tuesday", "tue"), ("wednesday", "wed"),
         ("thursday", "thu"), ("friday", "fri"), ("saturday", "sat")]
_MONTHS = [("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"),
           ("may", "may"), ("june", "jun"), ("july", "jul"), ("august", "aug"),
           ("september", "sep"), ("october", "oct"), ("november", "nov"), ("december", "dec")]
_C_SPACE = " \t\n\v\f\r"


def _ctime_epoch(s: str) -> int | None:
    """glibc's strptime of a ctime, then timegm; None where jq's would fail."""
    pos = 0
    n = len(s)

    def name(table) -> int | None:
        nonlocal pos
        low = s[pos:].lower()
        for i, (full, abbr) in enumerate(table):
            for cand in (full, abbr):
                if low.startswith(cand):
                    pos += len(cand)
                    return i
        return None

    def number(lo: int, hi: int, width: int) -> int | None:
        nonlocal pos
        while pos < n and s[pos] in _C_SPACE:
            pos += 1
        if pos >= n or not "0" <= s[pos] <= "9":
            return None
        val, left = 0, width
        while True:
            val = val * 10 + ord(s[pos]) - 48
            pos += 1
            left -= 1
            if not (left > 0 and val * 10 <= hi and pos < n and "0" <= s[pos] <= "9"):
                break
        return val if lo <= val <= hi else None

    def space() -> None:
        nonlocal pos
        while pos < n and s[pos] in _C_SPACE:
            pos += 1

    def char(c: str) -> bool:
        nonlocal pos
        if pos < n and s[pos] == c:
            pos += 1
            return True
        return False

    if name(_DAYS) is None:
        return None
    space()
    month = name(_MONTHS)
    if month is None:
        return None
    space()
    day = number(1, 31, 2)
    if day is None:
        return None
    space()
    hour = number(0, 23, 2)
    if hour is None or not char(":"):
        return None
    minute = number(0, 59, 2)
    if minute is None or not char(":"):
        return None
    sec = number(0, 61, 2)
    if sec is None:
        return None
    space()
    year = number(0, 9999, 4)
    if year is None:
        return None
    if pos < n and s[pos] not in _C_SPACE:
        return None
    return _timegm(year, month + 1, day, hour, minute, sec)


def _timegm(year: int, month: int, day: int, hour: int, minute: int, sec: int) -> int:
    """timegm(3), proleptic Gregorian, a day past the month's end carried."""
    y = year - (month <= 2)
    era = (y if y >= 0 else y - 399) // 400
    yoe = y - era * 400
    mp = (month + 9) % 12
    doy = (153 * mp + 2) // 5
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    days = era * 146097 + doe - 719468 + day - 1
    return days * 86400 + hour * 3600 + minute * 60 + sec


def _epoch(text: str) -> int | None:
    """The script's jq `epoch`: runs of spaces folded, one space trimmed each
    end, then the ctime."""
    s = re.sub(" +", " ", text)
    s = re.sub("^ | $", "", s)
    return _ctime_epoch(s)


class _LiveError(Exception):
    """The live-session reader could not LOOK (the script's non-zero return)."""


class _JqError(_LiveError):
    """The live-session jq program stopped with an error; its message is jq's
    (the script lets that jq's stderr through)."""


def _jq_trunc(text: str) -> str:
    """A value's dump as jq 1.8.2 cuts it in an error message (measured): a
    dump of at most 29 bytes is whole; a longer number keeps 26 bytes, then
    "..."; a longer array or object keeps the bytes before the character
    holding byte 25, then "..." and its closing bracket."""
    b = text.encode("utf-8", "surrogateescape")
    if len(b) <= 29:
        return text
    if text[0] not in "[{":
        return b[:26].decode("utf-8", "surrogateescape") + "..."
    cut = 25
    while cut > 0 and (b[cut] & 0xC0) == 0x80:
        cut -= 1
    return b[:cut].decode("utf-8", "surrogateescape") + "..." + text[-1]


def _jq_kind(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, str):
        return "string"
    if isinstance(v, dict):
        return "object"
    if isinstance(v, list):
        return "array"
    return "number"


_TICKS = re.compile(r"^[0-9]{1,20}$")
#: A Windows FILETIME procStart (17-20 digits); _windows_started is in the same unit.
_FILETIME = re.compile(r"^[0-9]{17,20}$")


def _claimed(start, btime: str, hz: str):
    """The script's jq `claimed`: a procStart as epoch seconds, or None.
    Raises _JqError with jq's own words where that jq stops."""
    if not isinstance(start, str):
        raise _JqError(f"{_jq_kind(start)} ({_jq_trunc(_jq_dump(start))}) cannot be "
                       "matched, as it is not a string")
    if _FILETIME.search(start):
        # Claude Code for Windows: a FILETIME, 100 ns steps since 1601-01-01 UTC.
        # Clock ticks this long would be a machine up for millions of years.
        return float(int(start) // 10_000_000 - 11_644_473_600)
    if _TICKS.search(start):
        if btime and hz:
            if not start.isdigit():
                raise _JqError(f"string ({_jq_trunc(_jq_dump(start))}) cannot be parsed "
                               "as a number")
            return float(btime) + float(int(float(start) / float(hz) // 1))
        return None
    return _epoch(start)


# ── the Windows process table ─────────────────────────────────────────────

def _windows_started(pid_text: str) -> int | None:
    """When the process PID_TEXT started, in epoch seconds; None when it is
    not running or cannot be asked. Windows only."""
    if not pid_text.isdigit():
        return None
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    pid = int(pid_text)
    if not 0 < pid <= 0xFFFFFFFF:
        return None
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        return ticks // 10_000_000 - 11_644_473_600
    finally:
        kernel32.CloseHandle(handle)


# ── the run ───────────────────────────────────────────────────────────────

class _Gen:
    """One run: the script's globals, its functions as methods."""

    def __init__(self) -> None:
        self.started = int(time.time())          # $SECONDS counts from here
        self.utf8 = _utf8_locale()
        self.home = self._home()
        self.state_override = _env("SESSIONMAIL_HOME")
        self.state_old = f"{self.home}/.sessionmail"
        self.state_new = f"{self.home}/.sessionkit/mail/state"
        self.seats_leaf = self.state_leaf("seats")
        self.sessions_leaf = self.state_leaf("sessions")
        cfg = _env("CLAUDE_CONFIG_DIR") or f"{self.home}/.claude"
        self.sidecar_dir = _env("SESSION_SIDECAR_DIR") or f"{cfg}/sessions"
        self.seats_settings = ""
        self.sessions_settings = ""
        self.host = ""
        self.out = ""
        self.print_ = False
        self.do_postmap = True
        self.do_valias = True
        self.print_valias = False
        self.valias_only = False
        self.valias_static = ""
        self.no_fqdn = False
        self.fqdn = ""
        self.mail_root = ""
        self.plus_rows_args: list[str] = []
        self.sub_box_args: list[str] = []
        # valias counters (the script's VALIAS_*)
        self.valias_rc = 0
        self.valias_live = 0
        self.valias_skipped = 0
        self.valias_withheld = 0
        self.valias_static_n = 0
        self.valias_plus = 0
        self.valias_plus_refused = 0
        self.valias_addr_unread = 0
        self.valias_addr_old = 0
        self.valias_subs = 0
        self.valias_subs_skipped = 0
        self.subs_skipped_list = ""
        self.valias_refusal = ""
        self.valias_json: list | None = None
        self.valias_self_refused = False

    @staticmethod
    def _home() -> str:
        home = os.environ.get("HOME")
        if home is not None:
            return home
        if os.name == "nt":
            return os.path.expanduser("~")
        # bash's `set -u` stops at the first $HOME it reads, with exit 1.
        _err(f"{PROG}: HOME: unbound variable\n")
        raise _Exit(1)

    # -- leaves --------------------------------------------------------------

    def state_leaf(self, leaf: str) -> str:
        """state_leaf LEAF: the folder sessionmail's state leaf is read from."""
        if self.state_override:
            return f"{self.state_override}/{leaf}"
        old, new = f"{self.state_old}/{leaf}", f"{self.state_new}/{leaf}"
        if _isdir(old) and not _same(old, new):
            return old
        return new

    @staticmethod
    def _rule_leaf(old: str, new: str, fresh: str) -> str:
        """tools_rule_leaf OLD NEW old|new."""
        if _isdir(old) and not _same(old, new):
            return old
        if _isdir(new):
            return new
        return new if fresh == "new" else old

    @staticmethod
    def _leaf_of(leaf: str, out: str) -> str:
        """tools_leaf_of LEAF JSON: the leaf's path in the verb's answer."""
        try:
            values = _jq_values(_b(out))
        except _JSONError as e:
            values, broken = e.values, True
        else:
            broken = False
        lines = []
        for v in values:
            if v is None:
                continue
            if not isinstance(v, dict):
                broken = True
                break
            entry = v.get(leaf)
            if not isinstance(entry, dict):
                continue
            if entry.get("source") not in ("override", "old", "new", "fresh-old", "fresh-new"):
                continue
            path = entry.get("path")
            if isinstance(path, str) and os.path.isabs(path):
                lines.append(path)
        del broken
        return _strip_nl("".join(p + "\n" for p in lines))

    def tools_settings(self) -> None:
        """tools_settings: SEATS_SETTINGS and SESSIONS_SETTINGS."""
        seats = sessions = ""
        session = _which("session")
        if session:
            rc, out = _session_path() or _run([session, "path", "--json"], stdin=subprocess.DEVNULL)
            if rc == 0:
                out = _strip_nl(out)
                seats = self._leaf_of("seats", out)
                sessions = self._leaf_of("sessions", out)
        root, state = f"{self.home}/.session", f"{self.home}/.sessionkit/tools/state"
        fresh = "old" if _isdir(root) and not _same(root, state) else "new"
        if not seats:
            seats = self._rule_leaf(f"{root}/seats", f"{state}/seats", fresh)
        if not sessions:
            over = _env("SESSIONS_DIR")
            if over:
                sessions = _tilde(over, self.home, bare=False)
            else:
                sessions = self._rule_leaf(f"{root}/sessions", f"{state}/sessions", fresh)
        self.seats_settings, self.sessions_settings = seats, sessions

    # -- arguments ----------------------------------------------------------

    def parse(self, argv: list[str]) -> None:
        args = list(argv)
        while args:
            a = args[0]

            def value() -> str:
                if len(args) < 2:
                    raise _Exit(1)                     # `shift 2` past the end, under set -e
                v = args[1]
                del args[:2]
                return v
            if a == "--host":
                self.host = value()
            elif a == "--root":
                self.mail_root = value()
            elif a == "--out":
                self.out = value()
            elif a == "--print":
                self.print_ = True
                del args[0]
            elif a == "--no-postmap":
                self.do_postmap = False
                del args[0]
            elif a == "--print-valias":
                self.print_valias = True
                del args[0]
            elif a == "--no-valias":
                self.do_valias = False
                del args[0]
            elif a == "--valias-only":
                self.valias_only = True
                del args[0]
            elif a == "--valias-static":
                self.valias_static = value()
            elif a == "--no-fqdn":
                self.no_fqdn = True
                del args[0]
            elif a == "--plus-rows":
                if len(args) < 3:
                    _die("--plus-rows needs ADDRESS SID")
                self.plus_rows_args = [args[1], args[2]]
                del args[:3]
            elif a == "--subscription-box":
                if len(args) < 2:
                    _die("--subscription-box needs STORED")
                self.sub_box_args = [args[1]]
                del args[:2]
            elif a == "--state-leaf":
                if len(args) < 2:
                    _die("--state-leaf needs seats or sessions")
                if args[1] not in ("seats", "sessions"):
                    _die(f"--state-leaf reads seats or sessions, not '{args[1]}'")
                _out(self.state_leaf(args[1]))
                raise _Exit(0)
            elif a == "--tools-leaf":
                if len(args) < 2:
                    _die("--tools-leaf needs seats or sessions")
                self.tools_settings()
                if args[1] == "seats":
                    _out(self.seats_settings)
                elif args[1] == "sessions":
                    _out(self.sessions_settings)
                else:
                    _die(f"--tools-leaf reads seats or sessions, not '{args[1]}'")
                raise _Exit(0)
            elif a == "--capabilities":
                _out(CAPABILITIES)
                raise _Exit(0)
            elif a in ("-h", "--help"):
                _out(_help())
                raise _Exit(0)
            else:
                _die(f"unknown argument: {a} (try --help)")

    # -- setup ----------------------------------------------------------------

    def setup(self) -> None:
        if self.valias_only and not self.do_valias:
            _die("--valias-only with --no-valias would generate nothing")
        if (self.no_fqdn and not self.print_ and not self.print_valias
                and not self.plus_rows_args and not self.sub_box_args):
            _die("--no-fqdn is for --print, --print-valias and --plus-rows only - nothing "
                 "written; a postfix map with no FQDN rows bounces mail addressed to "
                 "<name>@<host>.<tailnet>")
        if not self.host:
            self.host = socket.gethostname().split(".")[0]
        if not self.mail_root:
            self.mail_root = _tilde(_env("SESSIONMAIL_ROOT"), self.home, bare=True)
        if not self.mail_root:
            message = _which("message")
            if message:
                rc, out = _run([message, "path", "--root"])
                self.mail_root = _strip_nl(out) if rc == 0 else ""
        if not self.mail_root:
            self.mail_root = f"{self.home}/.sessionkit/mail"
        root = self.mail_root
        self.boxes_name = ("agents" if not _isdir(f"{root}/stores") and _isdir(f"{root}/agents")
                           else "stores")
        if not self.sub_box_args and not self.no_fqdn:
            suffix = _suffix()
            if suffix is None:
                _err(f"{PROG}: error: no MagicDNS suffix - nothing written; set "
                     "MAGICDNS_SUFFIX, or install/start tailscale\n")
                raise _Exit(4)
            self.fqdn = f"{self.host}.{suffix}"
        self.agents_dir = f"{root}/{self.boxes_name}"
        self.vmailbox = self.out or DEFAULT_MAP
        self.state_dir = _dirname(self.vmailbox)
        self.valias = f"{self.state_dir}/valias"
        if not self.valias_static:
            self.valias_static = f"{root}/.postfix/valias.static"
        self.tools_settings()
        self.awk_host = _awk_var(self.host)
        self.awk_fqdn = _awk_var(self.fqdn)

    # -- the mailbox map ------------------------------------------------------

    def generate(self) -> str:
        """generate(): the mailbox map text."""
        if not _isdir(self.agents_dir):
            return ""
        recs = []
        for name in _glob(self.agents_dir, dirs=True):
            d = f"{self.agents_dir}/{name}/"
            if _isfile(d + STORE_MARKER):
                for sub in _glob(d, dirs=True):
                    if sub in ("new", "cur", "tmp"):
                        continue
                    recs.append(f"nested\t{name}\t{sub}")
                if _isdir(d + "new") and _isdir(d + "cur") and _isdir(d + "tmp"):
                    recs.append(f"flat\t\t{name}")
                continue
            recs.append(f"flat\t\t{name}")
        host, fqdn, boxes = self.awk_host, self.awk_fqdn, self.boxes_name
        rows = []
        for line in "\n".join(recs).split("\n") if recs else []:
            f = line.split("\t")
            f += [""] * (3 - len(f))
            kind, store, name = f[0], _san(f[1], self.utf8), _san(f[2], self.utf8)
            if name in ("", ".", ".."):
                continue
            if kind == "nested":
                if store in ("", ".", ".."):
                    continue
                path = f"{boxes}/{store}/{name}/"
            else:
                path = f"{boxes}/{name}/"
            rows.append(f"{name}@{host}\t{path}")
            if fqdn != "":
                rows.append(f"{name}@{fqdn}\t{path}")
        return "".join(r + "\n" for r in _c_sorted(set(rows)))

    # -- valias: plus rows ------------------------------------------------------

    def plus_rows(self, addr: str, sid: str) -> list[str] | None:
        """plus_rows ADDRESS SID: the rows, or None where it refuses (3)."""
        addr = _strip_nl(_ascii_lower(addr))
        if addr == "" or re.search(r"[^a-z0-9_.+-]", addr):
            return None
        if sid == "" or sid.startswith(".") or re.search(r"[^a-z0-9_.-]", sid):
            return None
        base, plus, ext = addr.partition("+")
        if not plus or not base or not ext or "+" in ext:
            return None
        rows = [f"{addr}@{self.host}\t{base}@{self.host}", f"{addr}@{self.host}\t{sid}@{self.host}"]
        if self.fqdn:
            rows += [f"{addr}@{self.fqdn}\t{base}@{self.fqdn}",
                     f"{addr}@{self.fqdn}\t{sid}@{self.fqdn}"]
        return rows

    # -- valias: subscriptions --------------------------------------------------

    def sub_skip(self, path: str, why: str) -> None:
        shown = path
        for leaf in (self.seats_leaf, self.sessions_leaf):
            if shown.startswith(leaf + "/"):
                head = leaf.rsplit("/", 1)[0] if "/" in leaf else leaf
                if shown.startswith(head + "/"):
                    shown = shown[len(head) + 1:]
                break
        self.valias_subs_skipped += 1
        if self.valias_subs_skipped <= SUBS_SHOWN_MAX:
            sep = "; " if self.subs_skipped_list else ""
            self.subs_skipped_list = f"{self.subs_skipped_list}{sep}{shown} ({why})"
        elif self.valias_subs_skipped == SUBS_SHOWN_MAX + 1:
            self.subs_skipped_list += (f"; and more (only the first {SUBS_SHOWN_MAX} "
                                       "are named)")

    @staticmethod
    def sub_decode(stored: str) -> tuple[str | None, str]:
        """sub_decode STORED: (box, "") or (None, why)."""
        if stored == "":
            return None, "not a stored box: an empty name"
        if any(not 0x20 <= ord(c) <= 0x7E for c in stored):
            return None, "not a stored box: not ASCII, or a control character"
        if " " in stored:
            return None, "not a stored box: white space or a control character"
        box = stored.replace("--", "/")
        for seg in box.split("/"):
            if seg == "":
                return None, "not a stored box: an empty part between slashes"
            if seg.startswith("."):
                return None, "not a stored box: a part starts with '.'"
            if seg.startswith("-") or seg.endswith("-"):
                return None, "not a stored box: a part starts or ends with '-'"
        return box, ""

    def sub_address(self, stored: str) -> tuple[str | None, str]:
        """sub_address STORED: (address local part, "") or (None, why)."""
        box, why = self.sub_decode(stored)
        if box is None:
            return None, why
        if any(c not in SUB_CHARS and c not in "/+-" for c in box):
            return None, "not an address: a character postfix would not keep"
        if box.count("/") >= 2:
            return None, "no address: more than one '/'"
        if "/" in box:
            store, _, project = box.partition("/")
            if "+" in store + project:
                return None, "no address: a '+' in a store or project"
            if (not _isfile(f"{self.agents_dir}/{store}/{STORE_MARKER}")
                    or not _isdir(f"{self.agents_dir}/{store}/{project}")):
                return None, f"no address: {store} is not a store dir holding {project}"
            return project, ""
        if "+" in box:
            base, _, ext = box.partition("+")
            if not base or not ext or "+" in ext:
                return None, "not <base>+<ext>"
            if ext.lower() == "memory" and ext.isascii():
                return None, "a +memory address: claimed by the box alone, never subscribed"
        return box, ""

    def sub_folder(self, rank: int, owner: str, folder: str, recs: list[str],
                   unconverted: str = "") -> None:
        if not (_exists(folder) or _islink(folder)):
            return
        if not _isdir(folder) or not _access(folder, os.R_OK) or not _access(folder, os.X_OK):
            self.sub_skip(folder, "cannot read the folder")
            return
        for name in _glob(folder):
            f = f"{folder}/{name}"
            if not (_exists(f) or _islink(f)):
                continue
            if _isdir(f):
                self.sub_skip(f, "a folder, not a subscription file")
                continue
            if not _isfile(f):
                self.sub_skip(f, "not a regular file (a dangling link, a fifo?)")
                continue
            if not _access(f, os.R_OK):
                self.sub_skip(f, "cannot read the file, so cannot rule out a saved query")
                continue
            try:
                with open(native(f), "rb") as fh:
                    data = fh.read()
            except OSError:
                data = b""
            if any(line.lstrip(b" \t\n\v\f\r").startswith(b"query:")
                   for line in data.split(b"\n")):
                self.sub_skip(f, "an old saved query (its body has a query: line), "
                                 "not a subscription")
                continue
            if unconverted:
                self.sub_skip(f, unconverted)
                continue
            addr, why = self.sub_address(name)
            if addr is None:
                self.sub_skip(f, why)
                continue
            recs.append(f"U\t{addr}\t{rank}\t{owner}\t{f}")

    def maildir_rows(self) -> set[str]:
        """`find AGENTS_DIR -mindepth 2 -maxdepth 3 -name new -type d`, read as
        sub_resolve's awk reads it: the box paths, lower-cased."""
        found = []
        top = self.agents_dir

        def kids(rel: str) -> list[tuple[str, bool, bool]]:
            try:
                with os.scandir(native(f"{top}/{rel}" if rel else top)) as it:
                    return [(e.name, e.is_dir(follow_symlinks=False), e.is_symlink())
                            for e in it]
            except OSError:
                return []
        for name, is_dir, _link in kids(""):
            if not is_dir:
                continue
            for sub, sub_dir, _ in kids(name):
                if not sub_dir:
                    continue
                if sub == "new":
                    found.append(f"{top}/{name}/{sub}")
                for leaf, leaf_dir, _ in kids(f"{name}/{sub}"):
                    if leaf == "new" and leaf_dir:
                        found.append(f"{top}/{name}/{sub}/{leaf}")
        root = _awk_var(self.mail_root + "/")
        out = set()
        for line in found:
            if line.startswith(root):
                r = line[len(root):]
                if r.endswith("new"):
                    r = r[:-3]
                out.add(_awk_lower(r, self.utf8))
        return out

    def sub_resolve(self, recs: list[str]) -> list[str]:
        """sub_resolve: the records whose box resolves, without their path."""
        if not recs:
            return []
        maildir = self.maildir_rows()
        suf = "@" + self.awk_host
        ok = set()
        for line in self.generate().split("\n"):
            if not line:
                continue
            f = line.split("\t")
            k, path = f[0], (f[1] if len(f) > 1 else "")
            if len(k) > len(suf) and k.endswith(suf) and path in maildir:
                ok.add(k[:-len(suf)])
        good, bad = [], []
        for line in "\n".join(recs).split("\n"):
            f = line.split("\t")
            f += [""] * (5 - len(f))
            box = _awk_lower(f[1], self.utf8)
            p = box.find("+")
            base = box[:p] if p >= 0 else box
            if box in ok or base in ok:
                good.append(f"{f[0]}\t{f[1]}\t{f[2]}\t{f[3]}")
            else:
                bad.append(f[4])
        for path in bad:
            self.sub_skip(path, "the box does not resolve: no maildir in the mailbox map for "
                                "it or its base")
        return good

    @staticmethod
    def layer_files(settings: str) -> list[str]:
        files = []
        if _isfile(f"{settings}/mail.json"):
            files.append(f"{settings}/mail.json")
        for name in _glob(f"{settings}/mail.d", suffix=".json"):
            f = f"{settings}/mail.d/{name}"
            if _isfile(f):
                files.append(f)
        return files

    @staticmethod
    def _layer(files: list[str]) -> list[tuple[str, object]] | None:
        """Every (file, value) of a layer, or None when one cannot be read."""
        pairs = []
        try:
            for f in files:
                pairs += [(f, v) for v in _jq_read(f)]
        except _JSONError:
            return None
        return pairs

    def layer_records(self, recs: list[str], rank: int, owner: str, settings: str,
                      what: str) -> None:
        files = self.layer_files(settings)
        if not files:
            return
        src = f"{settings}/mail.json"
        pairs = self._layer(files)
        if pairs is None or not all(isinstance(v, dict) for _, v in pairs):
            self.sub_skip(src, f"the {what}'s settings cannot be read (not JSON, or not a "
                               "JSON object)")
            return
        merged: dict = {}
        for _, v in pairs:
            merged = _jq_merge(merged, v)
        subs = _alt(merged.get("subscriptions"), {})
        lines = []
        if isinstance(subs, dict):
            for k, v in subs.items():
                if v is not True:
                    continue
                f = [p for p, x in pairs
                     if isinstance(x.get("subscriptions"), dict) and k in x["subscriptions"]][-1]
                lines.append(("!" if _cntrl(k) else k) + "\t" + f)
        text = _strip_nl("".join(x + "\n" for x in lines))
        for line in text.split("\n"):
            if not line:
                continue
            box, tab, rest = line.partition("\t")
            src = rest if tab else line
            if box == "!":
                self.sub_skip(src, "a subscriptions key with a control character")
                continue
            if "--" in box:
                self.sub_skip(f"{src}#{box}", "holds '--', which would read back as '/'")
                continue
            addr, why = self.sub_address(box.replace("/", "--"))
            if addr is None:
                self.sub_skip(f"{src}#{box}", why)
                continue
            recs.append(f"U\t{addr}\t{rank}\t{owner}\t{src}#{box}")

    def seat_map_records(self, recs: list[str]) -> None:
        for owner in _glob(self.seats_settings, dirs=True):
            d = f"{self.seats_settings}/{owner}/"
            if "+" not in owner and "." not in owner:
                continue
            if any(c not in SUB_CHARS and c not in "+-" for c in owner):
                self.sub_skip(d[:-1], "not a seat name postfix would keep")
                continue
            self.layer_records(recs, 1, owner, f"{d}settings", "seat")

    def layer_address(self, settings: str) -> tuple[int, str]:
        """layer_address SETTINGS: (0, address), (1, "") for none, (2, "") unread."""
        files = self.layer_files(settings)
        if not files:
            return 1, ""
        pairs = self._layer(files)
        if pairs is None or not all(isinstance(v, dict) for _, v in pairs):
            return 2, ""
        merged: dict = {}
        for _, v in pairs:
            merged = _jq_merge(merged, v)
        addr = merged.get("address")
        if not isinstance(addr, str):
            return 1, ""
        addr = addr.lstrip(_WS).rstrip(_WS)
        if addr == "":
            return 1, ""
        addr = "!" if _cntrl(addr) else _ascii_lower(addr)
        addr = _strip_nl(addr)
        return (0, addr) if addr else (1, "")

    def subscription_records(self, recs: list[str], sids: list[str]) -> None:
        self.seat_map_records(recs)
        for owner in _glob(self.seats_leaf, dirs=True):
            d = f"{self.seats_leaf}/{owner}/"
            if any(c not in SUB_CHARS and c not in "+-" for c in owner):
                self.sub_skip(d[:-1], "not a seat name postfix would keep")
                continue
            if "+" in owner or "." in owner:
                self.sub_folder(1, owner, f"{d}subscriptions", recs, SUB_NOT_CONVERTED)
            else:
                self.sub_folder(1, owner, f"{d}subscriptions", recs)
        for sid in sids:
            d = f"{self.sessions_leaf}/{sid}/subscriptions"
            if any(c not in SUB_CHARS and c != "-" for c in sid):
                if (_exists(f"{self.sessions_settings}/{sid}/settings") or _exists(d)
                        or _islink(d)):
                    self.sub_skip(f"{self.sessions_settings}/{sid}",
                                  "not a session id postfix would keep")
                continue
            self.layer_records(recs, 2, sid, f"{self.sessions_settings}/{sid}/settings",
                               "session")
            self.sub_folder(2, sid, d, recs, SUB_NOT_CONVERTED_SESSION)

    # -- valias: the live list --------------------------------------------------

    def valias_refuse(self, reason: str) -> None:
        self.valias_refusal = ("⚠ valias NOT regenerated — the previous alias map stays in "
                               f"force: {reason}")
        _err(f"{PROG}: {self.valias_refusal}\n")
        self.valias_rc = 3
        if self.print_valias:
            return
        d = f"{self.mail_root}/.state"
        try:
            os.makedirs(native(d), exist_ok=True)
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            with open(native(f"{d}/regen-failures.log"), "ab") as f:
                f.write(_b(f"{stamp}\tvalias\tREFUSED\t{reason}\n"))
        except OSError:
            pass

    def sidecar_read(self, f: str) -> list[dict]:
        def parse() -> tuple[bool, list[dict]]:
            try:
                values = _jq_read(f)
            except _JSONError:
                return False, []
            return True, [{"pid": _tostring(v.get("pid")),
                           "sid": _alt(v.get("sessionId")),
                           "agent": _alt(v.get("agent")),
                           "start": _alt(v.get("procStart"))}
                          for v in values if isinstance(v, dict)]
        ok, cars = parse()
        if not ok or (not cars and not _nonempty(f)):
            time.sleep(SIDECAR_REREAD_PAUSE)
            ok, cars = parse()
            if not ok or (not cars and not _nonempty(f)):
                if _exists(f):
                    _err(f"{PROG}: sidecar {f} could not be read twice (empty, or not JSON) - "
                         "its session is not counted live in this run, and its rows are not "
                         "written\n")
                return []
        return cars

    def _ps_table(self, cars: list[dict]) -> dict[str, int | None]:
        """pid -> start epoch: `ps` on POSIX, the kernel on Windows."""
        if os.name == "nt":
            return {c["pid"]: _windows_started(c["pid"]) for c in cars}
        ps = _which("ps")
        if not ps:
            raise _LiveError("no ps")
        rc, out = _run([ps, "-axo", "pid=,lstart="],
                       env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
        out = _strip_nl(out)
        if rc != 0 or not out:
            raise _LiveError("ps failed")
        started: dict[str, int | None] = {}
        for line in out.split("\n"):
            m = re.match(rf"^[{_WS}]*([0-9]+)[{_WS}]+(.*[^{_WS}])[{_WS}]*$", line)
            if m:
                started[m.group(1)] = _epoch(m.group(2))
        return started

    def live_sessions(self) -> list[dict]:
        """live_sessions_json: one {session_id, agent} per LIVE session."""
        if not _isdir(self.sidecar_dir):
            raise _LiveError("no sidecar dir")
        if os.name != "nt":
            started = self._ps_table([])
        btime = hz = ""
        try:
            with open("/proc/stat", "rb") as fh:
                for raw in fh:
                    f = raw.split()
                    if f and f[0] == b"btime":
                        btime = f[1].decode("ascii", "replace") if len(f) > 1 else ""
                        break
        except OSError:
            btime = ""
        if not btime.isdigit() or not btime.isascii():
            btime = ""
        try:
            hz = str(os.sysconf("SC_CLK_TCK")) if hasattr(os, "sysconf") else ""
        except (ValueError, OSError):
            hz = ""
        if not hz.isdigit() or hz == "0":
            hz = ""
        cars = []
        for name in _glob(self.sidecar_dir, suffix=".json"):
            f = f"{self.sidecar_dir}/{name}"
            if _isfile(f):
                cars += self.sidecar_read(f)
        if os.name == "nt":
            started = self._ps_table(cars)
        live = []
        for c in cars:
            if (isinstance(c["sid"], str) and c["sid"] == "") or \
                    (isinstance(c["start"], str) and c["start"] == ""):
                continue
            t = started.get(c["pid"])
            try:
                s = _claimed(c["start"], btime, hz)
            except _JqError as e:
                # The script pipes one line per car into `jq -s`; jq names the
                # line it stopped at, which is the last one.
                _err(f"jq: error (at <stdin>:{len(cars)}): {e}\n")
                raise
            if t is not None and s is not None and abs(t - s) <= 2:
                live.append({"session_id": c["sid"], "agent": c["agent"]})
        return live

    # -- valias -------------------------------------------------------------------

    def generate_valias(self) -> str | None:
        """generate_valias: the alias map text, or None after a refusal."""
        try:
            live = self.live_sessions()
        except _LiveError:
            self.valias_refuse("could not read the live sessions (no sidecar dir "
                               f"{self.sidecar_dir}, or 'ps' failed)")
            return None
        self.valias_json = live
        me = _env("CLAUDE_CODE_SESSION_ID")
        if me and not any(isinstance(c["session_id"], str) and c["session_id"] == me
                          for c in live):
            self.valias_refuse(f"run inside session {me} but the sidecars in "
                               f"{self.sidecar_dir} do not show it live — the list is not "
                               "trustworthy and an empty-ish map would switch every "
                               "seat->session copy off")
            self.valias_self_refused = True
            return None
        rec: list[str] = []
        # DYNAMIC records: one per live session with a box whose seat word is a box.
        pairs = [f"{_tostring(c['agent'])}\t{_tostring(c['session_id'])}" for c in live
                 if _alt(c["session_id"]) != "" and _alt(c["agent"]) != ""]
        lines = "".join(p + "\n" for p in pairs).split("\n")[:-1]
        withheld_list, withheld_word, withheld_n = "", "", 0
        for line in _c_sorted(set(lines)):
            s = line.lstrip("\t")
            seat, tab, sid = s.partition("\t")
            sid = sid.strip("\t") if tab else ""
            if sid == "" or "/" in sid or ".." in sid or sid.startswith("."):
                continue
            if not _isdir(f"{self.agents_dir}/{sid}"):
                self.valias_skipped += 1
                continue
            box = re.sub(r"[^a-z0-9_.-]", "", _ascii_lower(seat))
            if seat == "" or "/" in seat or ".." in seat or seat.startswith("."):
                box = ""
            if box == "" or "/" in box or ".." in box or box.startswith("."):
                box = ""
            if box and _isdir(f"{self.agents_dir}/{box}/new"):
                rec.append(f"D\t{seat}\t{sid}")
                self.valias_live += 1
                continue
            self.valias_withheld += 1
            if seat == withheld_word:
                withheld_n += 1
            else:
                if withheld_n > 0:
                    withheld_list += f" {withheld_word}={withheld_n}"
                withheld_word, withheld_n = seat, 1
        if withheld_n > 0:
            withheld_list += f" {withheld_word}={withheld_n}"
        if self.valias_withheld > 0:
            _err(f"{PROG}: withheld {self.valias_withheld} seat record(s) whose seat word is "
                 f"not itself a box ({self.boxes_name}/<word>/new) - no <word>@ row written, "
                 f"word=sessions:{withheld_list}\n")
        # The session ids, as `jq -r '.[] | (.session_id // "")' | sort -u` lists them.
        sid_text = "".join(_raw(_alt(c["session_id"])) + "\n" for c in live)
        sids = _c_sorted(set(sid_text.split("\n")[:-1]))
        refused_list = unread_list = old_list = ""
        for sid in sids:
            if sid == "" or "/" in sid or ".." in sid or sid.startswith("."):
                continue
            if not _isdir(f"{self.agents_dir}/{sid}"):
                continue
            rc, addr = self.layer_address(f"{self.sessions_settings}/{sid}/settings")
            if rc == 2:
                self.valias_addr_unread += 1
                unread_list += f" {sid}"
                continue
            if rc != 0:
                if _exists(f"{self.sessions_leaf}/{sid}/address"):
                    self.valias_addr_old += 1
                    old_list += f" {sid}"
                continue
            rows = self.plus_rows(addr, sid)
            if rows is not None:
                rec += [f"A\t{r}" for r in rows]
                self.valias_plus += 1
            else:
                self.valias_plus_refused += 1
                refused_list += f" {sid}={addr}"
        if self.valias_plus_refused > 0:
            _err(f"{PROG}: plus_rows refused {self.valias_plus_refused} declared address(es) "
                 f"that are not <base>+<ext> - no row written:{refused_list}\n")
        if self.valias_addr_unread > 0:
            _err(f"{PROG}: {self.valias_addr_unread} session layer(s) could not be read "
                 "(settings/mail.json not JSON, or not a JSON object) - no plus row "
                 f"written:{unread_list}\n")
        if self.valias_addr_old > 0:
            _err(f"{PROG}: {self.valias_addr_old} session(s) with an old address file, never "
                 "converted - no plus row written; `pager settings migrate` (or the "
                 f"session's next `pager listen`) moves it:{old_list}\n")
        live_boxed = [sid for sid in sids
                      if not (sid == "" or "/" in sid or ".." in sid or sid.startswith("."))
                      and _isdir(f"{self.agents_dir}/{sid}")]
        subs: list[str] = []
        self.subscription_records(subs, live_boxed)
        ok = self.sub_resolve(subs)
        self.valias_subs = len(ok)
        rec += _c_sorted(set(ok))
        if self.valias_subs_skipped > 0:
            _err(f"{PROG}: subscriptions: skipped {self.valias_subs_skipped} subscription "
                 f"file(s), never written: {self.subs_skipped_list}\n")
        if _access(self.valias_static, os.R_OK) and not _isdir(self.valias_static):
            try:
                with open(native(self.valias_static), "rb") as fh:
                    data = fh.read().decode(_ENC, _ERRS)
            except OSError:
                data = ""
            if data:
                body = data[:-1] if data.endswith("\n") else data
                rec += [f"S\t{line}" for line in body.split("\n")]
        return self.union(rec)

    def union(self, rec: list[str]) -> str:
        """The KEY UNION awk: the alias map text; sets VALIAS_STATIC_N."""
        host, fqdn, utf8 = self.awk_host, self.awk_fqdn, self.utf8
        dests: dict[str, list[str]] = {}
        seen: set[tuple[str, str]] = set()

        def add(k: str, d: str) -> None:
            if k == "" or d == "":
                return
            if (k, d) in seen:
                return
            seen.add((k, d))
            dests.setdefault(k, []).append(d)

        def fq(n: str) -> str:
            return "" if fqdn == "" else f"{n}@{fqdn}"

        def ondot(k: str) -> bool:
            i = k.find("@") + 1
            dom = k[i:]
            return i > 1 and "@" not in dom and dom.startswith(host + ".")

        nstatic = 0
        for line in "\n".join(rec).split("\n") if rec else []:
            kind = line[:2]
            if kind == "D\t":
                f = line[2:].split("\t")
                seat, sid = _san(f[0], utf8), _san(f[1] if len(f) > 1 else "", utf8)
                if seat == "" or sid == "":
                    continue
                add(f"{seat}@{host}", f"{seat}@{host}")
                add(f"{seat}@{host}", f"{sid}@{host}")
                add(fq(seat), fq(seat))
                add(fq(seat), fq(sid))
                add(f"{seat}+memory@{host}", f"{seat}+memory@{host}")
                add(fq(f"{seat}+memory"), fq(f"{seat}+memory"))
            elif kind == "A\t":
                f = line[2:].split("\t")
                add(f[0], f[1] if len(f) > 1 else "")
            elif kind == "U\t":
                f = line[2:].split("\t")
                f += [""] * (3 - len(f))
                box, who = _awk_lower(f[0], utf8), _awk_lower(f[2], utf8)
                if f[1] == "2":
                    who = _san(who, utf8)
                if box == "" or who == "":
                    continue
                p = box.find("+") + 1
                base = box[:p - 1] if p else ""
                if not (p and (f"{box}@{host}", f"{base}@{host}") in seen):
                    add(f"{box}@{host}", f"{box}@{host}")
                add(f"{box}@{host}", f"{who}@{host}")
                if not (p and (fq(box), fq(base)) in seen):
                    add(fq(box), fq(box))
                add(fq(box), fq(who))
                if "+" not in box:
                    add(f"{box}+memory@{host}", f"{box}+memory@{host}")
                    add(fq(f"{box}+memory"), fq(f"{box}+memory"))
            elif kind == "S\t":
                text = line[2:]
                h = text.find("#")
                if h >= 0:
                    text = text[:h]
                text = text.strip(" \t")
                if text == "":
                    continue
                f = re.split(r"[ \t]+", text)
                key = _awk_lower(f[0], utf8)
                rest = "".join(" " + x for x in f[1:])
                ds = re.split(r"[ \t,]+", rest)
                if "@" not in key:
                    k1, k2 = f"{key}@{host}", fq(key)
                elif key.endswith("@" + host):
                    k1, k2 = key, fq(key[:len(key) - len(host) - 1])
                elif fqdn != "" and key.endswith("@" + fqdn):
                    k1, k2 = key[:len(key) - len(fqdn)] + host, key
                elif fqdn == "" and ondot(key):
                    k1, k2 = key[:key.find("@") + 1] + host, ""
                else:
                    k1, k2 = key, ""
                got = False
                for d in ds:
                    d = _awk_lower(d, utf8)
                    if d == "":
                        continue
                    add(k1, d)
                    if k2 != "":
                        add(k2, d)
                    got = True
                if got:
                    nstatic += 1
        self.valias_static_n = nstatic
        return "".join(line + "\n" for line in
                       _c_sorted(f"{k}\t{', '.join(v)}" for k, v in dests.items()))

    # -- the live-tree guard ------------------------------------------------------

    @staticmethod
    def postconf_cmd() -> str | None:
        if _set("SESSIONMAIL_POSTCONF"):
            pc = _env("SESSIONMAIL_POSTCONF")
            return pc if pc and _access(pc, os.X_OK) else None
        found = _which("postconf")
        if found:
            return found
        for c in POSTCONF_FALLBACK:
            if _access(c, os.X_OK) and not _isdir(c):
                return c
        return None

    @staticmethod
    def real_dir(p: str) -> str | None:
        if not p or not _isdir(p) or not _access(p, os.X_OK):
            return None
        return os.path.realpath(p)

    def live_guard(self) -> None:
        base = base_r = maps = ""
        root_r = self.real_dir(self.mail_root) or ""
        map_r = self.real_dir(self.state_dir) or self.state_dir
        def_d = _dirname(DEFAULT_MAP)
        def_r = self.real_dir(def_d) or def_d
        pc = self.postconf_cmd()
        if pc:
            rc, out = _run([pc, "-xh", "virtual_mailbox_base"])
            base = _strip_nl(out) if rc == 0 else ""
            base_r = self.real_dir(base) or ""
            rc, out = _run([pc, "-xh", "virtual_mailbox_maps"])
            maps = _strip_nl(out) if rc == 0 else ""
            _, out = _run([pc, "-xh", "virtual_alias_maps"])
            maps = f"{maps} {_strip_nl(out)}"
        live_dir = False
        for m in maps.replace(",", " ").split():
            if ":/" not in m:
                continue
            d0 = _dirname(m.rsplit(":", 1)[1])
            d = self.real_dir(d0) or d0
            if d == map_r:
                live_dir = True
        if base_r:
            why = f"postfix serves {base}"
        elif not pc:
            why = "no postconf to ask"
        elif base:
            why = f"postfix serves {base}, which does not resolve"
        else:
            why = "postconf could not say virtual_mailbox_base"
        if not self.out or map_r == def_r:
            if base_r and root_r and root_r == base_r:
                return
        else:
            if not (live_dir and base_r and root_r != base_r):
                return
        _err(f"{PROG}: REFUSED: root {self.mail_root} is not the tree postfix serves ({why}) - "
             f"map dir {self.state_dir} NOT written\n")
        raise _Exit(5)

    # -- writing ------------------------------------------------------------------

    def _user(self) -> str:
        if os.name == "nt":
            return "<you>"
        try:
            import pwd
            return pwd.getpwuid(os.getuid()).pw_name
        except (ImportError, KeyError, OSError):
            return "<you>"

    def _seconds(self) -> int:
        return int(time.time()) - self.started

    def write(self) -> None:
        """Everything after the guard: the lock, the maps, the answers."""
        self.live_guard()
        if not _isdir(self.state_dir):
            try:
                os.makedirs(native(self.state_dir), exist_ok=True)
            except OSError:
                _die(f"map dir {self.state_dir} does not exist and could not be made - no map "
                     "written; make it once, as in docs/postfix-configuration.md, Setup step "
                     f"1: sudo install -d -o {self._user()} -g _postfix -m 2750 "
                     f"{_shell_quote(self.state_dir)}")
        lockdir = f"{self.state_dir}/.vmailbox-gen.lock"
        reqdir = f"{self.state_dir}/.vmailbox-gen.req"
        donedir = f"{self.state_dir}/.vmailbox-gen.done"
        try:
            os.makedirs(native(reqdir), exist_ok=True)
            os.makedirs(native(donedir), exist_ok=True)
        except OSError:
            _die(f"could not make the regen request dirs {reqdir} and {donedir} - no map "
                 "written")
        maps = "a" if self.valias_only else ("m" if not self.do_valias else "ma")
        gen_path = os.path.realpath(__file__)
        key_text = "".join(v + "\n" for v in (
            gen_path, self.mail_root, self.host, self.fqdn, self.vmailbox, self.valias_static,
            "1" if self.do_postmap else "0", self.sidecar_dir, self.seats_leaf,
            self.sessions_leaf, self.home, self.seats_settings, self.sessions_settings))
        try:
            with open(native(gen_path), "rb") as fh:
                gen_text = fh.read()
        except OSError:
            gen_text = b""
        reqkey = _cksum(_b(key_text) + gen_text)
        sid_env = _env("CLAUDE_CODE_SESSION_ID")
        reqid = ""
        if not ("/" in sid_env or ".." in sid_env or sid_env.startswith(".")):
            reqid = f"{reqkey}.{maps}.{sid_env or '-'}.{os.getpid()}.{random.randint(0, 32767)}"
        locked = False
        temps: list[str] = []

        def req_clean() -> None:
            if reqid:
                for p in (f"{reqdir}/{reqid}", f"{donedir}/{reqid}"):
                    try:
                        os.remove(native(p))
                    except OSError:
                        pass

        def req_answered() -> None:
            if not reqid or not _exists(f"{donedir}/{reqid}"):
                return
            try:
                with open(native(f"{donedir}/{reqid}"), "rb") as fh:
                    served = fh.read().decode(_ENC, _ERRS).split("\n", 1)[0]
            except OSError:
                served = ""
            rc_s = served.split(" ", 1)[0]
            line = served.split(" ", 1)[1] if " " in served else served
            if rc_s == "" or not rc_s.isascii() or not rc_s.isdigit():
                rc_s, line = "2", f"regen request answered unreadably: {served}"
            rc = int(rc_s)
            if rc == 0:
                _out(f"{PROG}: coalesced: {line}\n")
            else:
                _err(f"{PROG}: coalesced: answered by a run that listed this request before "
                     "its read\n")
                _err(f"{PROG}: {line}\n")
            raise _Exit(rc & 0xFF)

        try:
            if reqid:
                with open(native(f"{reqdir}/{reqid}"), "wb"):
                    pass
            deadline = self._seconds() + 10
            while True:
                req_answered()
                try:
                    os.mkdir(native(lockdir))
                    locked = True
                    break
                except OSError:
                    pass
                if self._seconds() >= deadline:
                    break
                time.sleep(0.1)
            if not locked:
                _die(f"could not acquire regen lock {lockdir} after about 10 s (stuck run? "
                     "remove it if stale)")
            req_answered()
            now = time.time()
            for d in (reqdir, donedir):
                try:
                    with os.scandir(native(d)) as it:
                        for e in it:
                            if e.is_file(follow_symlinks=False) and \
                                    now - e.stat(follow_symlinks=False).st_mtime > 120:
                                os.remove(e.path)
                except OSError:
                    pass
            serves = []
            for name in _glob(reqdir):
                if not name.startswith(reqkey + "."):
                    continue
                if name == reqid:
                    continue
                m = name[len(reqkey) + 1:].split(".", 1)[0]
                if f"{maps}:{m}" in ("ma:ma", "ma:a", "ma:m", "a:a", "m:m"):
                    serves.append(name)
            tmp = self._mktemp(self.state_dir, "vmailbox")
            temps += [tmp, tmp + ".db"]
            vtmp = self._mktemp(self.state_dir, "valias")
            temps += [vtmp, vtmp + ".db"]
            valias_text = None
            if self.do_valias:
                valias_text = self.generate_valias()
                if valias_text is None:
                    self.valias_rc = 3
            if not self.valias_only:
                self._publish(tmp, self.generate(), self.vmailbox)
                n = self._lines(self.vmailbox)
                _out(f"{PROG}: wrote {self.vmailbox} ({n} entries) for host {self.host}\n")
            if self.do_valias and self.valias_rc == 0:
                self._publish(vtmp, valias_text or "", self.valias)
                static = (self.valias_static if _access(self.valias_static, os.R_OK)
                          else f"{self.valias_static} (absent)")
                _out(f"{PROG}: wrote {self.valias} ({self._lines(self.valias)} keys: "
                     f"{self.valias_live} live session(s) with a box, {self.valias_skipped} live "
                     f"without one skipped, {self.valias_withheld} withheld (seat word not a "
                     f"box), {self.valias_plus} plus address(es), {self.valias_plus_refused} "
                     f"refused, {self.valias_subs} subscription(s), {self.valias_subs_skipped} "
                     f"skipped, {self.valias_static_n} standing line(s) from {static})\n")
            elif self.do_valias:
                _out(f"{PROG}: valias NOT written (refused, see stderr); {self.valias} left as "
                     "it was\n")
            self._answer(serves, reqkey, donedir, reqdir)
            raise _Exit(self.valias_rc)
        finally:
            for p in temps:
                try:
                    os.remove(native(p))
                except OSError:
                    pass
            if locked:
                try:
                    os.rmdir(native(lockdir))
                except OSError:
                    pass
            req_clean()

    @staticmethod
    def _mktemp(d: str, prefix: str) -> str:
        chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
        for _ in range(100):
            p = f"{d}/{prefix}." + "".join(random.choice(chars) for _ in range(6))
            try:
                fd = os.open(native(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            except OSError as e:
                _err(f"mktemp: failed to create file via template '{d}/{prefix}.XXXXXX': "
                     f"{e.strerror}\n")
                raise _Exit(1)
            os.close(fd)
            return p
        raise _Exit(1)

    @staticmethod
    def _lines(path: str) -> int:
        with open(native(path), "rb") as fh:
            return fh.read().count(b"\n")

    def _publish(self, tmp: str, text: str, target: str) -> None:
        """temp + chmod 0640 (+ postmap) + mv, as the script writes each map."""
        with open(native(tmp), "wb") as fh:
            fh.write(_b(text))
        os.chmod(native(tmp), 0o640)
        if self.do_postmap:
            postmap = _which("postmap")
            if not postmap:
                _die(f"postmap not on PATH — cannot build {target}.db")
            sys.stdout.flush()
            try:
                rc = _rc(subprocess.run([postmap, f"hash:{tmp}"], check=False).returncode)
            except OSError:
                rc = 126
            if rc != 0:
                raise _Exit(rc)
            try:
                os.chmod(native(tmp + ".db"), 0o640)
            except OSError:
                _err(f"chmod: cannot access '{tmp}.db': No such file or directory\n")
                raise _Exit(1)
            os.replace(native(tmp), native(target))
            os.replace(native(tmp + ".db"), native(target + ".db"))
        else:
            os.replace(native(tmp), native(target))

    def _answer(self, serves: list[str], reqkey: str, donedir: str, reqdir: str) -> None:
        live_sids: list[str] | None = None
        pid = os.getpid()
        for b in serves:
            m = b[len(reqkey) + 1:]
            m, _, rest = m.partition(".")
            parts = rest.rsplit(".", 2)
            sid = parts[0] if len(parts) == 3 else rest
            if sid == "-":
                sid = ""
            if m != "m" and sid and self.valias_json is not None and live_sids is None:
                live_sids = "".join(_raw(c["session_id"]) + "\n"
                                    for c in self.valias_json).split("\n")[:-1]
            ghost = (m != "m" and bool(sid) and self.valias_json is not None
                     and sid not in (live_sids or []))
            if m == "m":
                ans = f"0 run {pid} wrote {self.vmailbox} from a read made after this request"
            elif ghost:
                ans = (f"3 ⚠ run inside session {sid} but the sidecars in {self.sidecar_dir} do "
                       f"not show it live - the alias map run {pid} wrote has no rows for it")
            elif self.valias_self_refused:
                continue
            elif self.valias_rc != 0:
                ans = (f"{self.valias_rc} "
                       f"{self.valias_refusal or f'valias NOT regenerated by run {pid} (see its stderr)'}")
            elif m == "a":
                ans = f"0 run {pid} wrote {self.valias} from a read made after this request"
            else:
                ans = (f"0 run {pid} wrote {self.vmailbox} and {self.valias} from a read made "
                       "after this request")
            try:
                with open(native(f"{donedir}/.{b}"), "wb") as fh:
                    fh.write(_b(ans.replace("\n", " ") + "\n"))
                os.replace(native(f"{donedir}/.{b}"), native(f"{donedir}/{b}"))
            except OSError:
                pass
            try:
                os.remove(native(f"{reqdir}/{b}"))
            except OSError:
                pass

    # -- the modes ----------------------------------------------------------------

    def run(self, argv: list[str]) -> int:
        self.parse(argv)
        self.setup()
        if len(self.sub_box_args) == 1:
            box, why = self.sub_decode(self.sub_box_args[0])
            if box is None:
                _err(f"{PROG}: {why}\n")
                return 3
            _out(box)
            return 0
        if len(self.plus_rows_args) == 2:
            rows = self.plus_rows(*self.plus_rows_args)
            if rows is None:
                return 3
            _out("".join(r + "\n" for r in rows))
            return 0
        if self.print_valias:
            text = self.generate_valias()
            if text is None:
                return 3
            _out(text)
            return 0
        if self.print_:
            _out(self.generate())
            return 0
        self.write()
        return self.valias_rc


# ── the MagicDNS suffix: postfix/magicdns-suffix, in process ──────────────

def _suffix_normalise(s: str) -> str:
    s = s.translate(_ASCII_LOWER)
    return s.strip(" \t\n\v\f\r.")


def _suffix_valid(s: str) -> bool:
    """`grep -Eqx '[a-z0-9-]+(\\.[a-z0-9-]+)*'`: any one line matches."""
    return any(re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*", line) for line in s.split("\n"))


def _suffix_timeout() -> str | None:
    """$MAGICDNS_TAILSCALE_TIMEOUT (default 2) when it is a number of seconds,
    else None after magicdns-suffix's message on stderr (the script exits 2)."""
    timeout = _env("MAGICDNS_TAILSCALE_TIMEOUT") or "2"
    if not re.fullmatch(r"[0-9.]+", timeout) or timeout.startswith(".") or timeout.count(".") > 1:
        _err(f"magicdns-suffix: error: MAGICDNS_TAILSCALE_TIMEOUT={timeout} is not a number of "
             "seconds\n")
        return None
    return timeout


def _suffix(trace: bool = False) -> str | None:
    """The suffix magicdns-suffix prints (without its newline), or None after
    its messages on stderr, as when it exits non-zero. TRACE is its `--trace`:
    the source that answered is named on stderr (the generator never asks)."""

    def say(text: str) -> None:
        if trace:
            _err(f"magicdns-suffix: {text}\n")

    bundle = os.environ.get("MAGICDNS_TAILSCALE_BUNDLE", BUNDLE_DEFAULT)
    timeout = _suffix_timeout()
    if timeout is None:
        return None
    given = _suffix_normalise(_env("MAGICDNS_SUFFIX"))
    if given:
        if _suffix_valid(given):
            say("answered by MAGICDNS_SUFFIX")
            return _strip_nl(given)
        _err(f"magicdns-suffix: error: MAGICDNS_SUFFIX={_env('MAGICDNS_SUFFIX')} is not a DNS "
             "suffix (labels of a-z, 0-9 and -, joined by dots) - fix MAGICDNS_SUFFIX, or "
             "unset it to ask tailscale\n")
        return None
    looked: list[str] = []

    def ask(how: str, cli: str) -> str | None:
        argv = [cli, "status", "--json"]
        for attempt in (0, 1):
            try:
                done = subprocess.run(argv, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                      timeout=float(timeout), check=False)
            except subprocess.TimeoutExpired:
                looked.append(f"{how} {cli}: no answer in {timeout}s")
                return None
            except OSError as exc:
                if attempt == 0 and exc.errno == errno.ENOEXEC and os.path.isfile(cli):
                    argv = ["/bin/sh", *argv]      # a shell runs a file with no `#!` as a script
                    continue
                looked.append(f"{how} {cli}: exit 126")
                return None
            break
        if done.returncode != 0:
            looked.append(f"{how} {cli}: exit {_rc(done.returncode)}")
            return None
        text = _strip_nl(done.stdout.decode(_ENC, _ERRS))
        got = ""
        for line in text.split("\n"):
            m = re.match(r'.*"MagicDNSSuffix"[ \t\n\v\f\r]*:[ \t\n\v\f\r]*"([^"]*)".*', line)
            if m:
                got = m.group(1)
                break
        got = _suffix_normalise(got)
        if not got:
            looked.append(f"{how} {cli}: no MagicDNSSuffix (logged out, or MagicDNS off)")
            return None
        if not _suffix_valid(got):
            looked.append(f"{how} {cli}: MagicDNSSuffix '{got}' is not a DNS suffix")
            return None
        say(f"answered by {how} {cli}")
        return _strip_nl(got)

    on_path = _which("tailscale") or ""
    if os.path.isabs(on_path):
        got = ask("PATH", on_path)
        if got is not None:
            return got
    else:
        looked.append("PATH: no tailscale")
    if not bundle:
        looked.append("app bundle: not looked for (MAGICDNS_TAILSCALE_BUNDLE is empty)")
    elif bundle == on_path:
        pass
    elif _access(bundle, os.X_OK):
        got = ask("app bundle", bundle)
        if got is not None:
            return got
    else:
        looked.append(f"app bundle {bundle}: not installed")
    _err("magicdns-suffix: error: no MagicDNS suffix: MAGICDNS_SUFFIX is unset and no tailscale "
         "answered.\n" + "".join(f"  looked: {x}\n" for x in looked)
         + "magicdns-suffix: fix: set MAGICDNS_SUFFIX to this tailnet's MagicDNS suffix, or "
           "install/start tailscale\n")
    return None


def _help() -> str:
    """The script's header, as its `-h` prints it."""
    try:
        lines = SCRIPT.read_text(encoding=_ENC, errors=_ERRS).split("\n")
    except OSError:
        return ""
    picked = []
    for line in lines[1:]:
        picked.append(line)
        if re.match(r"^set -euo pipefail", line):
            break
    picked = picked[:-1]
    out = []
    for line in picked:
        if line.startswith("#"):
            line = line[1:]
        if line.startswith(" "):
            line = line[1:]
        out.append(line + "\n")
    return "".join(out)


def main(argv: list[str] | None = None) -> int:
    """Run the generator with ARGV (default: the process's), return its exit code."""
    try:
        locale.setlocale(locale.LC_COLLATE, "")
    except locale.Error:
        pass
    args = sys.argv[1:] if argv is None else list(argv)
    try:
        return _Gen().run(args)
    except _Exit as e:
        return e.code


if __name__ == "__main__":
    sys.exit(main())

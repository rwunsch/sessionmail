"""`postfix/magicdns-suffix` (bash, the reference) and `_magicdns_suffix` (its
Python port) answer alike: same stdout, same stderr, same exit code, over many
cases.

Each case builds ONE environment and ONE set of fake tailscale CLIs, runs the
bash script and then the port in it, and compares everything they printed. The
fakes are the only tailscale in reach: PATH is a directory of them, then the
system directories (which carry none), and the app-bundle seam names a fake or
nothing. Nothing here touches a real tailscale.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from sessionmail import _magicdns_suffix

SCRIPT = _magicdns_suffix.SCRIPT
PORT = [sys.executable, "-m", "sessionmail._magicdns_suffix"]
SYSTEM_PATH = "/usr/bin:/bin"

JSON_OK = ('{"Version":"1.0","BackendState":"Running",'
           '"CurrentTailnet":{"MagicDNSSuffix":"%s"}}')


def cli(path: Path, body: str, *, shebang: str | None = "#!/bin/sh") -> Path:
    """An executable at PATH whose text is BODY (under SHEBANG, when given)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text((shebang + "\n" if shebang else "") + body + "\n", encoding="utf-8", newline="")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def says(text: str) -> str:
    """A CLI body that prints TEXT for `status --json`, after checking its arguments."""
    return ('[ "$1 $2" = "status --json" ] || { echo "bad args: $*" >&2; exit 64; }\n'
            f"printf '%s\\n' '{text}'")


def answers(suffix: str) -> str:
    return says(JSON_OK % suffix)


FAIL = ('[ "$1 $2" = "status --json" ] || exit 64\n'
        'echo "failed to connect to local tailscaled" >&2; exit 1')
HANG = "exec sleep 30"
KILLED = "kill -9 $$"


def run(cmd: list[str], env: dict[str, str], cwd: Path) -> tuple[str, str, int]:
    done = subprocess.run(cmd, capture_output=True, env=env, cwd=cwd, check=False,
                          timeout=60, stdin=subprocess.DEVNULL)
    return done.stdout.decode("utf-8", "surrogateescape"), \
        done.stderr.decode("utf-8", "surrogateescape"), done.returncode


def build(tmp_path: Path, *, on_path: str | None = None, bundle: str | None = None,
          shebang: str | None = "#!/bin/sh", bundle_is_path_cli: bool = False,
          bundle_mode: int | None = None, env_extra: dict[str, str] | None = None,
          path_entry: str | None = None):
    """(env, cwd): ON_PATH, the body of the `tailscale` on PATH (None: none);
    BUNDLE, the body of the app-bundle CLI (None: no such file; "" is not
    used: the empty seam is `env_extra`'s)."""
    bins = tmp_path / "bin"
    bins.mkdir(parents=True, exist_ok=True)
    if on_path is not None:
        cli(bins / "tailscale", on_path, shebang=shebang)
    env = {"PATH": f"{path_entry or bins}:{SYSTEM_PATH}", "HOME": str(tmp_path / "home"),
           "LC_ALL": "C", "MAGICDNS_TAILSCALE_TIMEOUT": "0.5"}
    if bundle_is_path_cli:
        env["MAGICDNS_TAILSCALE_BUNDLE"] = str(bins / "tailscale")
    elif bundle is not None:
        app = cli(tmp_path / "app" / "Tailscale", bundle, shebang=shebang)
        if bundle_mode is not None:
            app.chmod(bundle_mode)
        env["MAGICDNS_TAILSCALE_BUNDLE"] = str(app)
    else:
        env["MAGICDNS_TAILSCALE_BUNDLE"] = str(tmp_path / "no-app" / "Tailscale")
    env.update(env_extra or {})
    return env, tmp_path


def both(args: list[str], env: dict[str, str], cwd: Path):
    return run([str(SCRIPT), *args], env, cwd), run([*PORT, *args], env, cwd)


def assert_alike(args, env, cwd, *, exit_code: int | None = None, **_):
    ref, port = both(args, env, cwd)
    assert port == ref
    if exit_code is not None:
        assert ref[2] == exit_code
    return ref


# -- the operator's word ------------------------------------------------------

@pytest.mark.parametrize("given", [
    "tail.example", "Tail.EXAMPLE", "  tail.example  ", ".tail.example.", " \t.Tail.Example.\t ",
    "a", "a-b.c-d.e", "0.1", "-", "a..b", "a b", "not a/suffix", "tail_example", "tail.example!",
    "tail.example\n", "\ntail.example", "tail.example\nBAD!", "BAD!\ntail.example",
    "taKil.example", "täil.example", "..", " . ", "tail.example\r", "\ttail.example\v",
])
def test_the_env_word_is_read_alike(tmp_path, given):
    env, cwd = build(tmp_path, on_path=answers("runtime.example"),
                     env_extra={"MAGICDNS_SUFFIX": given})
    assert_alike([], env, cwd)


@pytest.mark.parametrize("given", ["", "   ", ".", " . . "])
def test_a_blank_env_word_asks_the_runtime(tmp_path, given):
    env, cwd = build(tmp_path, on_path=answers("Runtime.Example"),
                     env_extra={"MAGICDNS_SUFFIX": given})
    out = assert_alike([], env, cwd, exit_code=0)
    assert out[0] == "runtime.example\n"


def test_the_env_word_wins_and_tailscale_is_not_asked(tmp_path):
    calls = tmp_path / "calls"
    env, cwd = build(tmp_path, on_path=f'echo "$*" >> {calls}\n' + answers("runtime.example"),
                     env_extra={"MAGICDNS_SUFFIX": "env.example"})
    assert_alike([], env, cwd, exit_code=0)
    assert not calls.exists()


# -- the runtime --------------------------------------------------------------

@pytest.mark.parametrize("name,body", [
    ("plain", answers("tail.example")),
    ("upper-and-dots", answers(".Tail.EXAMPLE.")),
    ("spaces", answers("  tail.example  ")),
    ("empty", answers("")),
    ("not-a-suffix", answers("bad suffix!")),
    ("underscore", answers("a_b.example")),
    ("no-key", says('{"Version":"1.0","BackendState":"NeedsLogin"}')),
    ("not-json", says("hello")),
    ("empty-output", says("")),
    ("key-spaced", says('{"MagicDNSSuffix"  :  "spaced.example"}')),
    ("first-wins", says('{"MagicDNSSuffix":"one.example"}\n{"MagicDNSSuffix":"two.example"}')),
    ("first-empty", says('{"MagicDNSSuffix":""}\n{"MagicDNSSuffix":"two.example"}')),
    ("pretty", says('{\n  "A": 1,\n  "MagicDNSSuffix": "pretty.example",\n  "B": 2\n}')),
    ("crlf", says('{\r\n  "MagicDNSSuffix": "crlf.example",\r\n}')),
    ("two-on-a-line", says('{"MagicDNSSuffix":"a.example","X":{"MagicDNSSuffix":"b.example"}}')),
    ("escaped", says('{"MagicDNSSuffix":"a\\"b.example"}')),
    ("unterminated", says('{"MagicDNSSuffix":"a.example')),
    ("fails", FAIL),
    ("exit-3-with-output", answers("tail.example") + "\nexit 3"),
    ("killed", KILLED),
    ("hangs", HANG),
    ("non-utf8", 'printf \'{"MagicDNSSuffix":"caf\\351.example"}\\n\''),
])
def test_the_path_cli_is_read_alike(tmp_path, name, body):
    env, cwd = build(tmp_path, on_path=body)
    assert_alike([], env, cwd)


def test_a_cli_that_answers_after_the_deadline_is_no_answer(tmp_path):
    env, cwd = build(tmp_path, on_path="sleep 2\n" + answers("late.example"))
    out = assert_alike([], env, cwd, exit_code=1)
    assert "no answer in 0.5s" in out[1]


def test_a_cli_that_answers_quickly_is_not_cut_short(tmp_path):
    env, cwd = build(tmp_path, on_path="sleep 0.1\n" + answers("quick.example"))
    out = assert_alike([], env, cwd, exit_code=0)
    assert out[0] == "quick.example\n"


@pytest.mark.parametrize("seconds", ["0.2", "1", "2.5", "0", "00.4", "7."])
def test_the_timeout_seam_is_read_alike(tmp_path, seconds):
    env, cwd = build(tmp_path, on_path=HANG, env_extra={"MAGICDNS_TAILSCALE_TIMEOUT": seconds})
    if seconds in ("1", "2.5"):
        pytest.skip("a deadline this long only slows the suite: the parse is what differs")
    assert_alike([], env, cwd)


@pytest.mark.parametrize("seconds", ["abc", ".5", "1.2.3", "-1", "1e3", "1 2", "0x10", ".", "1,5"])
def test_a_timeout_that_is_no_number_is_a_usage_error_alike(tmp_path, seconds):
    env, cwd = build(tmp_path, on_path=answers("tail.example"),
                     env_extra={"MAGICDNS_TAILSCALE_TIMEOUT": seconds})
    out = assert_alike([], env, cwd, exit_code=2)
    assert f"MAGICDNS_TAILSCALE_TIMEOUT={seconds} is not a number" in out[1]


def test_an_empty_timeout_is_the_default(tmp_path):
    env, cwd = build(tmp_path, on_path=answers("tail.example"),
                     env_extra={"MAGICDNS_TAILSCALE_TIMEOUT": ""})
    assert assert_alike([], env, cwd, exit_code=0)[0] == "tail.example\n"


def test_the_timeout_is_judged_before_the_env_word(tmp_path):
    env, cwd = build(tmp_path, env_extra={"MAGICDNS_TAILSCALE_TIMEOUT": "x",
                                          "MAGICDNS_SUFFIX": "tail.example"})
    assert_alike([], env, cwd, exit_code=2)


# -- the app bundle -----------------------------------------------------------

@pytest.mark.parametrize("on_path,bundle", [
    (None, answers("bundle.example")),
    (FAIL, answers("bundle.example")),
    (HANG, answers("bundle.example")),
    (answers(""), answers("bundle.example")),
    (answers("path.example"), answers("bundle.example")),
    (None, FAIL),
    (None, HANG),
    (None, answers("")),
    (None, answers("bad suffix!")),
    (FAIL, FAIL),
    (HANG, HANG),
])
def test_the_bundle_is_the_second_chance_alike(tmp_path, on_path, bundle):
    env, cwd = build(tmp_path, on_path=on_path, bundle=bundle)
    assert_alike([], env, cwd)


def test_the_bundle_that_is_the_path_cli_is_asked_once(tmp_path):
    calls = tmp_path / "calls"
    env, cwd = build(tmp_path, on_path=f'echo "$*" >> {calls}\n' + FAIL, bundle_is_path_cli=True)
    out = assert_alike([], env, cwd, exit_code=1)
    assert "app bundle" not in out[1]
    assert calls.read_text(encoding="utf-8").count("status --json") == 2   # once per implementation


def test_an_empty_bundle_seam_is_no_bundle(tmp_path):
    env, cwd = build(tmp_path, bundle=answers("bundle.example"),
                     env_extra={"MAGICDNS_TAILSCALE_BUNDLE": ""})
    out = assert_alike([], env, cwd, exit_code=1)
    assert "not looked for" in out[1]


def test_an_unset_bundle_seam_is_the_apps_own_path(tmp_path):
    env, cwd = build(tmp_path)
    del env["MAGICDNS_TAILSCALE_BUNDLE"]
    out = assert_alike([], env, cwd, exit_code=1)
    assert "/Applications/Tailscale.app/Contents/MacOS/Tailscale" in out[1]


def test_a_bundle_that_is_not_executable_is_not_installed(tmp_path):
    env, cwd = build(tmp_path, bundle=answers("bundle.example"), bundle_mode=0o644)
    out = assert_alike([], env, cwd, exit_code=1)
    assert "not installed" in out[1]


def test_a_bundle_that_is_a_directory(tmp_path):
    (tmp_path / "app").mkdir()
    env, cwd = build(tmp_path, env_extra={"MAGICDNS_TAILSCALE_BUNDLE": str(tmp_path / "app")})
    assert_alike([], env, cwd)


# -- the CLI that cannot be run as a program ----------------------------------

def test_a_cli_with_no_interpreter_line_is_run_by_the_shell_as_a_script(tmp_path):
    """bash falls back to running a text file with no `#!` as a shell script
    (the ENOEXEC rule); the port must answer as it does."""
    env, cwd = build(tmp_path, on_path=answers("noshebang.example"), shebang=None)
    assert_alike([], env, cwd)


def test_a_cli_whose_interpreter_is_missing(tmp_path):
    env, cwd = build(tmp_path, on_path=answers("x.example"), shebang="#!/nonexistent/interp")
    assert_alike([], env, cwd)


def test_a_path_cli_that_is_a_directory_named_tailscale(tmp_path):
    env, cwd = build(tmp_path)
    (tmp_path / "bin" / "tailscale").mkdir()
    assert_alike([], env, cwd)


def test_a_relative_path_entry_is_no_tailscale(tmp_path):
    """`command -v` gives a relative path for a relative PATH entry, and the
    script then says "no tailscale" rather than run it."""
    env, cwd = build(tmp_path, on_path=answers("rel.example"), path_entry="bin")
    out = assert_alike([], env, cwd, exit_code=1)
    assert "PATH: no tailscale" in out[1]


def test_an_empty_path_entry_means_the_current_directory(tmp_path):
    env, cwd = build(tmp_path)
    cli(tmp_path / "tailscale", answers("cwd.example"))
    env["PATH"] = f":{SYSTEM_PATH}"
    assert_alike([], env, cwd)


# -- the arguments ------------------------------------------------------------

@pytest.mark.parametrize("args", [
    ["--trace"], ["--trace", "ignored"], ["-h"], ["--help"], ["-h", "--trace"],
    ["--bogus"], ["-x"], ["trace"], ["--TRACE"], ["--trace="], [""], ["", "--trace"],
    ["--trace", "--help"], ["--"], ["-"],
])
def test_the_arguments_are_read_alike(tmp_path, args):
    env, cwd = build(tmp_path, on_path=answers("tail.example"))
    assert_alike(args, env, cwd)


@pytest.mark.parametrize("name,kw", [
    ("env", {"env_extra": {"MAGICDNS_SUFFIX": "Env.Example"}}),
    ("path", {"on_path": answers("path.example")}),
    ("bundle", {"bundle": answers("bundle.example")}),
    ("path-fails-bundle-answers", {"on_path": FAIL, "bundle": answers("bundle.example")}),
    ("neither", {}),
    ("malformed-env", {"env_extra": {"MAGICDNS_SUFFIX": "no way"}}),
])
def test_trace_names_the_source_that_answered_alike(tmp_path, name, kw):
    env, cwd = build(tmp_path, **kw)
    out = assert_alike(["--trace"], env, cwd)
    if name in ("env", "path", "bundle", "path-fails-bundle-answers"):
        assert "magicdns-suffix: answered by " in out[1]


def test_help_is_the_scripts_own_header(tmp_path):
    env, cwd = build(tmp_path)
    out = assert_alike(["--help"], env, cwd, exit_code=0)
    assert out[0].startswith("\nmagicdns-suffix - print this tailnet's MagicDNS suffix")
    assert "set -uo pipefail" not in out[0]


def test_help_needs_no_valid_environment(tmp_path):
    env, cwd = build(tmp_path, env_extra={"MAGICDNS_TAILSCALE_TIMEOUT": "nope"})
    assert_alike(["--help"], env, cwd, exit_code=0)


def test_neither_source_names_where_it_looked_alike(tmp_path):
    env, cwd = build(tmp_path)
    out = assert_alike([], env, cwd, exit_code=1)
    assert out[0] == ""
    assert "looked: PATH: no tailscale" in out[1]
    assert "fix: set MAGICDNS_SUFFIX" in out[1]


def test_the_port_runs_where_bash_is_not_on_the_path(tmp_path):
    """The point of the port: with no bash anywhere on PATH it still answers."""
    fakes = tmp_path / "fakes"
    cli(fakes / "tailscale", answers("tail.example"))
    env = {"PATH": str(fakes), "HOME": str(tmp_path), "LC_ALL": "C",
           "MAGICDNS_TAILSCALE_BUNDLE": ""}
    out, err, rc = run([*PORT], env, tmp_path)
    assert (out, rc) == ("tail.example\n", 0), err


def test_the_scripts_helper_text_is_found_beside_the_port():
    assert Path(SCRIPT).is_file() and os.access(SCRIPT, os.X_OK)

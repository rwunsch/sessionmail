"""`_mhs.oracle` hands a bash-less host the Python stand-ins in `mhs/bashless.py`.

The scripts behind `memory ls|tree|cat` and `message verify` are bash (three
shims, and the verifier's wrapper). Native Windows cannot exec them, and a host
with no bash cannot run their `#!/usr/bin/env bash`. There `oracle` returns
`mhs-thread VERB` and `bashless.py verify` instead; the rest of the door
(`verb_of`, the index refusal, the notmuch check, the bytes handed back) treats
those argvs as the verbs they are. `tests/mhs/test_bashless_differential.py`
holds the stand-ins to the bash files' answers; this file holds the door.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from sessionmail import _mhs

MHS = Path(_mhs.MHS_DIR)
THREAD = str(MHS / "mhs-thread")
BASHLESS = str(MHS / "bashless.py")


@pytest.fixture
def ported(monkeypatch):
    monkeypatch.setenv("SESSIONMAIL_BASH_PORTS", "1")


@pytest.mark.parametrize("verb", ["ls", "tree", "cat"])
def test_a_shim_verb_is_mhs_thread_when_bash_is_not_used(ported, verb):
    assert _mhs.oracle(verb) == [sys.executable, THREAD, verb]


def test_verify_is_its_port_in_isolated_mode_when_bash_is_not_used(ported):
    assert _mhs.oracle("verify") == [sys.executable, "-I", BASHLESS, "verify"]


@pytest.mark.parametrize("verb", ["run", "wake"])
def test_the_python_verbs_are_untouched(ported, verb):
    assert _mhs.oracle(verb) == [sys.executable, str(MHS / f"session-mail-{verb}")]


@pytest.mark.parametrize("verb", ["ls", "tree", "cat", "verify"])
def test_with_bash_the_scripts_run_as_themselves(monkeypatch, verb):
    monkeypatch.delenv("SESSIONMAIL_BASH_PORTS", raising=False)
    if shutil.which("bash") is None:
        pytest.skip("this host has no bash")
    assert _mhs.oracle(verb) == [str(MHS / f"session-mail-{verb}")]


@pytest.mark.parametrize("verb", ["ls", "tree", "cat", "verify"])
def test_with_no_bash_on_path_the_stand_ins_run(monkeypatch, tmp_path, verb):
    monkeypatch.delenv("SESSIONMAIL_BASH_PORTS", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    argv = _mhs.oracle(verb)
    assert argv[0] == sys.executable and str(MHS / f"session-mail-{verb}") not in argv


def test_a_named_oracle_still_wins(ported, monkeypatch):
    monkeypatch.setenv(_mhs.ORACLE_VAR, "/pinned/oracle")
    assert _mhs.oracle("ls") == ["/pinned/oracle", "ls"]


@pytest.mark.parametrize("verb", ["ls", "tree", "cat", "verify", "run", "wake"])
def test_the_verb_is_read_back_from_either_form(ported, monkeypatch, verb):
    """The door decides the index, the refresh and the notmuch check by the
    verb its argv runs: the stand-in's argv must say the same verb."""
    assert _mhs.verb_of(_mhs.oracle(verb)) == verb
    monkeypatch.delenv("SESSIONMAIL_BASH_PORTS")
    assert _mhs.verb_of(_mhs.oracle(verb)) == verb


def test_the_verb_of_an_unrelated_script_is_still_nothing(ported):
    assert _mhs.verb_of([sys.executable, "-I", "/elsewhere/bashless.py", "verify"]) == "verify"
    assert _mhs.verb_of([sys.executable, "/elsewhere/other.py", "ls"]) == ""
    assert _mhs.verb_of([sys.executable, BASHLESS, "mail-box"]) == ""
    assert _mhs.verb_of([]) == ""


@pytest.mark.parametrize("verb", ["ls", "tree", "cat", "verify", "run", "wake"])
def test_every_form_is_a_bundled_script(ported, monkeypatch, verb):
    assert _mhs._bundled(_mhs.oracle(verb)) is True
    monkeypatch.delenv("SESSIONMAIL_BASH_PORTS")
    assert _mhs._bundled(_mhs.oracle(verb)) is True


@pytest.mark.parametrize("verb", ["ls", "tree", "cat"])
def test_the_notmuch_refusal_holds_for_the_stand_in(ported, monkeypatch, tmp_path, capsys, verb):
    """No notmuch on PATH: the same refusal, exit 2, before anything runs."""
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(_mhs._index, "resolve", lambda env: _Resolved(), raising=True)
    assert _mhs.run(_mhs.oracle(verb)) == _mhs.EX_REFUSED
    assert _mhs.notmuch_missing(verb) in capsys.readouterr().err


class _Resolved:
    """An index that resolved: a host profile, nothing refused."""
    refused = False
    host = False
    config = "/nonexistent/notmuch-config"
    refusal = ""


def test_the_door_runs_the_stand_in_verifier_end_to_end(ported, monkeypatch, tmp_path, capsys):
    """`message verify`'s road: an unsigned file is rc 2 through the stand-in
    exactly as through the wrapper."""
    mail = tmp_path / "m.eml"
    mail.write_text("From: a@b\nTo: c@d\nSubject: s\n\nbody\n", encoding="utf-8")
    via_port = _mhs.run([*_mhs.oracle("verify"), str(mail)])
    out_port = capsys.readouterr()
    monkeypatch.delenv("SESSIONMAIL_BASH_PORTS")
    via_bash = _mhs.run([*_mhs.oracle("verify"), str(mail)])
    out_bash = capsys.readouterr()
    assert (via_port, out_port.out, out_port.err) == (via_bash, out_bash.out, out_bash.err)
    assert via_port == 2

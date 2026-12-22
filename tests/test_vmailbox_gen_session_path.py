"""Where the generator's port learns where sessions and seats live: `session path --json`,
whose paths are absolute in the host's own way (`C:\\...` on Windows, not only `/...`)."""
import json
import ntpath
import os
import subprocess

import pytest

from sessionmail import _vmailbox_gen as g


def _answer(path):
    return json.dumps({"seats": {"path": path, "source": "new"}})


def test_a_windows_answer_is_a_path_there(monkeypatch):
    assert g._Gen._leaf_of("seats", _answer("/h/seats")) == "/h/seats"
    assert g._Gen._leaf_of("seats", _answer("seats")) == ""
    monkeypatch.setattr(g.os.path, "isabs", ntpath.isabs)
    assert g._Gen._leaf_of("seats", _answer(r"C:\Users\a\seats")) == r"C:\Users\a\seats"
    assert g._Gen._leaf_of("seats", _answer(r"Users\a")) == ""


def test_in_this_process_it_is_what_the_command_answers(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    session = g._which("session")
    if not session:
        pytest.skip("no session command here")
    monkeypatch.setattr(g, "WINDOWS", True)
    rc, out = g._session_path()
    child = subprocess.run([session, "path", "--json"], capture_output=True, text=True, timeout=60)
    assert rc == child.returncode == 0 and json.loads(out) == json.loads(child.stdout)
    assert os.path.isabs(g._Gen._leaf_of("sessions", out))


def test_elsewhere_and_when_sessiontools_cannot_say_the_command_is_asked(monkeypatch):
    monkeypatch.setattr(g, "WINDOWS", False)
    assert g._session_path() is None
    monkeypatch.setattr(g, "WINDOWS", True)
    from sessiontools import paths

    def old(env):
        raise AttributeError("report")
    monkeypatch.setattr(paths, "report", old)
    assert g._session_path() is None

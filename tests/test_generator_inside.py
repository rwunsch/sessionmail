"""_generator.run: where the Python port stands in for the bash generator (Windows, or a host
with no bash) it runs inside this process, and answers exactly as its own process does."""
import os
import subprocess
import sys
import threading

import pytest

from sessionmail import _generator, _magicdns


@pytest.fixture
def no_bash(tmp_path, monkeypatch):
    """This process on a host where the port stands in (argv's Windows rule)."""
    monkeypatch.setattr(_generator, "WINDOWS", True)
    for box in ("heard", "alice"):
        for sub in ("new", "cur", "tmp"):
            (tmp_path / "mail/stores" / box / sub).mkdir(parents=True)
    return ["--root", str(tmp_path / "mail"), "--host", "h1", "--no-fqdn"]


def _both(args, port=None, path=None):
    path = str(path or _generator.PACKAGED)
    ran = _generator.run(path, args, os.environ, None, 60, port)
    child = subprocess.run(_generator.argv(path, args, os.environ, port), capture_output=True,
                           encoding="utf-8", errors="replace", timeout=60)
    return ran, child


@pytest.fixture
def children(monkeypatch):
    """The generators started as processes (what the port itself asks, `session path`, is not one)."""
    real, seen = subprocess.run, []

    def run(cmd, *a, **k):
        if _generator.PORT[-1] in cmd or str(_generator.PACKAGED) in cmd:
            seen.append(cmd)
        return real(cmd, *a, **k)
    monkeypatch.setattr(_generator.subprocess, "run", run)
    return seen


@pytest.mark.parametrize("mode", [["--capabilities"], ["--print"], ["--print-valias"], ["--nonsense"], ["--help"]])
def test_it_answers_as_its_own_process_does(no_bash, mode):
    args = mode if mode[0] in ("--capabilities", "--help") else [*no_bash, *mode]
    ran, child = _both(args)
    assert (ran.returncode, ran.stdout, ran.stderr) == (child.returncode, child.stdout, child.stderr)
    assert ran.args == child.args


def test_the_suffix_helper_answers_as_its_own_process_does(no_bash, monkeypatch, tmp_path):
    monkeypatch.delenv(_magicdns.SUFFIX_VAR, raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("MAGICDNS_TAILSCALE_BUNDLE", "")
    ran, child = _both([], _magicdns.PORT, _magicdns.HELPER)
    assert ran.returncode == child.returncode == 1
    assert (ran.stdout, ran.stderr) == (child.stdout, child.stderr)


def test_no_process_is_started_and_the_streams_come_back(no_bash, children):
    kept = sys.stdout, sys.stderr
    ran = _generator.run(str(_generator.PACKAGED), [*no_bash, "--print"], os.environ, dict(os.environ), 60)
    assert "heard@h1" in ran.stdout and children == []
    assert (sys.stdout, sys.stderr) == kept


def test_another_environment_or_another_thread_gets_its_own_process(no_bash, children):
    args = [*no_bash, "--print"]
    _generator.run(str(_generator.PACKAGED), args, os.environ, {**os.environ, "X_ONE_MORE": "1"}, 60)
    assert len(children) == 1
    stop = threading.Event()
    t = threading.Thread(target=stop.wait)
    t.start()
    try:
        _generator.run(str(_generator.PACKAGED), args, os.environ, None, 60)
    finally:
        stop.set()
        t.join()
    assert len(children) == 2


def test_a_crash_is_exit_1_with_its_traceback(no_bash, monkeypatch):
    from sessionmail import _vmailbox_gen

    def boom(argv=None):
        raise RuntimeError("no such luck")
    monkeypatch.setattr(_vmailbox_gen, "main", boom)
    ran = _generator.run(str(_generator.PACKAGED), ["--print"], os.environ, None, 60)
    assert ran.returncode == 1 and "RuntimeError: no such luck" in ran.stderr


@pytest.mark.skipif(os.name == "nt", reason="bash runs the script there")
def test_where_bash_runs_the_script_nothing_changes(children):
    ran = _generator.run(str(_generator.PACKAGED), ["--capabilities"], os.environ, None, 60)
    assert ran.returncode == 0 and len(children) == 1 and _generator.PORT[1] not in children[0]

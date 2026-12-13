"""`message setup --pull` on Linux: the puller as a systemd user unit.

The launchd half is tests/test_setup_pull.py, whose Host and helpers this
file reuses. Here the platform seam says Linux and the service manager is
systemd --user, through sessionplatform's SystemdUser: the unit goes to
~/.config/systemd/user/<label>.service, then `systemctl --user
daemon-reload` and `enable --now`.

The rule the launchd job keeps holds here too: the job's environment is
PATH and HOME and nothing else, so `resolve` compares setup's config with the
job's. systemd's user manager hands a unit its own environment (whatever was
imported into it), so the unit runs the puller under `/usr/bin/env -i HOME=..
PATH=..`: exactly those two, whatever the manager carries.

NO TEST HERE RUNS THE REAL SYSTEMCTL: `launchctl_fake.systemctl` (the
conftest's fake, tests/fake_systemctl.py) with its `no-start` knob set, so
no puller ever runs.
"""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

from sessionmail import _pull_agent, _settings, _setup
from test_setup_pull import LABEL, Host, applied, setup, step

UNIT = f"{LABEL}.service"


class SdHost(Host):
    @property
    def unit(self) -> Path:
        return self.home / ".config" / "systemd" / "user" / UNIT

    @property
    def sd(self):
        return self.launchctl.systemctl

    def writes(self) -> list[list[str]]:
        """The systemctl calls that are not reads."""
        return [c for c in self.sd.calls() if c[0] not in ("show", "list-units")]


@pytest.fixture
def host(tmp_path, launchctl_fake, monkeypatch) -> SdHost:
    monkeypatch.setattr(_pull_agent, "on_macos", lambda: False)
    monkeypatch.setenv("SESSIONPLATFORM_SERVICE_MANAGER", "systemd")
    monkeypatch.setattr(_pull_agent, "listening", lambda h, p: True)
    monkeypatch.setattr(_pull_agent, "GONE_SECONDS", 0.3)
    monkeypatch.setattr(_pull_agent, "POLL_SECONDS", 0.02)
    h = SdHost(tmp_path, launchctl_fake)
    monkeypatch.setenv("HOME", str(h.home))      # the fake reads units under its HOME
    launchctl_fake.systemctl.knob("no-start")    # never start a real puller
    yield h
    assert all(u.get("pid") is None for u in launchctl_fake.systemctl.units().values()), \
        "the fake started a puller: the no-start knob was lost"


def test_dry_run_names_the_unit_and_writes_nothing(host):
    rc, out, err = setup(host.env, "--pull", "--dry-run")
    assert err == "", err
    state, detail = step(out)
    assert state == _setup.TODO
    assert f"write {host.unit}" in detail and f"systemctl --user enable --now {UNIT}" in detail
    assert "launchctl" not in out and "bootstrap" not in out and "lint" not in detail
    assert not host.unit.exists() and host.writes() == []
    assert _setup.pull_step(_pull_agent.resolve(host.env), host.env).what == \
        f"the puller's systemd unit, {LABEL}"


def test_first_run_writes_and_enables_the_unit_then_the_second_is_done(host):
    rc, out, err = setup(host.env, "--pull")
    assert err == "", err
    assert applied(out).startswith(f"wrote {host.unit}"), out
    assert f"enabled and started {UNIT}" in applied(out)
    job = _pull_agent.resolve(host.env)
    assert host.unit.read_bytes() == job.body
    assert stat.S_IMODE(host.unit.stat().st_mode) == 0o644
    assert host.writes() == [["daemon-reload"], ["enable", "--now", UNIT]]
    assert host.plutil_calls() == [], "plutil is macOS's"
    assert host.launchctl.calls() == []
    assert not (host.home / "Library").exists()
    assert json.loads((host.home / ".sessionkit" / "mail" / "services" /
                       "puller.json").read_text(encoding="utf-8"))["label"] == LABEL

    host.sd.forget()
    rc2, out2, err2 = setup(host.env, "--pull")
    assert err2 == ""
    assert step(out2)[0] == _setup.DONE, out2
    assert applied(out2) == ""
    assert host.writes() == []


def test_the_unit_runs_the_module_with_only_path_and_home(host):
    setup(host.env, "--pull")
    text = host.unit.read_text(encoding="utf-8")
    log = _settings.log_dir(host.env) / _pull_agent.LOG_NAME
    assert (f"ExecStart=/usr/bin/env -i HOME={host.home} PATH={_pull_agent.JOB_PATH} "
            f"{sys.executable} -u -m sessionmail._puller\n") in text
    assert "Restart=always\n" in text and "RestartSec=30\n" in text
    assert f"StandardOutput=append:{log}\n" in text and f"StandardError=append:{log}\n" in text
    assert "WantedBy=default.target\n" in text
    assert "Environment=" not in text, "no variable but the two env -i sets"
    for value in ("imap.example.org", "relay.example.org", "cat /nonexistent/secret"):
        assert value not in text, "no config value and no secret goes into the unit"


def test_a_key_set_only_in_this_shell_is_refused_in_systemd_words(host):
    del host.pull["imap_host"]
    host.write()
    env = {**host.env, "SESSIONMAIL_PULL_IMAP_HOST": "imap.example.org"}
    rc, out, err = setup(env, "--pull", "--dry-run")
    assert rc == 2, err
    assert "set only in the environment; the systemd unit reads" in err
    assert "LaunchAgent" not in err
    assert host.sd.calls() == []


def test_a_changed_unit_is_rewritten_stopped_and_started(host, monkeypatch):
    setup(host.env, "--pull")
    before = host.unit.read_bytes()
    monkeypatch.setattr(_pull_agent, "interpreter", lambda: "/opt/another/bin/python3")
    host.sd.forget()
    rc, out, err = setup(host.env, "--pull")
    assert err == "", err
    state, detail = step(out)
    assert state == _setup.TODO and "replace" in detail and "disable --now" in detail
    assert host.unit.read_bytes() != before
    assert host.writes() == [["disable", "--now", UNIT], ["daemon-reload"],
                             ["enable", "--now", UNIT]]
    assert f"stopped {UNIT}" in applied(out)


def test_a_foreign_unit_is_blocked_byte_identical_and_never_stopped(host):
    host.unit.parent.mkdir(parents=True)
    host.unit.write_text("[Service]\nExecStart=/usr/bin/python3 -u /opt/elsewhere/puller.py\n", encoding="utf-8")
    host.sd.set_unit(UNIT)
    rc, out, _err = setup(host.env, "--pull")
    state, detail = step(out)
    assert state == _setup.BLOCKED, out
    assert "not a sessionmail puller" in detail and "pick another pull.label" in detail
    assert host.unit.read_text(encoding="utf-8").endswith("/opt/elsewhere/puller.py\n")
    assert host.writes() == []


def test_a_job_loaded_with_no_unit_file_is_blocked(host):
    host.sd.set_unit(UNIT)
    rc, out, _err = setup(host.env, "--pull")
    state, detail = step(out)
    assert state == _setup.BLOCKED
    assert f"a job is loaded as {UNIT} with no unit file at {host.unit}" in detail
    assert host.writes() == []


def test_an_enable_failure_is_failed_and_names_the_unit_left(host):
    host.sd.knob("fail-enable")
    rc, out, _err = setup(host.env, "--pull")
    assert rc == _setup.EX_FAILED, out
    assert f"systemctl --user enable --now {UNIT} failed" in out
    assert f"the unit file is left in place at {host.unit}" in out
    assert host.unit.is_file()
    assert not (host.home / ".sessionkit" / "mail" / "services" / "puller.json").exists()


def test_no_service_manager_is_blocked_and_nothing_is_written(host, monkeypatch, tmp_path):
    from sessionplatform import services
    monkeypatch.delenv("SESSIONPLATFORM_SERVICE_MANAGER")
    monkeypatch.delenv("SESSIONKIT_SERVICE_MANAGER", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(services, "SYSTEMD_RUNNING", tmp_path / "no-systemd-here")
    rc, out, _err = setup(host.env, "--pull")
    state, detail = step(out)
    assert state == _setup.BLOCKED
    assert "launchd (macOS) or systemd --user (Linux)" in detail
    assert host.sd.calls() == [] and host.launchctl.calls() == []
    assert not host.unit.exists()


def test_a_unit_from_another_interpreter_is_ours():
    unit = ("[Service]\nExecStart=/usr/bin/env -i HOME=/h PATH=/p /elsewhere/python -u -m "
            "sessionmail._puller\n").encode()
    assert _pull_agent.ours_unit(unit)
    assert not _pull_agent.ours_unit(b"[Service]\nExecStart=/x -m sessionmail._puller\n")
    assert not _pull_agent.ours_unit(b"\x00garbage")


@pytest.mark.parametrize("label", ["dev.sessionkit.mail.pull+er", "dev.sessionkit.mail.a b",
                                   "dev/sessionkit"])
def test_a_label_no_unit_name_can_hold_is_refused_never_a_traceback(host, label):
    """The pull config's own label grammar ([A-Za-z0-9][A-Za-z0-9._-]*) is a
    subset of what a unit name may hold, so it refuses these before any unit."""
    host.pull["label"] = label
    host.write()
    rc, out, err = setup(host.env, "--pull", "--dry-run")
    assert rc == _setup.EX_USAGE, out + err
    assert "REFUSED" in err and "pull.label" in err and "Traceback" not in err
    assert host.sd.calls() == []

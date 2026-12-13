"""`message seat agent --install` / `--uninstall` on Linux: a systemd user unit.

The launchd half is tests/test_seat_install.py. Here the same verbs run under
`systemd --user`, through sessionplatform's SystemdUser: the packaged
template is rendered and read into a unit (`ExecStart=message seat agent
ADDRESS SOCKET`, the wrapper that runs `ssh-agent -D -a SOCKET` in the
foreground), written into ~/.config/systemd/user, `systemctl --user
daemon-reload` and `enable --now`, and the effect checked the same way: the
agent answers on its socket holding seat.pub's key.

NO TEST HERE RUNS THE REAL SYSTEMCTL. The conftest's `launchctl_fake` carries
the fake systemctl (tests/fake_systemctl.py) in its `.env`, through
`SESSIONMAIL_SYSTEMCTL`; its `enable --now` starts the unit's ExecStart (the
real `message seat agent`, on a scratch socket in a scratch HOME) and its
`disable --now` TERMs that pid.
"""

from __future__ import annotations

import io
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from sessionmail import _launchd
from test_seat_init import git_env, registry, seat_init, tools  # noqa: F401
from test_seat_install import (ADDRESS, LABEL, MESSAGE, alive, answers, message, pairs,  # noqa: F401
                               scratch, seat)

linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="systemd is Linux's")
pytestmark = linux

UNIT = f"{LABEL}.service"


@pytest.fixture
def sd(seat, launchctl_fake, monkeypatch):
    """The minted seat, its env choosing systemd, and the unit's path."""
    monkeypatch.setenv("SESSIONPLATFORM_SERVICE_MANAGER", "systemd")
    env = dict(seat["env"], SESSIONPLATFORM_SERVICE_MANAGER="systemd")
    unit = Path(env["HOME"]) / ".config" / "systemd" / "user" / UNIT
    return dict(seat, env=env, unit=unit, fake=launchctl_fake.systemctl)


def in_process(verb, *args, env):
    out, err = io.StringIO(), io.StringIO()
    if verb == "install":
        rc = _launchd.install(*args, env=env, out=out, err=err)
    else:
        rc = _launchd.uninstall(*args, env=env, err=err)
    return rc, out.getvalue(), err.getvalue()


def test_install_starts_the_agent_reinstall_is_idempotent_uninstall_takes_it_away(sd):
    env, fake = sd["env"], sd["fake"]
    done = message(env, "seat", "agent", "--install", ADDRESS)
    assert done.returncode == 0, done.stderr
    report = pairs(done.stdout)
    assert report == {"SEAT_LABEL": LABEL, "SEAT_PLIST": str(sd["unit"]),
                      "SEAT_SOCKET": sd["sock"], "SEAT_PUB": str(sd["pub"]),
                      "SEAT_LOG": str(sd["log"])}
    service = (Path(env["HOME"]) / ".sessionkit" / "mail" / "services" / "seat-agents"
               / f"{ADDRESS}.json")
    assert done.stderr == (f"message seat agent: installed and started {UNIT}; "
                           f"the agent answers on {sd['sock']}\n"
                           f"message seat agent: service {service} (enabled: true)\n")
    held = subprocess.run(["ssh-add", "-L"], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "SSH_AUTH_SOCK": sd["sock"]})
    assert sd["pub"].read_text(encoding="utf-8").split()[1] in held.stdout
    # the unit: 0644, the wrapper in the foreground, restarted always, logged
    assert stat.S_IMODE(sd["unit"].stat().st_mode) == 0o644
    text = sd["unit"].read_text(encoding="utf-8")
    assert f"ExecStart={MESSAGE} seat agent {ADDRESS} {sd['sock']}\n" in text
    assert "Restart=always\n" in text and "RestartSec=10\n" in text
    assert f"StandardOutput=append:{sd['log']}\n" in text
    assert f"StandardError=append:{sd['log']}\n" in text
    assert "Environment=PATH=/usr/bin:/bin\n" in text
    assert f"Environment=SESSIONMAIL_HOME={env['SESSIONMAIL_HOME']}\n" in text
    assert "WantedBy=default.target\n" in text
    assert not (Path(env["HOME"]) / "Library").exists(), "nothing under ~/Library on Linux"
    assert [c for c in fake.calls() if c[0] != "show"] == [["daemon-reload"],
                                                           ["enable", "--now", UNIT]]
    pid = fake.units()[UNIT]["pid"]
    assert alive(pid)

    again = message(env, "seat", "agent", "--install", ADDRESS)
    assert again.returncode == 0, again.stderr
    assert again.stdout == done.stdout
    assert "already installed" in again.stderr
    assert fake.verbs().count("enable") == 1, "a re-run never starts twice"

    gone = message(env, "seat", "agent", "--uninstall", ADDRESS)
    assert gone.returncode == 0, gone.stderr
    assert gone.stdout == ""
    assert gone.stderr == (f"message seat agent: stopped and disabled {UNIT}; "
                           f"removed {sd['unit']}\n"
                           f"message seat agent: service {service} (enabled: false)\n")
    assert not sd["unit"].exists()
    assert fake.verbs()[-1] == "daemon-reload"
    assert not alive(pid)
    assert answers(sd["sock"]) == 2
    assert (sd["home"] / "id_ed25519").is_file() and sd["pub"].is_file()
    for said in (done.stderr, again.stderr, gone.stderr):
        assert "launchctl" not in said and "LaunchAgent" not in said

    twice = message(env, "seat", "agent", "--uninstall", ADDRESS)
    assert twice.returncode == 0 and twice.stdout == ""
    assert twice.stderr == (f"message seat agent: nothing installed for {ADDRESS}\n"
                            f"message seat agent: service {service} (enabled: false)\n")


def test_a_plus_seat_is_refused_a_unit_name_cannot_hold_a_plus(sd):
    done = message(sd["env"], "seat", "agent", "--install", "heard+airpods")
    assert done.returncode == 2, done.stderr
    assert "'+'" in done.stderr and "systemd" in done.stderr
    assert done.stderr.rstrip().endswith("Nothing was written.")
    assert not sd["unit"].parent.exists() and sd["fake"].calls() == []


def test_a_failed_enable_removes_the_unit_this_run_wrote(sd):
    sd["fake"].knob("fail-enable")
    done = message(sd["env"], "seat", "agent", "--install", ADDRESS)
    assert done.returncode == 1 and done.stdout == ""
    assert f"systemctl --user enable --now {UNIT} failed" in done.stderr
    assert "Input/output error" in done.stderr
    assert "the unit file this run wrote is removed" in done.stderr
    assert "launchctl" not in done.stderr
    assert not sd["unit"].exists()
    assert sd["fake"].verbs()[-1] == "daemon-reload"


def test_an_agent_that_never_answers_is_stopped_and_rolled_back(sd, monkeypatch):
    monkeypatch.setattr(_launchd, "ANSWER_SECONDS", 0.5)
    monkeypatch.setenv("HOME", sd["env"]["HOME"])   # the fake finds units under its own HOME
    sd["fake"].knob("no-start")
    sd["log"].parent.mkdir(parents=True)
    sd["log"].write_text("message seat agent: FAILED - something the agent said\n", encoding="utf-8")
    rc, out, err = in_process("install", ADDRESS, env=sd["env"])
    assert rc == 1 and out == ""
    assert "did not answer" in err and "stopped and disabled it" in err
    assert "the unit file this run wrote is removed" in err
    assert "something the agent said" in err, "the log's last lines are quoted"
    assert f"journalctl --user -u {UNIT}" in err
    assert not sd["unit"].exists()
    assert ["disable", "--now", UNIT] in sd["fake"].calls()
    assert sd["fake"].units() == {}


def test_a_different_unit_at_the_label_is_never_overwritten(sd):
    sd["unit"].parent.mkdir(parents=True)
    sd["unit"].write_text("[Service]\nExecStart=/bin/true\n", encoding="utf-8")
    done = message(sd["env"], "seat", "agent", "--install", ADDRESS)
    assert done.returncode == 2 and "a different unit file" in done.stderr
    assert "--uninstall bot.alice` first" in done.stderr
    assert sd["unit"].read_text(encoding="utf-8") == "[Service]\nExecStart=/bin/true\n"
    assert "enable" not in sd["fake"].verbs()


def test_a_job_already_holding_the_unit_with_no_file_is_refused(sd):
    sd["fake"].set_unit(UNIT)
    done = message(sd["env"], "seat", "agent", "--install", ADDRESS)
    assert done.returncode == 2 and "a job already holds" in done.stderr
    assert "with no unit file at" in done.stderr
    assert not sd["unit"].exists()
    assert set(sd["fake"].verbs()) == {"show"}


def test_uninstall_refuses_a_unit_that_is_not_ours(sd):
    sd["unit"].parent.mkdir(parents=True)
    sd["unit"].write_text("[Unit]\nDescription=someone else\n\n[Service]\nExecStart=/bin/true\n", encoding="utf-8")
    done = message(sd["env"], "seat", "agent", "--uninstall", ADDRESS)
    assert done.returncode == 2 and "not this tool's to remove" in done.stderr
    assert sd["unit"].exists() and sd["fake"].calls() == []


def test_uninstall_keeps_the_unit_when_disable_fails(sd):
    assert message(sd["env"], "seat", "agent", "--install", ADDRESS).returncode == 0
    sd["fake"].knob("fail-disable")
    done = message(sd["env"], "seat", "agent", "--uninstall", ADDRESS)
    assert done.returncode == 1
    assert f"systemctl --user disable --now {UNIT} failed" in done.stderr
    assert "unit file is kept" in done.stderr and "Traceback" not in done.stderr
    assert sd["unit"].exists()
    sd["fake"].knob("fail-disable", on=False)


def test_the_rendered_unit_carries_the_plists_fields():
    """The unit is the template's plist read into a JobSpec: one source."""
    job = _launchd.Job(address=ADDRESS, label=LABEL, plist="/x/u.service", socket="/x/a.sock",
                       pub="/x/seat.pub", key="/x/id_ed25519",
                       log="/x/l/seat-agent.bot.alice.log", log_dir="/x/l",
                       old_log="/x/o/seat-agent.bot.alice.log", sessionmail_home=None,
                       message="/x/bin/message", domain="systemd --user", manager="systemd")
    text = _launchd.render_unit_for(job).decode()
    assert re.search(r"^ExecStart=/x/bin/message seat agent bot.alice /x/a.sock$", text, re.M)
    assert "SESSIONMAIL_HOME" not in text, "unset by the caller: not pinned"
    assert "Environment=PATH=/usr/bin:/bin" in text
    assert f"Description={LABEL}" in text


def test_every_test_runs_the_fake_never_the_real_systemctl(launchctl_fake):
    """The conftest's fence, for systemd: the variable is the fake, an env
    built from `launchctl_fake.env` carries it, and an env with no variable
    falls back to a path that does not exist (fails closed)."""
    fake = launchctl_fake.systemctl
    assert os.environ[_launchd.SYSTEMCTL_VAR] == str(fake.path)
    assert _launchd.Systemd(os.environ).program() == str(fake.path)
    assert _launchd.Systemd(launchctl_fake.env).program() == str(fake.path)
    assert _launchd.Systemd({}).program() not in ("systemctl", "/usr/bin/systemctl", "/bin/systemctl")
    with pytest.raises(_launchd.Failed, match="could not run"):
        _launchd.systemd_loaded(_launchd.Systemd({}), LABEL)

"""A fake `systemctl --user`: systemd's user manager simulated, with no systemd.

The Linux twin of tests/fake_launchctl.py. `tests/conftest.py` points
`SESSIONMAIL_SYSTEMCTL` at one of these for EVERY test (through the
`launchctl_fake` fixture, whose `.env` carries both variables), so no test
reaches the real systemctl.

It keeps its state in a directory beside itself:

- `calls`        one JSON list per run, the argv after `--user`.
- `units.json`   {unit: {"enabled": bool, "active": bool, "pid": int|null}}.
- knobs, as empty files: `fail-enable` (rc 1, as systemd's own refusal),
  `no-start` (enable, but start nothing), `fail-disable` (rc 1), `nobus`
  (every call fails as a shell with no user bus does).

Unit files are read from `$HOME/.config/systemd/user`, HOME being the
caller's, as `sessionplatform`'s SystemdUser writes them there.

The verbs it knows, as sessionmail uses them:

- `show -p ... -- UNIT...`: one block per unit. A unit with a file or a
  state entry is LoadState=loaded; else not-found (rc 0, as systemd 249).
- `list-units ...`: the units it knows.
- `daemon-reload`: rc 0.
- `enable --now UNIT` / `start UNIT`: reads the unit file (rc 1 when there
  is none), starts its ExecStart in the background, in a new session, with
  its Environment= over HOME and its output appended to its `append:` paths.
- `disable --now UNIT` / `stop UNIT`: TERMs the job's pid, by pid, waits for
  it to go, and marks it inactive (and disabled).
"""

from __future__ import annotations

from sessionplatform.procs import probe as procs_probe  # never os.kill(pid, 0): CTRL_C_EVENT on Windows
import json
import os
import signal
import stat
import sys
import time
from pathlib import Path

FAKE_SYSTEMCTL = r'''#!{python}
import json, os, signal, subprocess, sys, time
from sessionplatform.services.systemd import parse_unit
state = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake-systemctl.d")
os.makedirs(state, exist_ok=True)
args = sys.argv[1:]
with open(os.path.join(state, "calls"), "a") as log:
    log.write(json.dumps(args[1:] if args[:1] == ["--user"] else args) + "\n")
def knob(name):
    return os.path.exists(os.path.join(state, name))
if knob("nobus"):
    sys.stderr.write("Failed to connect to bus: No medium found\n")
    sys.exit(1)
if args[:1] != ["--user"] or len(args) < 2:
    sys.stderr.write("fake systemctl: --user only\n")
    sys.exit(64)
args = args[1:]
units_path = os.path.join(state, "units.json")
units = json.load(open(units_path)) if os.path.exists(units_path) else {}
def save():
    with open(units_path, "w") as f:
        json.dump(units, f)
unit_dir = os.path.join(os.environ.get("HOME", "/"), ".config", "systemd", "user")
def unit_file(unit):
    return os.path.join(unit_dir, unit)
def stop(unit):
    u = units.get(unit)
    if not u:
        return
    pid = u.get("pid")
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        for _ in range(100):
            try:
                procs_probe(pid)
            except ProcessLookupError:
                break
            time.sleep(0.05)
    u["active"], u["pid"] = False, None
def start(unit):
    try:
        text = open(unit_file(unit)).read()
    except OSError:
        sys.stderr.write("Failed to start %s: Unit %s not found.\n" % (unit, unit))
        sys.exit(1)
    u = units.setdefault(unit, {"enabled": False, "active": False, "pid": None})
    if u.get("active"):
        return
    pid = None
    if not knob("no-start"):
        job = parse_unit(text)
        env = {"HOME": os.environ.get("HOME", "/")}
        env.update(job.get("EnvironmentVariables", {}))
        out = open(job.get("StandardOutPath", os.devnull), "a")
        err = open(job.get("StandardErrorPath", os.devnull), "a")
        proc = subprocess.Popen(job["ProgramArguments"], env=env, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=err, start_new_session=True, cwd="/")
        pid = proc.pid
    u["active"], u["pid"] = True, pid
verb = args[0]
if verb == "daemon-reload":
    sys.exit(0)
if verb == "show":
    names = args[args.index("--") + 1:]
    blocks = []
    for unit in names:
        u = units.get(unit)
        if u is None and not os.path.exists(unit_file(unit)):
            props = {"LoadState": "not-found", "ActiveState": "inactive", "SubState": "dead",
                     "MainPID": "0", "UnitFileState": ""}
        else:
            u = u or {}
            active = bool(u.get("active"))
            props = {"LoadState": "loaded",
                     "ActiveState": "active" if active else "inactive",
                     "SubState": "running" if active else "dead",
                     # a job the no-start knob held: running, with a pid no process has
                     "MainPID": str(u.get("pid") or (999999 if active else 0)),
                     "ExecMainCode": "0", "ExecMainStatus": "0",
                     "UnitFileState": "enabled" if u.get("enabled") else "disabled",
                     "Restart": "always"}
        blocks.append("\n".join("%s=%s" % kv for kv in {"Id": unit, **props}.items()))
    print("\n\n".join(blocks))
    sys.exit(0)
if verb == "list-units":
    for unit, u in units.items():
        print("%s loaded %s x" % (unit, "active running" if u.get("active") else "inactive dead"))
    sys.exit(0)
if verb in ("enable", "start"):
    unit = args[-1]
    if knob("fail-enable"):
        sys.stderr.write("Failed to %s unit: Input/output error\n" % verb)
        sys.exit(1)
    if verb == "enable" and not os.path.exists(unit_file(unit)):
        sys.stderr.write("Failed to enable unit: Unit file %s does not exist.\n" % unit)
        sys.exit(1)
    if verb == "enable":
        units.setdefault(unit, {"enabled": False, "active": False, "pid": None})["enabled"] = True
    if verb == "start" or "--now" in args:
        start(unit)
    save()
    sys.exit(0)
if verb in ("disable", "stop"):
    unit = args[-1]
    if knob("fail-disable"):
        sys.stderr.write("Failed to %s unit: Input/output error\n" % verb)
        sys.exit(1)
    if verb == "disable" and unit in units:
        units[unit]["enabled"] = False
    if verb == "stop" or "--now" in args:
        stop(unit)
    if unit in units and not units[unit]["enabled"] and not units[unit]["active"]:
        del units[unit]
    save()
    sys.exit(0)
sys.stderr.write("fake systemctl: unknown use: %s\n" % " ".join(args))
sys.exit(64)
'''


class FakeSystemctl:
    """The suite's fake, as a test sees it."""

    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "systemctl"
        self.path.write_text(FAKE_SYSTEMCTL.replace("{python}", sys.executable, 1), encoding="utf-8")
        self.path.chmod(self.path.stat().st_mode | stat.S_IEXEC)
        self.state = directory / "fake-systemctl.d"
        self.state.mkdir(exist_ok=True)

    @property
    def env(self) -> dict[str, str]:
        return {"SESSIONMAIL_SYSTEMCTL": str(self.path)}

    def calls(self) -> list[list[str]]:
        log = self.state / "calls"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    def verbs(self) -> list[str]:
        return [call[0] for call in self.calls()]

    def knob(self, name: str, on: bool = True) -> None:
        path = self.state / name
        if on:
            path.write_text("", encoding="utf-8")
        elif path.exists():
            path.unlink()

    def units(self) -> dict[str, dict]:
        path = self.state / "units.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def set_unit(self, unit: str, **fields) -> None:
        """Mark UNIT in the fake manager, as if the user had loaded it."""
        units = self.units()
        units[unit] = {"enabled": True, "active": True, "pid": None, **fields}
        (self.state / "units.json").write_text(json.dumps(units), encoding="utf-8")

    def forget(self) -> None:
        log = self.state / "calls"
        if log.exists():
            log.unlink()

    def stop_all(self) -> None:
        """Teardown: TERM, then KILL, every pid a start began, by pid."""
        for unit in self.units().values():
            pid = unit.get("pid")
            if not pid:
                continue
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    break
                for _ in range(40):
                    try:
                        procs_probe(pid)
                    except ProcessLookupError:
                        break
                    time.sleep(0.05)
                else:
                    continue
                break

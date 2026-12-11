"""The puller's LaunchAgent: resolve the job, render its plist, install it.

`message setup --pull` (the `pull-agent` step in `_setup`) is the only
caller. The job is `<interpreter> -u -m sessionmail._puller`, where the
interpreter is the one that ran setup.

The job reads its config from the settings file, never from setup's
environment: the plist carries only PATH and HOME, and no config value and
no secret. So `resolve` reads the pull config twice, once with setup's
environment and once with the job's exactly, and refuses when the two
disagree (a key set only by a variable, or a variable that moves a value).
The plist is rendered from the JOB's config.

A plist at the target that is not a sessionmail puller is never overwritten,
and a job loaded under the label with no plist at the target is never booted
out: the label is configurable, and a host may already run a puller of its
own under it. OUR puller's plist is replaced; nobody else's.

Once the job is loaded, the install declares it in its service file,
`~/.sessionkit/mail/services/puller.json` (`_service_file`, the one writer),
so `sessionkit service` finds it. Only for a label under the kit's
`dev.sessionkit.mail.` prefix: a host that chose another label runs a job the
kit does not manage, and gets no file. There is no uninstall verb for the
puller, so nothing writes `enabled: false` here.

Seams, each the same shape as `_launchd`'s: `launchctl` is
`_launchd.launchctl` (`$SESSIONMAIL_LAUNCHCTL`), `plutil` is
`$SESSIONMAIL_PLUTIL` (else /usr/bin/plutil). `on_macos`, `uid`,
`interpreter` and `listening` are module functions a test patches.

On Linux the job is a systemd user unit instead, through sessionplatform's
SystemdUser (`_launchd.Systemd`, `$SESSIONMAIL_SYSTEMCTL`):
~/.config/systemd/user/<label>.service, `systemctl --user daemon-reload`,
then `enable --now`; a changed unit of ours is `disable --now` first. The
PATH-and-HOME rule holds there too, and more strictly than an Environment=
line could keep it: systemd's user manager hands a unit whatever environment
was imported into it, so the unit runs the puller under `/usr/bin/env -i
HOME=<home> PATH=<JOB_PATH>`, exactly the environment `resolve` compared.
There is no plutil there: the unit is rendered by sessionplatform and not
linted. A unit at the target that does not run the puller is never
overwritten, and one loaded with no file at the target is never stopped.
"""

from __future__ import annotations

import os
import plistlib
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from sessionplatform.services import JobSpec, render_unit
from sessionplatform.services.systemd import parse_unit, unit_name

from . import _launchd, _service_file, _settings

#: The job's PATH: generic install prefixes, so `postmap`, notmuch, the
#: tailscale CLI and the secret command's tools are found under launchd.
JOB_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
#: How the job runs the puller, after the interpreter.
MODULE_ARGS = ("-u", "-m", "sessionmail._puller")
THROTTLE_SECONDS = 30
#: The job's log, in the package's log folder (`_settings.log_dir`), never
#: under `pull.state_dir`: a log is not state, so moving the state dir does
#: not move it. A puller installed before 0.3.2 logs to
#: `<pull.state_dir>/log/puller.log` until `message setup --pull` renders its
#: plist again; that old file is left where it is.
LOG_NAME = "puller.log"
#: On Linux the unit runs the puller under this, with `-i`: no variable
#: reaches it but the two `job_env` names.
ENV_PROGRAM = "/usr/bin/env"

#: The seam for plutil, as `_launchd.LAUNCHCTL_VAR` is for launchctl.
PLUTIL_VAR = "SESSIONMAIL_PLUTIL"
DEFAULT_PLUTIL = "/usr/bin/plutil"
PLUTIL_TIMEOUT = 30.0

#: The puller's service file, `services/puller.json`: one puller per host, so
#: the file keeps this stem whatever its label's tail (the `name` in it).
SERVICE_STEM = "puller"
#: The command that installs the puller, as a user types it.
SERVICE_INSTALL = "message setup --pull"

#: How long a booted-out job has to go before the install is FAILED, and
#: how long the listener has to answer. Module values a test shortens.
GONE_SECONDS = 10.0
POLL_SECONDS = 0.1
LISTEN_SECONDS = 2.0


class Refused(Exception):
    """The pull config cannot be installed as a job: setup refuses the plan."""


class Failed(Exception):
    """A tool failed while installing; the message names what is left where."""


class Undeclared(Failed):
    """The job is installed and loaded, but its service file could not be
    written: the launchd act stands, and a re-run writes the file."""


@dataclass(frozen=True)
class Job:
    """The LaunchAgent to install, built from the job's own config."""

    config: object          # _puller.Config, resolved with the job's environment
    label: str
    home: Path
    plist: Path             # <home>/Library/LaunchAgents/<label>.plist; Linux: the unit file
    log: Path               # <log_dir>/puller.log, whatever pull.state_dir is
    domain: str             # gui/<uid>; Linux: "systemd --user"
    body: bytes             # the rendered plist (Linux: unit)
    manager: str = "launchd"   # or "systemd"

    @property
    def target(self) -> str:
        if self.manager == "systemd":
            return unit_name(self.label)
        return f"{self.domain}/{self.label}"

    @property
    def file_word(self) -> str:
        return "unit file" if self.manager == "systemd" else "plist"

    @property
    def job_word(self) -> str:
        return "systemd unit" if self.manager == "systemd" else "LaunchAgent"


@dataclass(frozen=True)
class Seen:
    """What is at the target now (read only)."""

    foreign: str            # why the target is not ours to touch; "" when it is
    current: bytes | None   # the plist's bytes at the target, None when absent
    loaded: bool


# -- seams -----------------------------------------------------------------------

def on_macos() -> bool:
    return sys.platform == "darwin"


def uid() -> int:
    return os.getuid()


def interpreter() -> str:
    return sys.executable


def listening(host: str, port: int) -> bool:
    """Whether something accepts a TCP connection at HOST:PORT. Connects and
    closes; sends nothing."""
    try:
        with socket.create_connection((host, port), timeout=LISTEN_SECONDS):
            return True
    except OSError:
        return False


def manager_problem() -> str:
    """"" when this system can run the job (launchd on macOS, systemd --user
    on Linux), else why not, in one line."""
    if on_macos():
        return ""
    why = _launchd.systemd_here()
    return f"{_launchd.NO_MANAGER}: {why}" if why else ""


def plutil_path(env: Mapping[str, str]) -> str:
    return env.get(PLUTIL_VAR) or DEFAULT_PLUTIL


# -- resolve and render ----------------------------------------------------------

def job_env(home: str) -> dict[str, str]:
    """The job's environment, exactly: what the plist gives it."""
    return {"HOME": home, "PATH": JOB_PATH}


def _shown(value: object) -> str:
    if value is None or value == "" or value == ():
        return "(unset)"
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], int):
        return f"{value[0]}:{value[1]}"         # the listener, as it is written
    if isinstance(value, tuple):
        return ",".join(str(v) for v in value)
    return str(value)


def resolve(env: Mapping[str, str]) -> Job:
    """The job for ENV's host, or Refused naming every reason at once: a
    required key unset, a key set only in this environment, a value that a
    variable here moves, or nothing to pull."""
    from . import _puller
    systemd = not on_macos()
    agent = "systemd unit" if systemd else "LaunchAgent"
    mine = _puller.config(env)
    if isinstance(mine, _puller.Missing):
        raise Refused(mine.why().removeprefix("REFUSED - "))
    home = (env.get("HOME") or "").strip()
    if not home:
        raise Refused(f"HOME is not set: the systemd unit is written under "
                      f"$HOME/.config/systemd/user" if systemd else
                      "HOME is not set: the LaunchAgent is written under "
                      "$HOME/Library/LaunchAgents")
    theirs = _puller.config(job_env(home))
    reasons: list[str] = []
    if isinstance(theirs, _puller.Missing):
        for key in theirs.keys:
            reasons.append(f"{key} ({_settings.KEYS[key].var}) is set only in the environment; "
                           f"the {agent} reads {_settings.SHOWN}: write {key} there")
        for key, why in theirs.invalid:
            reasons.append(f"{key} in {_settings.SHOWN} is not usable ({why}); this shell's "
                           f"{_settings.KEYS[key].var} hides it from you, not from the "
                           f"{agent}")
        if theirs.unreadable:
            reasons.append(f"the {agent} could not read {_settings.SHOWN}: "
                           f"{theirs.unreadable}")
        raise Refused("; ".join(reasons))
    for d in mine.differences(theirs):
        names = " or ".join(d.variables)
        reasons.append(f"{d.key} ({names}): the {agent} would use {_shown(d.theirs)}, "
                       f"this shell {_shown(d.mine)}: unset {names} or write {d.key} into "
                       f"{_settings.SHOWN}")
    if reasons:
        raise Refused("; ".join(reasons))
    if not theirs.unsorted_box and not _puller.read_boxes(theirs.boxes_file):
        raise Refused(f"nothing to pull: {theirs.boxes_file} names no box and pull.unsorted_box "
                      f"is unset. Write one box per line there (pull.boxes_file), or set "
                      f"pull.unsorted_box")
    log = _settings.log_dir(job_env(home)) / LOG_NAME
    if systemd:
        unit = _launchd.Systemd({}).job_path(theirs.label, Path(home))
        body = render_unit_body(theirs.label, interpreter(), home, log)
        return Job(config=theirs, label=theirs.label, home=Path(home), plist=unit, log=log,
                   domain="systemd --user", body=body, manager="systemd")
    plist = Path(home) / "Library" / "LaunchAgents" / f"{theirs.label}.plist"
    body = render(theirs.label, interpreter(), home, log)
    return Job(config=theirs, label=theirs.label, home=Path(home), plist=plist, log=log,
               domain=f"gui/{uid()}", body=body)


def render(label: str, python: str, home: str, log: Path) -> bytes:
    """The plist's bytes: the same input gives the same bytes (`plistlib`,
    keys sorted), so a second run can compare them."""
    return plistlib.dumps({
        "Label": label,
        "ProgramArguments": [python, *MODULE_ARGS],
        "EnvironmentVariables": job_env(home),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": THROTTLE_SECONDS,
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }, sort_keys=True)


def render_unit_body(label: str, python: str, home: str, log: Path) -> bytes:
    """The systemd unit's bytes, the plist's job in systemd's words: run at
    login, restarted always, 30 s apart, logged to LOG, under `env -i` with
    PATH and HOME alone (`job_env`)."""
    pinned = tuple(f"{k}={v}" for k, v in sorted(job_env(home).items()))
    return render_unit(JobSpec(
        label=label, argv=(ENV_PROGRAM, "-i", *pinned, python, *MODULE_ARGS),
        keepalive=True, throttle=THROTTLE_SECONDS, stdout=str(log), stderr=str(log),
        run_at_load=True)).encode("utf-8")


def ours_unit(data: bytes) -> bool:
    """Whether DATA is a unit that runs the sessionmail puller (any
    interpreter) as `render_unit_body` does: under `env -i`, PATH and HOME."""
    try:
        args = parse_unit(data.decode("utf-8")).get("ProgramArguments") or []
    except (UnicodeDecodeError, ValueError):
        return False
    n = len(MODULE_ARGS)
    return (len(args) == 5 + n and args[0] == ENV_PROGRAM and args[1] == "-i"
            and all("=" in a for a in args[2:4]) and tuple(args[-n:]) == MODULE_ARGS)


def ours(data: bytes) -> bool:
    """Whether DATA is a plist that runs the sessionmail puller (any
    interpreter)."""
    try:
        got = plistlib.loads(data)
    except Exception:  # noqa: BLE001 - anything plistlib cannot read is not ours
        return False
    if not isinstance(got, dict):
        return False
    args = got.get("ProgramArguments")
    return (isinstance(args, list) and len(args) == 1 + len(MODULE_ARGS)
            and tuple(args[1:]) == MODULE_ARGS)


# -- read ------------------------------------------------------------------------

def _launchctl(env: Mapping[str, str], *args: str) -> subprocess.CompletedProcess:
    """`_launchd.launchctl`, its could-not-run as this module's Failed."""
    try:
        return _launchd.launchctl(env, *args)
    except _launchd.Failed as exc:
        raise Failed(str(exc)) from exc


def loaded(job: Job, env: Mapping[str, str]) -> bool:
    """`launchctl print gui/<uid>/<label>`: rc 0 means loaded. On Linux, the
    unit runs, has failed, or is enabled (`_launchd.systemd_loaded`)."""
    if job.manager == "systemd":
        try:
            return _launchd.systemd_loaded(_launchd.Systemd(env), job.label)
        except _launchd.Failed as exc:
            raise Failed(str(exc)) from exc
    return _launchctl(env, "print", job.target).returncode == 0


def _systemctl(env: Mapping[str, str], *args: str):
    """`systemctl --user ARGS` through `_launchd`'s seam, its could-not-run as Failed."""
    try:
        return _launchd._systemctl(_launchd.Systemd(env), *args)
    except _launchd.Failed as exc:
        raise Failed(str(exc)) from exc


def see(job: Job, env: Mapping[str, str]) -> Seen:
    """What is at the target, read only. Raises Failed when launchctl
    cannot run."""
    is_loaded = loaded(job, env)
    path, word = job.plist, job.file_word
    is_ours = ours_unit if job.manager == "systemd" else ours
    if os.path.islink(path):
        return Seen(f"{path} is a link, not a sessionmail puller's {word}", None, is_loaded)
    if os.path.lexists(path):
        if not path.is_file():
            return Seen(f"{path} is not a file", None, is_loaded)
        try:
            data = path.read_bytes()
        except OSError as exc:
            return Seen(f"{path} cannot be read ({exc.strerror or exc})", None, is_loaded)
        if not is_ours(data):
            return Seen(f"a {word} that is not a sessionmail puller is at {path}", data,
                        is_loaded)
        return Seen("", data, is_loaded)
    if is_loaded:
        return Seen(f"a job is loaded as {job.target} with no {word} at {path}", None, True)
    return Seen("", None, False)


# -- install ---------------------------------------------------------------------

def _words(done: subprocess.CompletedProcess) -> str:
    said = " ".join((done.stderr or done.stdout or "").split())
    return f"rc {done.returncode}" + (f": {said}" if said else "")


def lint(path: Path, env: Mapping[str, str]) -> None:
    """`plutil -lint PATH`, or Failed."""
    tool = plutil_path(env)
    try:
        done = subprocess.run([tool, "-lint", str(path)], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=dict(env), check=False,
                              timeout=PLUTIL_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Failed(f"plutil could not run ({tool}: {exc})") from exc
    if done.returncode != 0:
        raise Failed(f"plutil -lint refused the rendered plist ({_words(done)})")


def _gone(job: Job, env: Mapping[str, str], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        if not loaded(job, env):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)


def install(job: Job, env: Mapping[str, str]) -> str:
    """Write, lint, put in place, reload. Returns what it did; raises Failed
    naming what is left where."""
    if job.manager == "systemd":
        return _install_systemd(job, env)
    _settings.make_log_dir(job_env(str(job.home)))   # 0700 when made: a log names boxes
    job.plist.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{job.label}.", suffix=".plist",
                               dir=job.plist.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(job.body)
        os.chmod(tmp, 0o644)
        lint(Path(tmp), env)
        seen = see(job, env)               # again: nothing foreign arrived meanwhile
        if seen.foreign:
            raise Failed(f"{seen.foreign}: it is never overwritten")
        os.replace(tmp, job.plist)
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise
    did = [f"wrote {job.plist}"]
    if seen.loaded:
        off = _launchctl(env, "bootout", job.target)
        if not _gone(job, env, GONE_SECONDS):
            raise Failed(f"{job.target} is still loaded {GONE_SECONDS:g} s after its bootout "
                         f"({_words(off)}); no bootstrap was attempted. The new plist is at "
                         f"{job.plist}")
        did.append(f"booted out {job.target}")
    on = _launchctl(env, "bootstrap", job.domain, str(job.plist))
    if on.returncode != 0:
        raise Failed(f"launchctl bootstrap {job.domain} {job.plist} failed ({_words(on)}); "
                     f"the plist is left in place at {job.plist}")
    if not loaded(job, env):
        raise Failed(f"launchctl bootstrap {job.domain} {job.plist} returned 0, but "
                     f"{job.target} is not loaded; the plist is left in place")
    did.append(f"bootstrapped {job.target}")
    return ", ".join(did)


def _install_systemd(job: Job, env: Mapping[str, str]) -> str:
    """`install` in systemd's words: write, put in place, `disable --now` our
    loaded unit, reload, `enable --now`. No lint: there is no plutil."""
    unit, path = job.target, job.plist
    _settings.make_log_dir(job_env(str(job.home)))   # 0700 when made: a log names boxes
    path.parent.mkdir(parents=True, exist_ok=True)
    # Not *.service: a reload in between never reads the half-written file.
    fd, tmp = tempfile.mkstemp(prefix=f".{job.label}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(job.body)
        os.chmod(tmp, 0o644)
        seen = see(job, env)               # again: nothing foreign arrived meanwhile
        if seen.foreign:
            raise Failed(f"{seen.foreign}: it is never overwritten")
        os.replace(tmp, path)
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise
    did = [f"wrote {path}"]
    if seen.loaded:
        off = _systemctl(env, "disable", "--now", unit)
        if not _gone(job, env, GONE_SECONDS):
            raise Failed(f"{unit} is still loaded {GONE_SECONDS:g} s after systemctl --user "
                         f"disable --now ({_launchd._ran_words(off)}); no start was attempted. "
                         f"The new unit file is at {path}")
        did.append(f"stopped {unit}")
    _systemctl(env, "daemon-reload")
    on = _systemctl(env, "enable", "--now", unit)
    if on.rc != 0:
        raise Failed(f"systemctl --user enable --now {unit} failed "
                     f"({_launchd._ran_words(on)}); the unit file is left in place at {path} "
                     f"(journalctl --user -u {unit})")
    if not loaded(job, env):
        raise Failed(f"systemctl --user enable --now {unit} returned 0, but {unit} is not "
                     "loaded; the unit file is left in place")
    did.append(f"enabled and started {unit}")
    return ", ".join(did)


# -- the service file --------------------------------------------------------------

def service_target(job: Job) -> Path | None:
    """`<home>/.sessionkit/mail/services/puller.json`, or None when the job's
    label is not under `_service_file.LABEL_PREFIX` (no file for it)."""
    try:
        _service_file.name_of(job.label)
    except ValueError:
        return None
    return _service_file.path(SERVICE_STEM, env={"HOME": str(job.home)})


def service_record(job: Job) -> dict:
    """The puller's service file: its label, its name (the label's tail) and
    the verb that installs it. No `uninstall`: there is none. No `port`: the
    puller listens on nothing; it hands mail to `pull.listener`."""
    return _service_file.record(enabled=True, label=job.label, install=SERVICE_INSTALL)


def service_current(job: Job) -> bool:
    """Whether the service file needs no write: it holds exactly the bytes
    the install would write, or the label gets no file. Reads only."""
    target = service_target(job)
    if target is None:
        return True
    want = _service_file.render(service_record(job)).encode()
    try:
        return not target.is_symlink() and target.read_bytes() == want
    except OSError:
        return False


def declare(job: Job) -> str:
    """Write the service file once the job is loaded. Returns the line to
    print; raises Undeclared (the launchd act stands) when the write fails."""
    target = service_target(job)
    if target is None:
        return (f"no service file: {job.label} is not under "
                f"{_service_file.LABEL_PREFIX}, so the kit does not manage it")
    line, ok = _service_file.declare(service_record(job), target)
    if not ok:
        raise Undeclared(f"{line}. {job.target} is installed and loaded")
    return line

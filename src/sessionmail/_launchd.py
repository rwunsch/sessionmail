"""The seat agent's LaunchAgent: render it, load it, unload it.

`message seat agent --install ADDRESS [SOCKET]` and `--uninstall ADDRESS`.
A seat with no Claude session (a bot) signs through its own ssh-agent, and
that agent has to come back after a reboot: launchd keeps it alive. This
module renders the packaged template (`seat/seat-agent.plist.template`),
writes it into `~/Library/LaunchAgents`, loads it with `launchctl
bootstrap`, and checks the effect: the agent answers on its socket and
holds seat.pub's key. `--uninstall` boots the job out and removes the plist.
It never touches the key, the registry or the cert, and never deletes or
moves a log, new or old (`_settings.log_dir`, `_settings.old_log_dir`).

Once the agent answers, `--install` declares the job in its service file,
`~/.sessionkit/mail/services/seat-agents/<address>.json` with `enabled:
true`, so `sessionkit service` finds it (`_service_file`, the one writer).
`--uninstall` keeps the file and writes `enabled: false`. A failed write
never undoes the launchd act: it says so and exits 3, its own code, so a
caller never reads it as a failed install or uninstall.

Streams and exits follow `seat init`'s convention:

- stdout: the success report only (`--install`'s KEY=VALUE lines).
- stderr: narration, refusals (`REFUSED - ... Nothing was written.`) and
  failures (`FAILED - ...`, naming what was put back).
- 0 done · 1 launchctl failed, a plist write or removal failed, or the
  agent never answered, rolled back · 2 usage or refused, nothing written ·
  3 the launchd act is done (`--install`: the job is loaded, its agent
  answers and the report is on stdout, whole; `--uninstall`: the job is
  gone) but the service file could not be written. Re-run the same verb
  to write it.

`launchctl` is `$SESSIONMAIL_LAUNCHCTL` when set and not empty, else
`/bin/launchctl`: the same seam as `SESSIONMAIL_SENDMAIL`. The test suite
points it at a fake for every test, so no test reaches the real launchd.

On Linux the job is a systemd user unit instead, through sessionplatform's
SystemdUser: the same template is rendered, read back and turned into a
JobSpec (`spec_from_plist`), and its unit is written into
~/.config/systemd/user, `systemctl --user daemon-reload`, then `enable --now`.
The unit runs the same wrapper (`message seat agent ADDRESS SOCKET`, which
keeps `ssh-agent -D -a SOCKET` in the foreground) with Restart=always, and
the install checks the same effect. `--uninstall` is `disable --now`, the
unit file removed, and a reload. `systemctl` is `$SESSIONMAIL_SYSTEMCTL`,
else sessionplatform's own variables, else `systemctl`. A plus address is
refused there: a unit name cannot hold a '+'. macOS is exactly as it was.
"""

from __future__ import annotations

import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import IO, Mapping
from xml.sax.saxutils import escape

from pathlib import Path

from sessionplatform import services
from sessionplatform.services import JobSpec, render_unit
from sessionplatform.services.systemd import (SYSTEMCTL_VARS, SystemdUser, parse_show,
                                              to_listed, unit_name)

from . import _service_file, _settings

PROG = "message seat agent"

EX_OK = 0
EX_FAILED = 1
EX_REFUSED = 2
#: The launchd act is done but the service file was not written: the job
#: stands as the verb made it. Never a failed install: a re-run writes it.
EX_UNDECLARED = 3

#: The seam: a launchctl of the caller's choosing (a test's fake).
LAUNCHCTL_VAR = "SESSIONMAIL_LAUNCHCTL"
DEFAULT_LAUNCHCTL = "/bin/launchctl"
#: Linux's seam, the same shape: a systemctl of the caller's choosing.
SYSTEMCTL_VAR = "SESSIONMAIL_SYSTEMCTL"
DEFAULT_SYSTEMCTL = "systemctl"

#: The kit's launchd family for mail, as the template's Label has it.
LABEL_PREFIX = "dev.sessionkit.mail.seat-agent."
#: The wrapper's own rules (seat/seat-agent): the address, and the socket
#: cap. macOS's sun_path is 104 bytes with its NUL. The address is seat
#: init's grammar (seat_init.ADDRESS): a name, or ONE '+' between two names
#: (heard+airpods). A '+' is used verbatim, never mapped: in the Label
#: (launchd.plist(5): any string; launchctl reads `gui/<uid>/<label>` with
#: '/' as its only separator, and no address holds a '/'), the plist and log
#: file names, and the default socket path under seat-keys/<address>/.
#: `\Z`, not `$`: under re.match a `$` also matches before a trailing newline,
#: so 'heard+airpods\n' would pass (seat_init.ADDRESS ends in `\Z` too).
ADDRESS_RE = re.compile(r"[a-z0-9][a-z0-9._-]*(?:\+[a-z0-9][a-z0-9._-]*)?\Z")
SOCK_MAX = 103
PLACEHOLDER = re.compile(r"@([A-Z_]+)@")
#: One fill's tokens: a whole XML comment, or a placeholder outside one.
FILL = re.compile(r"<!--(?P<comment>.*?)-->|@(?P<name>[A-Z_]+)@", re.S)
#: The template's SESSIONMAIL_HOME entry, rendered only when the caller set
#: SESSIONMAIL_HOME; else it is dropped whole.
PINNED_HOME = ("    <key>SESSIONMAIL_HOME</key>\n"
               "    <string>@SESSIONMAIL_HOME@</string>\n")

#: How long the agent has to answer after a load, and the job to go after
#: a bootout. Module values, so a test can shorten them in-process.
ANSWER_SECONDS = 10.0
GONE_SECONDS = 5.0
POLL_SECONDS = 0.1
#: How many lines of the job's log a failure quotes.
LOG_TAIL = 8

#: The packaged template, beside this module's real path.
TEMPLATE = os.path.join(os.path.dirname(os.path.realpath(__file__)), "seat",
                        "seat-agent.plist.template")


class Refused(Exception):
    """Exit 2: usage or refused, nothing written."""


class Failed(Exception):
    """Exit 1: a tool failed; the message names what was put back."""


@dataclass(frozen=True)
class Job:
    address: str
    label: str
    plist: str          # ~/Library/LaunchAgents/<label>.plist
    socket: str
    pub: str
    key: str
    log: str            # <log_dir>/seat-agent.<address>.log
    log_dir: str        # _settings.log_dir(), the ONE resolver
    old_log: str        # the pre-0.3.2 log, a READ fallback only (until 0.3.3)
    sessionmail_home: str | None   # the caller's own $SESSIONMAIL_HOME, absolute; None: unset
    message: str        # `command -v message`, not resolved
    domain: str         # gui/<uid>; "systemd --user" on Linux
    manager: str = "launchd"   # or "systemd": `plist` is then the unit file

    @property
    def target(self) -> str:
        if self.manager == "systemd":
            return unit_name(self.label)
        return f"{self.domain}/{self.label}"


def label_for(address: str) -> str:
    return LABEL_PREFIX + address


#: The folder under `~/.sessionkit/mail/services/` that holds one service
#: file per seat agent, `<address>.json` (the kit's per-agent depth).
SERVICE_GROUP = "seat-agents"


def service_record(address: str, *, enabled: bool) -> dict:
    """The seat agent's service file, as `sessionkit service` reads it: its
    label, the agent it serves, the two verbs as a user types them, and the
    call hazard (a phone seat signs through this agent, so a restart during
    a live call can drop it). No `port`: the agent listens on a socket."""
    return _service_file.record(
        enabled=enabled, label=label_for(address),
        install=f"{PROG} --install {address}", uninstall=f"{PROG} --uninstall {address}",
        hazard=["call"], agent=address)


def _declare(address: str, home: str, *, enabled: bool, err: IO[str]) -> bool:
    """Write the seat's service file, ENABLED, and say so on ERR. A write that
    fails says so too, naming that the launchd act stands; False then."""
    target = _service_file.path(address, group=SERVICE_GROUP, env={"HOME": home})
    line, ok = _service_file.declare(service_record(address, enabled=enabled), target)
    if ok:
        err.write(f"{PROG}: {line}\n")
    else:
        stands = ("The job is installed and its agent answers; re-run --install"
                  if enabled else "The job is uninstalled; re-run --uninstall")
        err.write(f"{PROG}: FAILED - {line}. {stands} to write the file\n")
    return ok


def launchctl_path(env: Mapping[str, str]) -> str:
    return env.get(LAUNCHCTL_VAR) or DEFAULT_LAUNCHCTL


def launchctl(env: Mapping[str, str], *args: str) -> subprocess.CompletedProcess:
    """Run launchctl ARGS (the seam's, else /bin/launchctl), output captured.
    A launchctl that cannot be started is a Failed, before anything moves."""
    path = launchctl_path(env)
    try:
        return subprocess.run([path, *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=dict(env), check=False)
    except OSError as exc:
        raise Failed(f"launchctl could not run ({path}: {exc.strerror or exc})") from exc


def _words(done: subprocess.CompletedProcess) -> str:
    said = " ".join((done.stderr or done.stdout or "").split())
    return f"rc {done.returncode}" + (f": {said}" if said else "")


# -- systemd --user (Linux) ----------------------------------------------------

class Systemd(SystemdUser):
    """sessionplatform's SystemdUser, its systemctl read from ENV as
    launchctl's is: `$SESSIONMAIL_SYSTEMCTL`, else sessionplatform's own
    variables, else DEFAULT_SYSTEMCTL (which the test suite points at a path
    that does not exist, so an env that lost the variable fails closed)."""

    def __init__(self, env: Mapping[str, str]):
        super().__init__()
        self._env = env

    def program(self) -> str:
        for var in (SYSTEMCTL_VAR, *SYSTEMCTL_VARS):
            if self._env.get(var):
                return self._env[var]
        return DEFAULT_SYSTEMCTL


_SHOW = "LoadState,ActiveState,SubState,MainPID,ExecMainCode,ExecMainStatus,UnitFileState"


def systemd_loaded(sd: SystemdUser, label: str) -> bool:
    """launchd's "loaded", in systemd's words: the unit runs, has failed, or
    is enabled (sessionplatform's `to_listed`). Any label, not only the kit's
    prefix. Raises Failed when systemctl cannot run or answer."""
    ran = _systemctl(sd, "show", "-p", _SHOW, "--", unit_name(label))
    if ran.rc != 0:
        raise Failed(f"systemctl --user show {unit_name(label)} failed ({_ran_words(ran)})")
    blocks = parse_show(ran.out)
    return bool(blocks) and to_listed(blocks[0]) is not None


def _systemctl(sd: SystemdUser, *args: str):
    """`sd.systemctl(ARGS)`, its could-not-run and no-bus as this module's Failed."""
    try:
        return sd.systemctl(*args)
    except (services.Unreachable, services.Failed) as exc:
        raise Failed(f"systemctl --user {' '.join(args)} could not run ({exc})") from exc


def _ran_words(ran) -> str:
    said = " ".join(ran.out.split())
    return f"rc {ran.rc}" + (f": {said}" if said else "")


def spec_from_plist(data: dict) -> JobSpec:
    """A launchd job's plist (as plistlib reads it) as a JobSpec: KeepAlive is
    keepalive, ThrottleInterval throttle, RunAtLoad run_at_load, the two log
    paths stdout and stderr, EnvironmentVariables env, WorkingDirectory
    workdir. ProcessType has no systemd twin and is dropped."""
    keep = data.get("KeepAlive", False)
    if isinstance(keep, dict):
        keep = "on-failure" if keep.get("SuccessfulExit") is False else bool(keep)
    return JobSpec(label=data["Label"], argv=tuple(data["ProgramArguments"]),
                   env=dict(data.get("EnvironmentVariables", {})),
                   workdir=data.get("WorkingDirectory"), keepalive=keep,
                   throttle=data.get("ThrottleInterval"),
                   stdout=data.get("StandardOutPath"), stderr=data.get("StandardErrorPath"),
                   run_at_load=bool(data.get("RunAtLoad", False)))


def render_unit_for(job: Job, template: bytes | None = None) -> bytes:
    """The seat agent's systemd unit: the packaged template rendered for JOB
    (`render`, every check it makes), read back, and written as a unit."""
    if template is None:
        with open(TEMPLATE, "rb") as f:
            template = f.read()
    return render_unit(spec_from_plist(plistlib.loads(render(template, job)))).encode("utf-8")


def _ours_unit(data: bytes, label: str) -> bool:
    """Whether DATA is a unit this tool rendered for LABEL (its Description)."""
    return f"\nDescription={label}\n" in "\n" + data.decode("utf-8", "replace")


def _sessionmail_home(env: Mapping[str, str], home: str) -> str | None:
    """The caller's own $SESSIONMAIL_HOME, a leading ~ expanded, absolute, as
    the plist pins it; None when it is unset or empty. Unset, nothing is
    pinned: the wrapper finds the keys under the job's HOME by the same rule
    as `_settings.seat_keys_dir`."""
    value = env.get("SESSIONMAIL_HOME") or ""
    if not value:
        return None
    if value == "~" or value.startswith("~/"):
        value = home + value[1:]
    return os.path.abspath(value)


def _key_root(env: Mapping[str, str], home: str) -> str:
    """The seat-keys folder, `_settings.seat_keys_dir` under HOME: the
    override, else a real old `~/.sessionmail/seat-keys`, else
    `~/.sessionkit/mail/state/seat-keys`."""
    return str(_settings.seat_keys_dir({**env, "HOME": home}))


#: The words of a refusal for want of a service manager (`systemd_here`).
NO_MANAGER = "this needs launchd (macOS) or systemd --user (Linux)"


def systemd_here() -> str:
    """Off macOS: "" when systemd --user is this system's service manager
    (sessionplatform's `current()`), else why not, in one line."""
    try:
        backend = services.current()
    except services.NoManager as exc:
        return str(exc)
    if isinstance(backend, SystemdUser):
        return ""
    return f"{backend.name} is not usable here ({sys.platform})"


def _check_platform() -> str:
    """"launchd" on macOS, "systemd" where systemd --user runs; else Refused."""
    if sys.platform == "darwin":
        return "launchd"
    why = systemd_here()
    if not why:
        return "systemd"
    raise Refused(f"{NO_MANAGER}: {why}; run `{PROG} ADDRESS [SOCKET]` under your own "
                  "service manager")


def _check_address(address: str) -> None:
    if not ADDRESS_RE.match(address):
        raise Refused(f"'{address}' is not a seat address")


def _home(env: Mapping[str, str], manager: str = "launchd") -> str:
    home = env.get("HOME", "")
    if not os.path.isabs(home):
        if manager == "systemd":
            raise Refused("HOME is unset or not absolute: the unit lives under "
                          "$HOME/.config/systemd/user")
        raise Refused("HOME is unset or not absolute: the LaunchAgent lives under "
                      "$HOME/Library/LaunchAgents")
    return home


def plan(address: str, socket: str | None, env: Mapping[str, str]) -> Job:
    """The job for ADDRESS, every install check made; nothing is written."""
    manager = _check_platform()
    _check_address(address)
    if manager == "systemd" and "+" in address:
        raise Refused(f"'{address}' holds a '+', and a systemd unit name cannot: run "
                      f"`{PROG} {address} [SOCKET]` under your own supervisor")
    home = _home(env, manager)
    runs = "systemd" if manager == "systemd" else "launchd"
    sm_home = _sessionmail_home(env, home)
    key_home = os.path.join(_key_root(env, home), address)
    key = os.path.join(key_home, "id_ed25519")
    pub = os.path.join(key_home, "seat.pub")
    if not os.path.isdir(key_home):
        raise Refused(f"no key home {key_home}: mint the seat first "
                      f"(message seat init --registry DIR {address})")
    for path in (key, pub):
        if not os.path.isfile(path):
            raise Refused(f"no {os.path.basename(path)} at {path}: mint the seat first "
                          f"(message seat init --registry DIR {address})")
    if socket is None:
        socket = os.path.join(key_home, "agent.sock")
    elif not os.path.isabs(socket):
        where = "in your home folder" if manager == "systemd" else "in /"
        raise Refused(f"SOCKET {socket!r} is not an absolute path: {runs} starts the "
                      f"job {where}, so name it in full")
    size = len(socket.encode())
    if size > SOCK_MAX:
        raise Refused(f"socket path is {size} bytes; macOS binds {SOCK_MAX} at most "
                      "(104 with its NUL). Name a shorter SOCKET")
    if not os.path.isdir(os.path.dirname(socket)):
        raise Refused(f"no directory {os.path.dirname(socket)} for the socket")
    message = shutil.which("message", path=env["PATH"]) if env.get("PATH") else None
    if message is None:
        raise Refused(f"`message` is not on PATH: {runs} runs `message seat agent`, "
                      "by the path `command -v message` prints")
    label = label_for(address)
    log_dir = str(_settings.log_dir({"HOME": home}))
    log_name = f"seat-agent.{address}.log"
    if manager == "systemd":
        path = str(Systemd(env).job_path(label, Path(home)))
        domain = "systemd --user"
    else:
        path = os.path.join(home, "Library", "LaunchAgents", f"{label}.plist")
        domain = f"gui/{os.getuid()}"
    return Job(address=address, label=label, plist=path,
               socket=socket, pub=pub, key=key,
               log=os.path.join(log_dir, log_name), log_dir=log_dir,
               old_log=str(_settings.old_log_dir({"HOME": home}) / log_name),
               sessionmail_home=sm_home, message=os.path.abspath(message),
               domain=domain, manager=manager)


def render(template: bytes, job: Job) -> bytes:
    """The template with its placeholders filled, each value XML-escaped:
    ADDRESS, MESSAGE, SOCKET, LOG_DIR and SEAT_PUB always, SESSIONMAIL_HOME
    only when the caller set it (else its entry is dropped, PINNED_HOME).
    One pass, so a value is never itself read for a placeholder. The
    template's comment is filled too, unless a value would put '--' in it or
    end it on '-' (legal in a string, never in a comment): then that
    comment is left as written. An unknown placeholder, a render plistlib
    cannot read, or a Label that is not the job's is refused."""
    values = {"ADDRESS": job.address, "MESSAGE": job.message,
              "SOCKET": job.socket, "LOG_DIR": job.log_dir,
              "SEAT_PUB": job.pub}
    text = template.decode("utf-8")
    if job.sessionmail_home is None:
        # Unset by the caller: the job carries no SESSIONMAIL_HOME, so the
        # wrapper resolves the keys under its HOME exactly as `plan` did.
        if text.count(PINNED_HOME) != 1:
            raise Refused("the packaged template does not hold its one SESSIONMAIL_HOME "
                          "entry: a broken install")
        text = text.replace(PINNED_HOME, "")
    else:
        values["SESSIONMAIL_HOME"] = job.sessionmail_home
    unknown = sorted(set(PLACEHOLDER.findall(text)) - set(values))
    if unknown:
        raise Refused("the packaged template holds a placeholder this sessionmail does not "
                      f"fill ({', '.join('@' + u + '@' for u in unknown)}): a broken install")

    def fill(m: re.Match[str]) -> str:
        if m.group("name") is not None:
            return escape(values[m.group("name")])
        body = PLACEHOLDER.sub(lambda p: escape(values[p.group(1)]), m.group("comment"))
        return m.group(0) if "--" in body or body.endswith("-") else f"<!--{body}-->"

    out = FILL.sub(fill, text).encode("utf-8")
    try:
        parsed = plistlib.loads(out)
    except Exception as exc:  # plistlib raises several kinds on a bad document
        raise Refused(f"the rendered LaunchAgent is not a valid plist ({exc})") from exc
    if parsed.get("Label") != job.label:
        raise Refused(f"the rendered Label is {parsed.get('Label')!r}, not {job.label!r}")
    return out


def loaded(job_target: str, env: Mapping[str, str]) -> bool:
    """`launchctl print TARGET`: rc 0 means the job is loaded."""
    return launchctl(env, "print", job_target).returncode == 0


def _read(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _write(path: str, data: bytes) -> None:
    """Write DATA at PATH, 0644, through a temp file and os.replace."""
    os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".seat-agent.", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def answers(job: Job, env: Mapping[str, str]) -> bool:
    """The agent on the socket lists seat.pub's key. A clean env: only this
    socket, never the caller's SSH_AUTH_SOCK."""
    ssh_add = shutil.which("ssh-add", path=env.get("PATH", "")) or "/usr/bin/ssh-add"
    try:
        with open(job.pub, encoding="utf-8") as f:
            blob = f.read().split()[1]
    except (OSError, IndexError):
        return False
    clean = {"PATH": "/usr/bin:/bin", "HOME": env.get("HOME", "/"), "SSH_AUTH_SOCK": job.socket}
    try:
        done = subprocess.run([ssh_add, "-L"], capture_output=True, text=True, env=clean,
                              stdin=subprocess.DEVNULL, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0 and blob in done.stdout


def _wait(predicate, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)


def _log_tail(job: Job) -> str:
    """The log's last lines, naming the file read. The new log first; when
    no file is there, the pre-0.3.2 one, which an agent installed before
    0.3.2 still writes until it is uninstalled and installed again.
    FALLBACK: drop the old-path read in the next release, 0.3.3."""
    for path in (job.log, job.old_log):
        try:
            with open(path, errors="replace", encoding="utf-8") as f:
                lines = f.read().splitlines()[-LOG_TAIL:]
        except FileNotFoundError:
            continue
        except OSError as exc:
            return f"(could not read {path}: {exc.strerror or exc})"
        old = " (the pre-0.3.2 log: no log yet at the new path)" if path == job.old_log else ""
        return f"the last lines of {path}{old}:\n" + "\n".join("  " + line for line in lines)
    return f"(no log at {job.log}, nor at the pre-0.3.2 {job.old_log})"


def report(job: Job) -> str:
    """The stdout contract: KEY=VALUE, shell-quoted, for `eval`."""
    pairs = (("SEAT_LABEL", job.label), ("SEAT_PLIST", job.plist), ("SEAT_SOCKET", job.socket),
             ("SEAT_PUB", job.pub), ("SEAT_LOG", job.log))
    return "".join(f"{k}={shlex.quote(v)}\n" for k, v in pairs)


def install(address: str, socket: str | None = None, *, env: Mapping[str, str] | None = None,
            out: IO[str] | None = None, err: IO[str] | None = None) -> int:
    env = os.environ if env is None else env
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    try:
        return _install(address, socket, env, out, err)
    except Refused as exc:
        err.write(f"{PROG}: REFUSED - {exc}. Nothing was written.\n")
        return EX_REFUSED
    except Failed as exc:
        err.write(f"{PROG}: FAILED - {exc}\n")
        return EX_FAILED


def _install(address: str, socket: str | None, env: Mapping[str, str],
             out: IO[str], err: IO[str]) -> int:
    job = plan(address, socket, env)
    if job.manager == "systemd":
        return _install_systemd(job, env, out, err)
    with open(TEMPLATE, "rb") as f:
        rendered = render(f.read(), job)
    existing = _read(job.plist)
    is_loaded = loaded(job.target, env)
    if is_loaded and existing == rendered:
        if not _wait(lambda: answers(job, env), ANSWER_SECONDS):
            raise Failed(f"{job.label} is loaded but its agent does not answer on {job.socket} "
                         f"with seat.pub's key; the job was left as found (this run did not "
                         f"load it). {_log_tail(job)}")
        err.write(f"{PROG}: {job.label} already installed; the agent answers on {job.socket}\n")
        return _installed(job, env, out, err)
    if is_loaded:
        why = "with a different plist" if existing is not None else f"with no plist at {job.plist}"
        raise Refused(f"a job already holds {job.label} ({why}): run "
                      f"`{PROG} --uninstall {address}` first")
    if existing is not None and existing != rendered:
        raise Refused(f"a different plist is at {job.plist}: run "
                      f"`{PROG} --uninstall {address}` first; a job's plist is never overwritten")

    wrote = existing is None
    # An OSError here is a FAILED line, never a traceback. _write leaves no temp
    # file and no plist behind, and nothing has been loaded yet. A plist that was
    # there before this run is never touched, so the line says it is kept.
    path = job.log_dir
    try:
        _settings.make_log_dir({"HOME": _home(env)})     # 0700 when made: a log names addresses
        path = job.plist
        if wrote:
            _write(job.plist, rendered)
    except OSError as exc:
        kept = ("no plist was left" if wrote
                else f"the plist at {job.plist} was there before this run and is kept")
        raise Failed(f"could not write {path} ({exc.strerror or exc}); nothing was "
                     f"loaded and {kept}") from exc
    done = launchctl(env, "bootstrap", job.domain, job.plist)
    if done.returncode != 0:
        put_back = _remove_ours(job, wrote)
        raise Failed(f"launchctl bootstrap {job.domain} {job.plist} failed ({_words(done)}); "
                     f"{put_back}")
    if not _wait(lambda: answers(job, env), ANSWER_SECONDS):
        off = launchctl(env, "bootout", job.target)
        booted = ("booted it out" if off.returncode == 0
                  else f"its bootout failed too ({_words(off)})")
        put_back = _remove_ours(job, wrote)
        raise Failed(f"loaded {job.label}, but its agent did not answer on {job.socket} with "
                     f"seat.pub's key within {ANSWER_SECONDS:g} s; {booted}; {put_back}. "
                     f"{_log_tail(job)}")
    err.write(f"{PROG}: installed and loaded {job.label}; the agent answers on {job.socket}\n")
    return _installed(job, env, out, err)


def _installed(job: Job, env: Mapping[str, str], out: IO[str], err: IO[str]) -> int:
    """The answer check passed: print the report, then declare the job in its
    service file. The job is installed either way, and the report is the
    same; a failed write is EX_UNDECLARED, never EX_FAILED."""
    out.write(report(job))
    return EX_OK if _declare(job.address, _home(env), enabled=True, err=err) else EX_UNDECLARED


def _install_systemd(job: Job, env: Mapping[str, str], out: IO[str], err: IO[str]) -> int:
    """`_install`'s steps, as systemd --user takes them: the unit written,
    reloaded, `enable --now`; the same answer check, the same roll-back."""
    sd = Systemd(env)
    unit = job.target
    rendered = render_unit_for(job)
    existing = _read(job.plist)
    is_loaded = systemd_loaded(sd, job.label)
    address = job.address
    if is_loaded and existing == rendered:
        if not _wait(lambda: answers(job, env), ANSWER_SECONDS):
            raise Failed(f"{unit} is active but its agent does not answer on {job.socket} "
                         f"with seat.pub's key; the job was left as found (this run did not "
                         f"start it). {_log_tail(job)} (and journalctl --user -u {unit})")
        err.write(f"{PROG}: {unit} already installed; the agent answers on {job.socket}\n")
        return _installed(job, env, out, err)
    if is_loaded:
        why = ("with a different unit file" if existing is not None
               else f"with no unit file at {job.plist}")
        raise Refused(f"a job already holds {unit} ({why}): run "
                      f"`{PROG} --uninstall {address}` first")
    if existing is not None and existing != rendered:
        raise Refused(f"a different unit file is at {job.plist}: run `{PROG} --uninstall "
                      f"{address}` first; a job's unit file is never overwritten")
    wrote = existing is None
    path = job.log_dir
    try:
        _settings.make_log_dir({"HOME": _home(env, "systemd")})   # 0700 when made
        path = job.plist
        if wrote:
            _write(job.plist, rendered)
    except OSError as exc:
        kept = ("no unit file was left" if wrote
                else f"the unit file at {job.plist} was there before this run and is kept")
        raise Failed(f"could not write {path} ({exc.strerror or exc}); nothing was "
                     f"started and {kept}") from exc
    _systemctl(sd, "daemon-reload")
    done = _systemctl(sd, "enable", "--now", unit)
    if done.rc != 0:
        put_back = _remove_ours_unit(sd, job, wrote)
        raise Failed(f"systemctl --user enable --now {unit} failed ({_ran_words(done)}); "
                     f"{put_back}")
    if not _wait(lambda: answers(job, env), ANSWER_SECONDS):
        off = _systemctl(sd, "disable", "--now", unit)
        stopped = ("stopped and disabled it" if off.rc == 0
                   else f"its disable --now failed too ({_ran_words(off)})")
        put_back = _remove_ours_unit(sd, job, wrote)
        raise Failed(f"started {unit}, but its agent did not answer on {job.socket} with "
                     f"seat.pub's key within {ANSWER_SECONDS:g} s; {stopped}; {put_back}. "
                     f"{_log_tail(job)} (and journalctl --user -u {unit})")
    err.write(f"{PROG}: installed and started {unit}; the agent answers on {job.socket}\n")
    return _installed(job, env, out, err)


def _remove_ours_unit(sd: SystemdUser, job: Job, wrote: bool) -> str:
    """`_remove_ours` for a unit file, then a reload so systemd forgets it."""
    if not wrote:
        return f"the unit file at {job.plist} was there before this run and is kept"
    try:
        os.unlink(job.plist)
    except FileNotFoundError:
        pass
    except OSError as exc:
        return f"the unit file this run wrote could NOT be removed ({job.plist}: {exc.strerror})"
    _systemctl(sd, "daemon-reload")
    return f"the unit file this run wrote is removed ({job.plist})"


def _remove_ours(job: Job, wrote: bool) -> str:
    if not wrote:
        return f"the plist at {job.plist} was there before this run and is kept"
    try:
        os.unlink(job.plist)
    except FileNotFoundError:
        pass
    except OSError as exc:
        return f"the plist this run wrote could NOT be removed ({job.plist}: {exc.strerror})"
    return f"the plist this run wrote is removed ({job.plist})"


def uninstall(address: str, *, env: Mapping[str, str] | None = None,
              err: IO[str] | None = None) -> int:
    env = os.environ if env is None else env
    err = sys.stderr if err is None else err
    try:
        return _uninstall(address, env, err)
    except Refused as exc:
        err.write(f"{PROG}: REFUSED - {exc}. Nothing was changed.\n")
        return EX_REFUSED
    except Failed as exc:
        err.write(f"{PROG}: FAILED - {exc}\n")
        return EX_FAILED


def _uninstall(address: str, env: Mapping[str, str], err: IO[str]) -> int:
    if _check_platform() == "systemd":
        return _uninstall_systemd(address, env, err)
    _check_address(address)
    home = _home(env)
    label = label_for(address)
    plist = os.path.join(home, "Library", "LaunchAgents", f"{label}.plist")
    target = f"gui/{os.getuid()}/{label}"
    existing = _read(plist)
    if existing is not None:
        try:
            theirs = plistlib.loads(existing).get("Label")
        except Exception:
            theirs = None
        if theirs != label:
            raise Refused(f"the plist at {plist} has Label {theirs!r}, not {label!r}: "
                          "not this tool's to remove")
    said = []
    if loaded(target, env):
        off = launchctl(env, "bootout", target)
        if off.returncode != 0:
            raise Failed(f"launchctl bootout {target} failed ({_words(off)}); "
                         f"the plist is kept" + (f" at {plist}" if existing is not None else ""))
        if not _wait(lambda: not loaded(target, env), GONE_SECONDS):
            raise Failed(f"{label} is still loaded {GONE_SECONDS:g} s after its bootout; "
                         "the plist is kept" + (f" at {plist}" if existing is not None else ""))
        said.append(f"booted out {label}")
    if existing is not None:
        try:
            os.unlink(plist)
        except FileNotFoundError:
            pass
        except OSError as exc:
            done = f"{'; '.join(said)}; but " if said else ""
            raise Failed(f"{done}could not remove {plist} ({exc.strerror or exc}); "
                         "the plist is kept") from exc
        said.append(f"removed {plist}")
    if not said:
        err.write(f"{PROG}: nothing installed for {address}\n")
    else:
        err.write(f"{PROG}: {'; '.join(said)}\n")
    # The service file is kept, switched off. One is written for a job this
    # run took away, and rewritten where one is already there; an address
    # with neither gets none, so a typo leaves nothing behind.
    target = _service_file.path(address, group=SERVICE_GROUP, env={"HOME": home})
    if not said and not os.path.lexists(target):
        return EX_OK
    return EX_OK if _declare(address, home, enabled=False, err=err) else EX_UNDECLARED


def _uninstall_systemd(address: str, env: Mapping[str, str], err: IO[str]) -> int:
    """`_uninstall`, as systemd --user takes it: `disable --now`, the unit
    file removed, a reload. The service file as on macOS."""
    _check_address(address)
    home = _home(env, "systemd")
    label = label_for(address)
    sd = Systemd(env)
    unit = unit_name(label)
    path = str(sd.job_path(label, Path(home)))
    existing = _read(path)
    if existing is not None and not _ours_unit(existing, label):
        raise Refused(f"the unit file at {path} is not described as {label!r}: "
                      "not this tool's to remove")
    said = []
    kept = "the unit file is kept" + (f" at {path}" if existing is not None else "")
    if "+" not in address and systemd_loaded(sd, label):
        off = _systemctl(sd, "disable", "--now", unit)
        if off.rc != 0:
            raise Failed(f"systemctl --user disable --now {unit} failed ({_ran_words(off)}); "
                         f"{kept}")
        if not _wait(lambda: not systemd_loaded(sd, label), GONE_SECONDS):
            raise Failed(f"{unit} is still active {GONE_SECONDS:g} s after disable --now; {kept}")
        said.append(f"stopped and disabled {unit}")
    if existing is not None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            done = f"{'; '.join(said)}; but " if said else ""
            raise Failed(f"{done}could not remove {path} ({exc.strerror or exc}); "
                         "the unit file is kept") from exc
        _systemctl(sd, "daemon-reload")
        said.append(f"removed {path}")
    if not said:
        err.write(f"{PROG}: nothing installed for {address}\n")
    else:
        err.write(f"{PROG}: {'; '.join(said)}\n")
    target = _service_file.path(address, group=SERVICE_GROUP, env={"HOME": home})
    if not said and not os.path.lexists(target):
        return EX_OK
    return EX_OK if _declare(address, home, enabled=False, err=err) else EX_UNDECLARED

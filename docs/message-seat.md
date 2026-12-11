# A seat with no Claude session: `message seat`

A bot or a desk adapter that sends as its own seat (`bot.alice`) needs a
signing key and an ssh-agent to hold it. Two verbs of `message` set that up.
The `seat` noun is **hidden**: it is not on `message --help` and is not an
MCP tool (one mints an identity and the other replaces its own process),
so this page and `message seat --help` are where you find it.

```sh
message seat init --registry DIR ADDRESS
message seat agent ADDRESS
message seat agent --install ADDRESS
message seat agent --uninstall ADDRESS
message seat agent --template
```

- `init` mints the seat's key and birth certificate into `DIR`.
- `agent` is the seat's ssh-agent, for launchd. `--install` loads it as a
  LaunchAgent (macOS), and `--uninstall` unloads it and removes its plist.
  On Linux they install and remove a systemd user unit instead (see "On
  Linux", below).
  `agent` and `agent --install` each take an optional socket path after
  `ADDRESS`; without one, the socket is `agent.sock` beside the key.
  `--uninstall` takes `ADDRESS` alone.
- `--template` prints the LaunchAgent template.

In more detail:

- `init` has no default `--registry`, so it never touches a live registry
  by accident, and it never blesses the seat: it prints the bless command.
- `agent` becomes the packaged `seat-agent` script (an exec), so launchd's
  TERM and KeepAlive act on it directly. Run this way, it never runs
  `launchctl`.
- `agent --install` renders the template, loads it with `launchctl
  bootstrap`, and waits until the agent answers. The seat's signer then
  comes back after a reboot. `--uninstall` takes it away. The contract is
  below.
- `--template` prints the plist byte for byte, for a render by hand.
  Its ProgramArguments are `@MESSAGE@ seat agent @ADDRESS@ @SOCKET@`.

Details, refusals and the adapter's environment:
[`scripts/seat-agent/README.md`][seat-agent].

## The trust registry

`message verify --trust` and `memory run` read a trust ledger: the
directory `SESSION_REGISTRY` names, or the `"registry"` key in
`~/.sessionkit/mail/settings/mail.json` (the variable wins). A ledger is a git work
tree holding a committed `allowed_signers` file and a `certs/` directory,
with one `certs/<sid>.cert` (and its `.cert.sig`) per signer. sessionmail
does not create a ledger, and `memory run` reads only `SESSION_REGISTRY`
or the `"registry"` key, by design: with neither set there is no default
ledger to fall back to, and every mail item is refused. `init` refuses a
ledger that is not seeded: `allowed_signers` must already hold at least one
`<sid>@session namespaces="..." <public key>` line, whose `namespaces=`
`init` copies onto each seat it adds. To build one by hand, `git init` a
directory, write the seed line into `allowed_signers`, commit it, and point
`SESSION_REGISTRY` at the directory; then `init --registry DIR` can add
seats to it. A seed line looks like this (every value here is made up):

```text
00000000-0000-0000-0000-000000000001@session namespaces="session-mail@example.com" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEEXAMPLEEXAMPLEEXAMPLEEXAMPLEEXAMPLE
```

The ledger also holds the keys that bless. `--trust` checks a signer's
blessing against the blessing key in the ledger's own `allowed_signers`,
so whoever can write to the ledger, or push to the repository it is a
clone of, can add a blessing key of their own: a new root of trust. They
need not go that far for `memory run`, which by policy runs an UNBLESSED
item (its signature and its cert verify, with no blessing) as well as a
FULL one, and names it in the header. So a cert written into `certs/`, for
a key of the writer's choosing, is enough to make mail signed by that key
run. Write access to the ledger decides whose mail runs: keep it as tight
as the keys themselves.

## Where the keys are

A seat's key folder is `KEYS/ADDRESS/` (`id_ed25519`, `seat.pub`, the birth
cert, and by default the agent's socket). `message seat init` mints there,
and the agent and `--install` read there. KEYS is:

1. `$SESSIONMAIL_HOME/seat-keys` when `SESSIONMAIL_HOME` is set;
2. else `~/.sessionmail/seat-keys` while that is a real folder: an existing
   host's keys never move;
3. else `~/.sessionkit/mail/state/seat-keys`, where a fresh host mints.

## Installing the agent: `--install` and `--uninstall`

macOS only: on any other system both refuse (exit 2). The seat must be
minted first (`message seat init`). Neither ever touches the key, the
registry or the cert.

### `message seat agent --install ADDRESS [SOCKET]`

1. **Checks, with nothing written.** It is macOS. ADDRESS is a seat name or a plus address (`heard+airpods`).
   `KEYS/ADDRESS/` holds `id_ed25519` and `seat.pub`.
   SOCKET is absolute, 103 bytes at most, and its directory exists; it
   defaults to `agent.sock` beside the key. `message` is on PATH.
2. **Render.** The packaged template, with each placeholder filled and
   XML-escaped: `@MESSAGE@` is what `command -v message` prints,
   `@SEAT_PUB@` is `KEYS/ADDRESS/seat.pub`, `@LOG_DIR@` is
   `$HOME/.sessionkit/mail/log` (see "The log", below). The job's
   environment carries `SESSIONMAIL_HOME` only when yours sets it; unset,
   the agent finds KEYS under the job's `HOME` by the same rule.
   The render must parse as a plist, and its `Label` must be
   `dev.sessionkit.mail.seat-agent.ADDRESS`.
3. **Compare.** `launchctl print gui/<uid>/<label>` says whether the job is
   loaded. Loaded with the same plist: a re-run, so it goes on to step 5.
   Loaded with any other plist, or a different plist at the path: refused.
   A job's plist is never overwritten; `--uninstall` it first.
4. **Load.** It makes the log folder if it is missing (mode 0700), writes the plist to `$HOME/Library/LaunchAgents/<label>.plist`
   (mode 0644, through a temp file), then runs `launchctl bootstrap gui/<uid>
   <plist>`.
5. **Verify the effect.** For up to 10 s it polls `ssh-add -L` on SOCKET, in a
   clean env, until the agent lists `seat.pub`'s key.
6. **Declare it.** Only once the agent answers, a re-run's included, it
   writes the job's service file (see "The service file", below) with
   `"enabled": true`.

**stdout**, on success only: exactly these five lines, values shell-quoted,
so `eval "$(message seat agent --install bot.alice)"` sets them:

```text
SEAT_LABEL=dev.sessionkit.mail.seat-agent.<ADDRESS>
SEAT_PLIST=<abs $HOME>/Library/LaunchAgents/dev.sessionkit.mail.seat-agent.<ADDRESS>.plist
SEAT_SOCKET=<abs socket>
SEAT_PUB=<abs KEYS>/<ADDRESS>/seat.pub
SEAT_LOG=<abs $HOME>/.sessionkit/mail/log/seat-agent.<ADDRESS>.log
```

The sender's seam is `CLAUDE_SESSION_AGENT_SOCK=$SEAT_SOCKET` and
`CLAUDE_SESSION_PUB=$SEAT_PUB`.

**stderr**: one narration line,
`message seat agent: installed and loaded <label>; the agent answers on <socket>`
or `message seat agent: <label> already installed; the agent answers on <socket>`,
then `message seat agent: service <file> (enabled: true)`.
A refusal is `message seat agent: REFUSED - <why>. Nothing was written.`, and a
failure is `message seat agent: FAILED - <why>; <what was put back>`.

**Exit**:

| code | meaning |
| --- | --- |
| 0 | loaded, and the agent answers on SEAT_SOCKET holding seat.pub's key. A re-run that finds it so is 0 too, and loads nothing. |
| 1 | `launchctl` failed, the plist could not be written, or the agent never answered. A job this run loaded is booted out, and a plist this run wrote is removed. A job that was already loaded and does not answer is reported and left as found. The job's last log lines are quoted. No service file is written. |
| 2 | usage or refused, nothing written: neither macOS nor Linux with systemd; the seat is not minted; the socket is relative, over 103 bytes or has no directory; `message` is not on PATH; another plist or job holds the label; or `--install`, `--uninstall` and `--template` combined. |
| 3 | the job is installed and its agent answers, but its service file could not be written. stdout carries the five lines, whole, exactly as on 0, and stderr says FAILED for the file. The job is up: use it, and run the same `--install` again to write the file. |

### `message seat agent --uninstall ADDRESS`

If the job is loaded, it runs `launchctl bootout gui/<uid>/<label>` and waits
up to 5 s for the job to go. Then it removes the plist, but only one whose
`Label` is ours. The agent removes its own socket as it stops. It never
deletes or moves a log, in `~/.sessionkit/mail/log/` or in `~/Library/Logs`.

Then it keeps the job's service file and writes it with `"enabled": false`:
for a job it took away, and for a file that is already there. An address
with neither gets no file.

**stdout**: nothing. **stderr**: `message seat agent: booted out <label>; removed <plist>`
(either part alone when only that was there), or
`message seat agent: nothing installed for <ADDRESS>`, then
`message seat agent: service <file> (enabled: false)` when it wrote one.

**Exit**: 0 gone, or nothing was there (so a second run is 0) · 1 the
bootout failed, the job did not go, or the plist could not be removed; the
plist is kept, and so is the service file, unchanged · 2 usage or
refused: a plist at our path whose `Label` is not ours, or not macOS. Nothing
is changed · 3 the job is gone, but its service file could not be written
with `"enabled": false`; run the same `--uninstall` again to write it.

### The service file

`sessionkit service` finds the kit's jobs by reading one JSON file per
service, in the kit's own schema. For the seat agent it is
`~/.sessionkit/mail/services/seat-agents/<ADDRESS>.json`, one per seat. The
`services/` folder sits beside `settings/`, never inside it, so no settings
reader sees it. For `bot.alice`:

```json
{
  "service": 1,
  "name": "seat-agent.bot.alice",
  "label": "dev.sessionkit.mail.seat-agent.bot.alice",
  "enabled": true,
  "install": "message seat agent --install bot.alice",
  "uninstall": "message seat agent --uninstall bot.alice",
  "hazard": [
    "call"
  ],
  "agent": "bot.alice"
}
```

- `hazard: ["call"]`: a phone seat signs through this agent, so the kit
  refuses to restart it during a live call unless forced.
- There is no `port`: the agent listens on a socket.
- `install` names no SOCKET. A seat installed with its own SOCKET is
  re-installed by hand, with that SOCKET.

The file is written whole, every time: a temp file in the same folder, then
one rename, so a reader sees the old file or the new one. Nothing is merged
from the old file; a hand edit is replaced. A symlink at the path is
replaced, not followed. The file is mode 0644 and holds no secret.

A write that fails never undoes the launchd act it goes with. stderr says
`message seat agent: FAILED - service could not write <file>: <reason>; the
previous file is unchanged.`, then whether the job is installed or
uninstalled, and the exit is 3: its own code, so a caller never reads it as
a failed install or uninstall. Run the same verb again to write the file.

### The log

The agent's stdout and stderr go to one file,
`~/.sessionkit/mail/log/seat-agent.<ADDRESS>.log`: the kit keeps its own logs,
beside its settings in `~/.sessionkit/mail/settings/`, and writes nothing to
`~/Library/Logs`. `--install` makes the folder mode 0700 when it is missing,
because a seat log can name addresses and mail subjects. A folder that is
already there keeps its mode.

Before 0.3.2 the agent logged to `~/Library/Logs/seat-agent.<ADDRESS>.log`.
**An agent installed before 0.3.2 keeps writing that old path until it is
uninstalled and installed again** (`--uninstall ADDRESS`, then `--install
ADDRESS`): `--install` never overwrites a job's plist, so an upgrade alone
does not move it. Until then, when `--install` quotes the job's last log
lines and finds no file at the new path, it reads the old one and says so.
That fallback is dropped in the next release, 0.3.3.

Nothing here deletes or moves a log. The old file stays in `~/Library/Logs`
after the move; removing it is the operator's choice.

### Detecting the capability

`message seat agent --help` exits 0 and prints a line that is exactly
`Capability: install`. An installer checks it this way:

```sh
message seat agent --help 2>/dev/null | grep -qx 'Capability: install'
```

An older sessionmail fails the check: its page has no such line, and one with
no `seat` noun exits 2.

### `launchctl`

It runs `$SESSIONMAIL_LAUNCHCTL` when that is set and not empty, else
`/bin/launchctl`. The test suite points the variable at a fake that simulates
launchd, so no test loads a job on the real launchd.

### On Linux: `systemd --user`

On Linux, where systemd runs, `--install` and `--uninstall` keep the same
contract with a systemd user unit in place of the LaunchAgent. The template
is rendered and checked exactly as above, then read into a unit:
`ExecStart=<message> seat agent ADDRESS SOCKET` (the same wrapper, which
keeps `ssh-agent -D -a SOCKET` in the foreground), `Restart=always`,
`RestartSec=10`, the same environment and the same log, and
`WantedBy=default.target`.

- `--install` writes `$HOME/.config/systemd/user/<label>.service` (0644),
  runs `systemctl --user daemon-reload` and `systemctl --user enable --now
  <label>.service`, and waits for the agent to answer, as on macOS.
  "Loaded" means the unit runs, has failed, or is enabled. stdout carries
  the same five lines; `SEAT_PLIST` names the unit file. stderr says
  `installed and started <label>.service`. A failure names the systemctl
  call and `journalctl --user -u <label>.service`.
- `--uninstall` runs `systemctl --user disable --now <label>.service`,
  removes the unit file (only one whose `Description=` is the label), and
  reloads. stderr says `stopped and disabled <label>.service; removed <unit>`.
- A plus address (`heard+airpods`) is refused: a unit name cannot hold a
  `+`. Run `message seat agent ADDRESS` under your own supervisor instead.
- Linux with no systemd running, and any other system, is refused with exit 2.

It runs `$SESSIONMAIL_SYSTEMCTL` when that is set and not empty, else
`systemctl` (sessionplatform's `SESSIONPLATFORM_SYSTEMCTL` is read too). The
test suite points the variable at a fake, so no test starts a real unit.

[seat-agent]: ../scripts/seat-agent/README.md

"""vmailbox-gen reads a Linux sidecar's procStart.

On Linux Claude Code writes `procStart` as clock ticks since boot (field 22
of /proc/<pid>/stat); on macOS as a UTC ctime. The generator only parsed the
ctime, so on Linux it found no live session, wrote an EMPTY alias map, and
mail to a seat's name never reached the running session (measured
2026-12-07). sessiontools.procs.parse_start already handles both shapes;
this pins the generator to the same rule."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

GEN = Path(__file__).resolve().parents[1] / "src" / "sessionmail" / "postfix" / "vmailbox-gen"

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"),
                                reason="clock-tick procStart exists on Linux only")


def _functions() -> str:
    """The generator's live-session reader, lifted out so it runs alone."""
    text = GEN.read_text(encoding="utf-8")
    start = text.index("SIDECAR_REREAD_PAUSE=")
    end = text.index("generate_valias() {")
    return text[start:end]


def _ticks(pid: int) -> str:
    stat = Path(f"/proc/{pid}/stat").read_text()
    return stat.rsplit(") ", 1)[1].split()[19]          # field 22


def _live(tmp_path: Path, sidecar: dict) -> list:
    side = tmp_path / "sessions"
    side.mkdir()
    (side / f"{sidecar['pid']}.json").write_text(json.dumps(sidecar))
    script = _functions() + '\nlive_sessions_json\n'
    out = subprocess.run(["bash", "-c", script], env={**os.environ, "SIDECAR_DIR": str(side)},
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_a_clock_tick_procstart_is_live(tmp_path):
    pid = os.getpid()
    car = {"pid": pid, "sessionId": "s-1", "agent": "helper", "procStart": _ticks(pid)}
    assert _live(tmp_path, car) == [{"session_id": "s-1", "agent": "helper"}]


def test_a_wrong_tick_count_is_not_live(tmp_path):
    pid = os.getpid()
    wrong = str(int(_ticks(pid)) + 100 * 3600)       # an hour off at HZ=100
    car = {"pid": pid, "sessionId": "s-1", "agent": "helper", "procStart": wrong}
    assert _live(tmp_path, car) == []


def test_an_overlong_digit_run_is_not_live(tmp_path):
    car = {"pid": os.getpid(), "sessionId": "s-1", "agent": "helper", "procStart": "9" * 21}
    assert _live(tmp_path, car) == []


def test_a_windows_filetime_procstart_is_epoch_seconds_without_proc_stat():
    # Claude Code for Windows writes procStart as a FILETIME (here 2030-06-09 17:00:00 UTC);
    # Windows has no /proc/stat, so btime and hz are empty, as on a real Windows host.
    from sessionmail import _vmailbox_gen as g
    assert g._claimed("135517284000000000", "", "") == 1907254800.0


def test_linux_clock_ticks_still_need_btime_and_hz():
    from sessionmail import _vmailbox_gen as g
    assert g._claimed("88300", "1900000000", "100") == 1900000883.0
    assert g._claimed("88300", "", "") is None

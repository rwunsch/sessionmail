"""The mail side finds live sessions where a separate Claude profile keeps
them: `$CLAUDE_CONFIG_DIR/sessions`. Before, the seat->session alias map read
`~/.claude/sessions` only, so mail to a seat's NAME never reached a session
run under `CLAUDE_CONFIG_DIR` (measured on Linux, 2026-12-07)."""
from __future__ import annotations

from pathlib import Path

from sessionmail import _archive

GEN = Path(_archive.__file__).parent / "postfix" / "vmailbox-gen"


def test_archive_sidecars_follow_the_profile(tmp_path):
    env = {"HOME": str(tmp_path), "CLAUDE_CONFIG_DIR": str(tmp_path / "prof")}
    assert _archive.sidecar_dir(env) == tmp_path / "prof" / "sessions"


def test_archive_sidecar_override_still_wins(tmp_path):
    env = {"HOME": str(tmp_path), "CLAUDE_CONFIG_DIR": str(tmp_path / "prof"),
           "SESSION_SIDECAR_DIR": str(tmp_path / "side")}
    assert _archive.sidecar_dir(env) == tmp_path / "side"


def test_archive_default_is_home_dot_claude(tmp_path):
    assert _archive.sidecar_dir({"HOME": str(tmp_path)}) == tmp_path / ".claude" / "sessions"


def test_generator_reads_the_profiles_sidecars():
    text = GEN.read_text(encoding="utf-8")
    assert 'SIDECAR_DIR="${SESSION_SIDECAR_DIR:-${CLAUDE_CONFIG_DIR:-$HOME/.claude}/sessions}"' in text

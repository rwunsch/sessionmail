"""`platform_support`: which subprocess calls Windows cannot start, said on POSIX.

The Windows answers are SIMULATED (`windows=True`); this host has the programs,
so the checks name paths that do not exist here.
"""

from __future__ import annotations

import sys

import platform_support as ps
from platform_support import executable_script_reason, mkdirs, posix_only_reason, write_text


def test_a_posix_host_is_never_told_to_skip():
    assert posix_only_reason((["/bin/sh", "x"],), {}, windows=False) is None
    assert posix_only_reason((["true"],), {"env": {"PATH": ""}}, windows=False) is None


def test_an_absolute_posix_path_that_is_absent_is_a_windows_only_skip():
    why = posix_only_reason((["/no/such/bin/sh", "x"],), {}, windows=True)
    assert why == "runs /no/such/bin/sh, which Windows has not"


def test_a_bare_posix_tool_with_no_such_program_on_path_is_a_skip(tmp_path):
    why = posix_only_reason((["sleep", "30"],), {"env": {"PATH": str(tmp_path)}}, windows=True)
    assert why == "runs sleep, a POSIX program that Windows has not"
    assert posix_only_reason((["git", "init"],), {"env": {"PATH": str(tmp_path)}}, windows=True) is None


def test_a_hash_bang_stub_on_path_is_a_skip_but_a_plain_file_is_not(tmp_path):
    (tmp_path / "passage").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tmp_path / "plain").write_text("MZ not a script", encoding="utf-8")
    env = {"env": {"PATH": str(tmp_path)}}
    assert "#! script (passage)" in posix_only_reason((["passage", "ls"],), env, windows=True)
    assert posix_only_reason((["plain"],), env, windows=True) is None
    assert "#! script" in posix_only_reason(([str(tmp_path / "passage")],), {}, windows=True)


def test_a_shell_string_is_left_alone(tmp_path):
    assert posix_only_reason(("sleep 1",), {"shell": True}, windows=True) is None


def test_mkdirs_and_write_text_make_the_tree_and_keep_newlines(tmp_path):
    target = tmp_path / "a" / "b" / "f.txt"
    assert write_text(target, "x\ny\n") == target
    assert target.read_bytes() == b"x\ny\n"
    assert mkdirs(tmp_path / "c" / "d") == tmp_path / "c" / "d" and (tmp_path / "c" / "d").is_dir()


def test_making_a_hash_bang_stub_executable_is_a_windows_skip(tmp_path):
    stub, plain = tmp_path / "stub", tmp_path / "plain"
    stub.write_text("#!/bin/sh\n")
    plain.write_text("data")
    assert "makes a #! script executable" in executable_script_reason(stub, 0o755, windows=True)
    assert executable_script_reason(stub, 0o600, windows=True) is None      # no exec bit asked
    assert executable_script_reason(plain, 0o755, windows=True) is None     # not a script
    assert executable_script_reason(stub, 0o755, windows=False) is None     # a POSIX host


def test_a_python_vmailbox_gen_stub_and_the_path_only_stubs_are_no_skip(tmp_path):
    """The product runs a Python generator by its interpreter on Windows; postconf,
    postmap and scutil are found by name on PATH, which finds no extensionless file."""
    gen, other = tmp_path / "vmailbox-gen", tmp_path / "sendmail"
    gen.write_text(f"#!{sys.executable}\n", encoding="utf-8")
    other.write_text(f"#!{sys.executable}\n", encoding="utf-8")
    assert executable_script_reason(gen, 0o755, windows=True) is None
    assert "makes a #! script executable" in executable_script_reason(other, 0o755, windows=True)
    for name in ("postconf", "postmap", "scutil"):
        stub = tmp_path / name
        stub.write_text("#!/bin/sh\n", encoding="utf-8")
        assert executable_script_reason(stub, 0o755, windows=True) is None
    bash_gen = tmp_path / "bash" / "vmailbox-gen"
    bash_gen.parent.mkdir()
    bash_gen.write_text("#!/bin/bash\n", encoding="utf-8")
    assert executable_script_reason(bash_gen, 0o755, windows=True) is not None


def test_a_stub_the_fixtures_wrote_is_no_skip(tmp_path):
    stub = tmp_path / "empty-notmuch"
    stub.write_text("#!/bin/sh\n", encoding="utf-8")
    assert posix_only_reason(([str(stub)],), {}, windows=True) is not None
    ps.FIXTURE_STUBS.add(str(stub))
    try:
        assert posix_only_reason(([str(stub)],), {}, windows=True) is None
    finally:
        ps.FIXTURE_STUBS.discard(str(stub))


def test_the_mode_and_account_helpers_answer_for_this_host():
    assert ps.MODES_NOT_ENFORCED == (ps.IS_ROOT or not hasattr(__import__("os"), "getuid"))
    assert ps.home_of_user().is_absolute() and ps.user_name()


def test_the_maildir_info_separator_is_this_hosts():
    assert ps.SEP == (":" if __import__("os").name != "nt" else "!")

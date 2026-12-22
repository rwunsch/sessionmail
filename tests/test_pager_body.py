"""`pager listen --body`: each message's text under its listing line."""
from click.testing import CliRunner

from sessionmail import pager

MAIL = (b"From: bot@host\r\nTo: mage-win@host\r\nSubject: Robert: hello\r\n"
        b"Message-ID: <a@host>\r\n\r\n(on the call) Can you hear me?\r\nSecond line.\r\n")


def test_body_lines_are_the_plain_text_indented(tmp_path):
    f = tmp_path / "m"
    f.write_bytes(MAIL)
    assert pager._body_lines(f) == ["  | (on the call) Can you hear me?", "  | Second line."]


def test_a_long_body_is_capped_and_says_how_to_read_the_rest(tmp_path, monkeypatch):
    monkeypatch.setattr(pager, "BODY_MAX", 10)
    f = tmp_path / "m"
    f.write_bytes(MAIL)
    lines = pager._body_lines(f)
    assert lines[0].startswith("  | (on the ca") and "more characters: message read" in lines[-1]


def test_an_unreadable_file_never_raises(tmp_path):
    assert pager._body_lines(tmp_path / "missing") == ["  | (body unreadable: FileNotFoundError)"]


def test_listen_offers_body():
    out = CliRunner().invoke(pager.cli, ["listen", "--help"]).output
    assert "--body" in out

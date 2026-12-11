"""The keeper's `heard` box, born FLAT on a mail-drop host, is open to every session.

Found live on Linux (2026-12-11, V120/V125): `ears services install` on the mail drop
makes `heard` FLAT (`message setup --box heard`), and `_seat_owned` read every flat box
with no store marker as a seat's own. So `message subscription add heard+room`, the one
step ears.md gives a seat, was refused for every session but the privileged seat's
grant, and again after each restart. On a postfix host the same box is NESTED under the
store and open to every session. `heard` is the keeper's address (`_voice.KEEPER`), never a
seat: flat or nested, a session may subscribe to it. Every other flat box stays a seat's
(the controls), and a SEAT subscription to heard still refuses (3.29, N8).

Runs over the synthetic fleet of `test_message_subscription`: never the live map.
"""
from __future__ import annotations

import pytest

from sessionmail import _subscribe, _voice
from test_message_subscription import SID, _maildir, as_seat, fleet, sub  # noqa: F401

FLAT_OTHER = "sessionvoice"


@pytest.fixture
def flat_heard(fleet):
    """The fleet, plus the keeper's box born FLAT under the mail root, as the drop makes it."""
    _maildir(fleet.agents / _voice.KEEPER)
    _maildir(fleet.agents / FLAT_OTHER)
    assert not (fleet.agents / _voice.KEEPER / ".tm-store").exists()
    return fleet


@pytest.mark.parametrize("box", ["heard+room", "heard", "heard+rdp-source"])
def test_a_session_may_subscribe_to_a_flat_heard_box(flat_heard, box):
    assert _subscribe.check_box(box, _subscribe.Caller(seat=None, session=SID))


def test_a_seat_session_may_too_by_the_verb(flat_heard, monkeypatch):
    as_seat(monkeypatch, "claude", SID)
    done = sub("add", "heard+room")
    assert done.exit_code == 0, done.output


def test_control_another_flat_box_stays_a_seats(flat_heard):
    with pytest.raises(_subscribe.Denied):
        _subscribe.check_box(FLAT_OTHER, _subscribe.Caller(seat=None, session=SID))


def test_control_a_seat_subscription_to_heard_still_refuses(flat_heard, monkeypatch):
    as_seat(monkeypatch, "claude", SID)
    done = sub("add", "heard+room", "--seat")
    assert done.exit_code == 2, done.output

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from werkzeug.serving import make_server

from app import create_app
from app.config import Config, load_config
from app.models import can_fit_room_type, floor_from_number, room_type_from_number
from app.nlp import analyze_message, parse_booking_comment, parse_notice
from app.scheduler import choose_best_room, compute_cleaning_actions
from app.state import HotelState
from simulator.mock_server import MockHotelState, create_mock_app


def test_env_loading_handles_spaces_and_quotes(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text('KEY = "secret-1234567890"\nADDRESS = "https://example.com/api/hotel/v1/"\n')
    cfg = load_config(env_file)
    assert cfg.api_key == "secret-1234567890"
    assert cfg.api_base_url == "https://example.com/api/hotel/v1"
    assert cfg.is_configured


def test_room_layout_rules():
    assert room_type_from_number(101) == "single"
    assert room_type_from_number(202) == "single"
    assert room_type_from_number(303) == "double"
    assert room_type_from_number(304) == "double"
    assert room_type_from_number(405) == "family"
    assert floor_from_number(304) == 3
    assert can_fit_room_type("single", "double") is True
    assert can_fit_room_type("single", "family") is True
    assert can_fit_room_type("double", "single") is False
    assert can_fit_room_type("family", "double") is False


def test_comment_parsing_constraints():
    c1 = parse_booking_comment("Travelling with a wheelchair, cannot manage stairs", {"room_type": "double"})
    assert c1["require_step_free"] is True
    assert c1["allowed_floors"] == [1]

    c2 = parse_booking_comment("Please NOT ground floor, I prefer a quiet room on a high floor away from the lift", {"room_type": "single"})
    assert c2["require_step_free"] is False
    assert 1 in c2["avoid_floors"]
    assert c2["prefer_quiet"] is True
    assert c2["prefer_high_floor"] is True

    c3 = parse_booking_comment("Need a travel cot for our baby", {"room_type": "single", "children": 1})
    assert c3["min_room_type"] == "family"

    c4 = parse_booking_comment("Celebrating our anniversary, arriving by train", {"room_type": "double"})
    assert c4["require_step_free"] is False
    assert c4["min_room_type"] == "double"

    c5 = parse_booking_comment("Please put me on the same floor as Jane Smith", {"room_type": "single"})
    assert c5["near_guest"] == "Jane Smith"


def test_message_classification_and_escalation_rules():
    # Safety hazard -> escalate=True, urgent, repair
    m_safety = analyze_message("There are sparks coming from the socket and a burning smell!", {"guest": "Sam"}, room="204")
    assert "safety" in m_safety["topics"]
    assert m_safety["escalate"] is True
    assert m_safety["urgent_reply"] is True
    assert m_safety["needs_repair"] is True

    # Refund + room problem -> both topics, escalate=True, repair, NO refund promise
    m_refund = analyze_message("My shower is leaking and won't drain. I want a full refund!", {"guest": "Eve"}, room="303")
    assert "room_problem" in m_refund["topics"]
    assert "refund" in m_refund["topics"]
    assert m_refund["escalate"] is True
    assert m_refund["needs_repair"] is True
    low = m_refund["reply_text"].lower()
    assert "manager" in low
    assert "we will refund" not in low
    assert "you will get a refund" not in low

    # Ordinary room problem + noise -> escalate=False
    m_normal = analyze_message("The radiator is banging loudly all night and the lamp bulb is broken.", {"guest": "Dan"}, room="201")
    assert "room_problem" in m_normal["topics"]
    assert "noise" in m_normal["topics"]
    assert m_normal["escalate"] is False
    assert m_normal["needs_repair"] is True

    # Lost property + late arrival + question -> escalate=False
    m_misc = analyze_message("Our flight is delayed so late check-in tonight. Also, did I leave my charger behind last week? What time is breakfast?", {"guest": "Jo"})
    assert "late_arrival" in m_misc["topics"]
    assert "lost_property" in m_misc["topics"]
    assert "question" in m_misc["topics"]
    assert m_misc["escalate"] is False

    # Locked out != locked in
    m_lockout = analyze_message("I'm locked out of my room, my keycard isn't working.", {"guest": "Kay"}, room="102")
    assert "safety" not in m_lockout["topics"]
    assert m_lockout["escalate"] is False
    assert "room_problem" in m_lockout["topics"]

    m_lockin = analyze_message("I'm trapped inside the bathroom, the door handle snapped and I can't get out!", {"guest": "Kay"}, room="102")
    assert "safety" in m_lockin["topics"]
    assert m_lockin["escalate"] is True


def test_notice_parsing():
    n1 = parse_notice("Urgent: Water leak on floor 3. Please move all guests off floor 3 before 15:30.", hotel_time="13:00")
    assert n1["deadline"] == "15:30"
    assert n1["affected_floors"] == [3]
    assert n1["action_type"] == "block_and_evacuate"

    n2 = parse_notice("One cleaner has gone home sick, only 1 cleaner available from 12:00.", hotel_time="11:45")
    assert n2["suggested_max_cleaners"] == 1


def test_stale_bookings_do_not_overwrite_events(tmp_path: Path):
    st = HotelState(tmp_path / "state.json")
    st.update_hotel_time("09:00")
    st.sync_bookings({
        "hotel_time": "09:00",
        "bookings": [
            {"booking_id": "B1", "guest": "Amy", "room_type": "single", "step_free": False, "status": "confirmed", "room": None, "comment": "", "arrival_time": "10:00"},
            {"booking_id": "B2", "guest": "Ben", "room_type": "double", "step_free": False, "status": "confirmed", "room": None, "comment": "", "arrival_time": "10:30"},
        ],
    })
    st.apply_event({"event_id": 1, "type": "booking.changed", "occurred_at": "09:15", "data": {"booking_id": "B1", "step_free": True, "comment": "wheelchair"}})
    st.apply_event({"event_id": 2, "type": "booking.cancelled", "occurred_at": "09:20", "data": {"booking_id": "B2"}})

    # Now stale hourly /bookings comes back with old values!
    st.sync_bookings({
        "hotel_time": "09:25",
        "bookings": [
            {"booking_id": "B1", "guest": "Amy", "room_type": "single", "step_free": False, "status": "confirmed", "room": None, "comment": "", "arrival_time": "10:00"},
            {"booking_id": "B2", "guest": "Ben", "room_type": "double", "step_free": False, "status": "confirmed", "room": None, "comment": "", "arrival_time": "10:30"},
        ],
    })
    assert st.bookings["B1"]["step_free"] is True
    assert st.bookings["B1"]["comment"] == "wheelchair"
    assert st.booking_constraints["B1"]["require_step_free"] is True
    assert st.bookings["B2"]["status"] == "cancelled"


def test_scheduler_conserves_floor1_and_respects_cleaning_safety(tmp_path: Path):
    st = HotelState(tmp_path / "state.json")
    st.update_hotel_time("10:00")
    st.bookings["S1"] = {"booking_id": "S1", "guest": "Norm", "room_type": "single", "step_free": False, "status": "confirmed", "room": "", "comment": "", "arrival_time": "10:05"}
    st.bookings["S2"] = {"booking_id": "S2", "guest": "Access", "room_type": "single", "step_free": True, "status": "confirmed", "room": "", "comment": "", "arrival_time": "10:05"}
    st._refresh_constraint_locked("S1")
    st._refresh_constraint_locked("S2")

    r1 = choose_best_room(st, "S1")
    r2 = choose_best_room(st, "S2")
    assert r1 and not r1.startswith("1")  # preserves floor 1!
    assert r2 and r2.startswith("1")      # must be floor 1!

    # Occupied dirty room must NEVER be sent a cleaner
    st.rooms["201"]["clean"] = False
    st.rooms["201"]["occupied_by"] = "G9"
    st.rooms["201"]["dirty_since"] = "06:00"
    # Three dirty free rooms -> max 2 cleaners returned!
    for rm, since in [("202", "09:00"), ("203", "07:00"), ("204", "08:00")]:
        st.rooms[rm]["clean"] = False
        st.rooms[rm]["occupied_by"] = None
        st.rooms[rm]["dirty_since"] = since
    to_clean = compute_cleaning_actions(st)
    assert "201" not in to_clean
    assert len(to_clean) == 2
    assert to_clean[0] == "203"  # oldest dirty first!


def test_end_to_end_engine_against_mock_server(tmp_path: Path):
    import json as _json
    from urllib.parse import urlparse

    mock = MockHotelState()
    mock.bookings = {
        "B1": {"booking_id": "B1", "guest": "Alice", "room_type": "single", "children": 0, "step_free": True, "status": "confirmed", "room": None, "comment": "", "arrival_time": "06:10"},
        "B2": {"booking_id": "B2", "guest": "Bob", "room_type": "double", "children": 0, "step_free": False, "status": "confirmed", "room": None, "comment": "Quiet high floor away from lift", "arrival_time": "06:10"},
        "B3": {"booking_id": "B3", "guest": "Cara", "room_type": "double", "children": 0, "step_free": False, "status": "checked_in", "room": 303, "comment": "", "checkout_due": "07:00"},
    }
    mock.rooms["303"]["occupied_by"] = "B3"
    mock.snapshot_hourly_bookings()
    mock.add_event("guest.arrived", {"booking_id": "B1"})
    mock.add_event("guest.arrived", {"booking_id": "B2"})
    mock.add_event("message.received", {"message_id": "M1", "booking_id": "B3", "text": "The toilet is broken and I want my money back!"})

    mock_app = create_mock_app(mock)
    mock_client = mock_app.test_client()

    class _FakeResp:
        def __init__(self, r):
            self.status_code = r.status_code
            self.content = r.get_data()
            self.text = r.get_data(as_text=True)
            self.headers = dict(r.headers)

        def json(self):
            return _json.loads(self.text)

    cfg = Config(
        api_base_url="http://mock.local/api/hotel/v1",
        api_key="test-key",
        state_file=tmp_path / "engine_state.json",
        max_requests_per_sec=4.2,
        events_poll_sec=0.0,
        rooms_poll_sec=0.0,
        bookings_poll_sec=0.0,
        status_poll_sec=0.0,
        auto_start_engine=False,
    )
    flask_app = create_app(cfg, start_engine=False)
    engine = flask_app.config["HOTEL_ENGINE"]
    state = flask_app.config["HOTEL_STATE"]
    api_client = flask_app.config["HOTEL_CLIENT"]

    def _inprocess_request(method, url, params=None, json=None, timeout=None):
        parsed = urlparse(url)
        headers = dict(api_client._session.headers)
        r = mock_client.open(parsed.path, method=method, query_string=params, json=json, headers=headers)
        return _FakeResp(r)

    api_client._session.request = _inprocess_request

    # Tick 1: ingest + assign B1/B2 + reply M1 + dispatch repair 303
    engine.step_once()
    assert str(mock.bookings["B1"]["room"]).startswith("1")
    assert int(str(mock.bookings["B2"]["room"])) // 100 >= 3
    assert int(str(mock.bookings["B2"]["room"])) % 100 >= 3
    assert "M1" in mock.replied_ids
    m1_reply = next(a for a in mock.actions_log if a["action"] == "reply" and a["message_id"] == "M1")
    assert m1_reply["escalate"] is True
    assert "refund" in m1_reply["topics"]
    assert "room_problem" in m1_reply["topics"]
    assert any(a["action"] == "repair" and a["room"] == "303" for a in mock.actions_log)

    # Checkout B3 -> dirty -> cleaner dispatched -> advance 50m -> clean!
    mock.rooms["303"]["occupied_by"] = None
    mock.rooms["303"]["clean"] = False
    mock.bookings["B3"]["status"] = "checked_out"
    mock.add_event("guest.checked_out", {"booking_id": "B3", "room": 303})
    engine.step_once()
    assert any(a["action"] == "clean" and a["room"] == "303" for a in mock.actions_log)
    assert not any(a["action"] == "clean" and a["was_occupied"] for a in mock.actions_log)

    mock.advance(50)
    engine.step_once()
    assert mock.rooms["303"]["clean"] is True
    assert state.rooms["303"]["clean"] is True

    # Add staying guest B4 in room 304, then notice arrives: evacuate floor 3!
    mock.bookings["B4"] = {"booking_id": "B4", "guest": "Dan", "room_type": "double", "children": 0, "step_free": False, "status": "checked_in", "room": 304, "comment": "", "checkout_due": "11:00"}
    mock.rooms["304"]["occupied_by"] = "B4"
    mock.snapshot_hourly_bookings()
    mock.add_event("notice", {"text": "Water leak on floor 3. Move all guests off floor 3 before 12:00."})
    engine.step_once()
    assert len(state.notices) == 1
    nid = state.notices[0]["id"]
    res = engine.apply_notice_plan(nid)
    assert res["ok"] is True
    # B4 must have been moved off floor 3!
    assert int(str(mock.bookings["B4"]["room"])) // 100 != 3
    # No staying guests remain on floor 3!
    for bid, b in mock.bookings.items():
        if b["status"] == "checked_in":
            assert int(str(b["room"])) // 100 != 3

    # Dashboard route works
    tc = flask_app.test_client()
    assert tc.get("/").status_code == 200
    dash = tc.get("/api/dashboard").get_json()
    assert dash["metrics"]["notices"] == 1
    assert dash["metrics"]["blocked"] >= 5

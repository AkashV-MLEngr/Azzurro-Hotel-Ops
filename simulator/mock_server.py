from __future__ import annotations

"""Standalone local mock of the Azzurro Hotel API for safe dry-run testing."""

import threading
import time
from typing import Any, Dict, List

from flask import Flask, jsonify, request

from app.models import all_default_rooms, floor_from_number, format_hotel_time, room_type_from_number


class MockHotelState:
    def __init__(self):
        self.lock = threading.Lock()
        self.minutes = 6 * 60  # 06:00
        self.finished = False
        self.api_key = "test-key"
        self.events: List[Dict[str, Any]] = []
        self.rooms: Dict[str, Dict[str, Any]] = {
            r: {
                "room": int(r),
                "floor": floor_from_number(r),
                "type": room_type_from_number(r),
                "occupied_by": None,
                "clean": True,
                "cleaner_inside": False,
            }
            for r in all_default_rooms()
        }
        self.bookings: Dict[str, Dict[str, Any]] = {}
        self.hourly_bookings_snapshot: List[Dict[str, Any]] = []
        self.actions_log: List[Dict[str, Any]] = []
        self.replied_ids: set[str] = set()
        self.cleaning_done_at: Dict[str, int] = {}
        self.repair_done_at: Dict[str, int] = {}

    @property
    def hotel_time(self) -> str:
        return format_hotel_time(self.minutes)

    def add_event(self, etype: str, data: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            eid = len(self.events) + 1
            ev = {
                "event_id": eid,
                "type": etype,
                "occurred_at": self.hotel_time,
                "data": data,
            }
            self.events.append(ev)
            return ev

    def advance(self, delta_minutes: int) -> None:
        finished_clean: List[str] = []
        finished_repair: List[str] = []
        with self.lock:
            self.minutes += delta_minutes
            if self.minutes >= 22 * 60:
                self.minutes = 22 * 60
                self.finished = True
            for rid, done_at in list(self.cleaning_done_at.items()):
                if self.minutes >= done_at:
                    self.rooms[rid]["clean"] = True
                    self.rooms[rid]["cleaner_inside"] = False
                    finished_clean.append(rid)
                    del self.cleaning_done_at[rid]
            for rid, done_at in list(self.repair_done_at.items()):
                if self.minutes >= done_at:
                    finished_repair.append(rid)
                    del self.repair_done_at[rid]
        for rid in finished_clean:
            self.add_event("cleaning.finished", {"room": int(rid)})
        for rid in finished_repair:
            self.add_event("repair.finished", {"room": int(rid)})

    def snapshot_hourly_bookings(self) -> None:
        with self.lock:
            self.hourly_bookings_snapshot = [dict(b) for b in self.bookings.values()]


def create_mock_app(mock: MockHotelState | None = None) -> Flask:
    state = mock or MockHotelState()
    app = Flask(__name__)
    app.config["MOCK_STATE"] = state

    def _check_auth():
        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {state.api_key}":
            return jsonify({"error": "Unauthorized", "hotel_time": state.hotel_time}), 401
        return None

    @app.get("/api/hotel/v1/status")
    def status():
        err = _check_auth()
        if err:
            return err
        return jsonify({"hotel_time": state.hotel_time, "finished": state.finished})

    @app.get("/api/hotel/v1/rooms")
    def rooms():
        err = _check_auth()
        if err:
            return err
        with state.lock:
            return jsonify({"hotel_time": state.hotel_time, "rooms": list(state.rooms.values())})

    @app.get("/api/hotel/v1/bookings")
    def bookings():
        err = _check_auth()
        if err:
            return err
        with state.lock:
            return jsonify({"hotel_time": state.hotel_time, "bookings": state.hourly_bookings_snapshot})

    @app.get("/api/hotel/v1/events")
    def events():
        err = _check_auth()
        if err:
            return err
        try:
            after = int(request.args.get("after", 0))
        except ValueError:
            after = 0
        with state.lock:
            batch = [e for e in state.events if e["event_id"] > after][:50]
            nxt = batch[-1]["event_id"] if batch else after
            return jsonify({"hotel_time": state.hotel_time, "events": batch, "next": nxt})

    @app.post("/api/hotel/v1/assign")
    def assign():
        err = _check_auth()
        if err:
            return err
        body = request.get_json(force=True)
        bid = str(body["booking_id"])
        rid = str(body["room"])
        with state.lock:
            state.actions_log.append({"action": "assign", "booking_id": bid, "room": rid, "at": state.hotel_time})
            # Release previous room occupied by this booking
            for r_id, rec in state.rooms.items():
                if rec["occupied_by"] == bid:
                    rec["occupied_by"] = None
            state.rooms[rid]["occupied_by"] = bid
            b = state.bookings.setdefault(bid, {"booking_id": bid})
            b["room"] = int(rid)
            b["status"] = "checked_in"
        return jsonify({"ok": True, "hotel_time": state.hotel_time})

    @app.post("/api/hotel/v1/clean")
    def clean():
        err = _check_auth()
        if err:
            return err
        body = request.get_json(force=True)
        rid = str(body["room"])
        with state.lock:
            rec = state.rooms[rid]
            state.actions_log.append({"action": "clean", "room": rid, "was_occupied": bool(rec["occupied_by"]), "at": state.hotel_time})
            rec["cleaner_inside"] = True
            state.cleaning_done_at[rid] = state.minutes + 30
        return jsonify({"ok": True, "hotel_time": state.hotel_time})

    @app.post("/api/hotel/v1/repair")
    def repair():
        err = _check_auth()
        if err:
            return err
        body = request.get_json(force=True)
        rid = str(body["room"])
        with state.lock:
            state.actions_log.append({"action": "repair", "room": rid, "at": state.hotel_time})
            state.repair_done_at[rid] = state.minutes + 45
        return jsonify({"ok": True, "hotel_time": state.hotel_time})

    @app.post("/api/hotel/v1/reply")
    def reply():
        err = _check_auth()
        if err:
            return err
        body = request.get_json(force=True)
        mid = str(body["message_id"])
        with state.lock:
            if mid in state.replied_ids:
                return jsonify({"error": "Already replied", "hotel_time": state.hotel_time}), 409
            state.replied_ids.add(mid)
            state.actions_log.append({"action": "reply", **body, "at": state.hotel_time})
        return jsonify({"ok": True, "hotel_time": state.hotel_time})

    return app


def _seed_demo_scenario(mock: MockHotelState) -> None:
    mock.bookings = {
        "B1": {"booking_id": "B1", "guest": "Alice Brown", "room_type": "single", "children": 0, "step_free": True, "nights": 2, "status": "confirmed", "room": None, "comment": "", "arrival_time": "06:30"},
        "B2": {"booking_id": "B2", "guest": "Bob Green", "room_type": "double", "children": 0, "step_free": False, "nights": 1, "status": "confirmed", "room": None, "comment": "Please give me a quiet room away from the lift on a high floor", "arrival_time": "06:45"},
        "B3": {"booking_id": "B3", "guest": "Clara Hill", "room_type": "double", "children": 1, "step_free": False, "nights": 3, "status": "checked_in", "room": 304, "comment": "", "checkout_due": "07:00"},
    }
    mock.rooms["304"]["occupied_by"] = "B3"
    mock.snapshot_hourly_bookings()
    mock.add_event("guest.arrived", {"booking_id": "B1"})
    mock.add_event("guest.arrived", {"booking_id": "B2"})
    mock.add_event("message.received", {"message_id": "M1", "booking_id": "B3", "text": "The shower is leaking water everywhere and I want a refund!"})


if __name__ == "__main__":
    mock = MockHotelState()
    _seed_demo_scenario(mock)
    app = create_mock_app(mock)

    def _clock_driver():
        step = 0
        while not mock.finished:
            time.sleep(2.0)
            step += 1
            mock.advance(10)
            if step == 4:
                mock.add_event("guest.checked_out", {"booking_id": "B3", "room": 304})
            if step == 6:
                mock.add_event("message.received", {"message_id": "M2", "booking_id": "B1", "text": "There are sparks coming from the bedside socket!"})
            if step == 9:
                mock.add_event("notice", {"text": "Urgent: Water leak on floor 3. Please move all guests off floor 3 and do not assign floor 3 rooms by 10:00."})

    threading.Thread(target=_clock_driver, daemon=True).start()
    print("Mock hotel API running on http://127.0.0.1:5099/api/hotel/v1 (Bearer test-key)")
    app.run(host="127.0.0.1", port=5099, debug=False, use_reloader=False, threaded=True)

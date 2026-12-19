from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Set

from .models import (
    all_default_rooms,
    elapsed_minutes,
    floor_from_number,
    normalize_room_id,
    parse_hotel_time,
    position_from_number,
    room_type_from_number,
)
from .nlp import parse_booking_comment, parse_notice

logger = logging.getLogger(__name__)


def _default_room_record(room_id: str) -> Dict[str, Any]:
    return {
        "room": room_id,
        "floor": floor_from_number(room_id),
        "position": position_from_number(room_id),
        "type": room_type_from_number(room_id),
        "occupied_by": None,
        "clean": True,
        "cleaner_inside": False,
        "dirty_since": None,
        "cleaning_started_at": None,
        "repair_in_progress": False,
        "repair_started_at": None,
        "last_checked_out_at": None,
        "last_cleaned_at": None,
        "last_repaired_at": None,
        "blocked": False,
        "block_reason": "",
        "no_clean": False,
    }


class HotelState:
    """Thread-safe, event-sourced hotel state with atomic disk persistence."""

    def __init__(self, state_file: Path, max_cleaners: int = 2, repair_workers: int = 1):
        self.state_file = Path(state_file)
        self._lock = threading.RLock()

        self.hotel_time: str = ""
        self.day_finished: bool = False
        self.day_status: Dict[str, Any] = {}
        self.last_event_id: int = 0
        self.room_id_is_int: bool = True

        # Core collections
        self.rooms: Dict[str, Dict[str, Any]] = {r: _default_room_record(r) for r in all_default_rooms()}
        self.bookings: Dict[str, Dict[str, Any]] = {}
        self.event_overrides: Dict[str, Dict[str, Any]] = {}
        self.booking_constraints: Dict[str, Dict[str, Any]] = {}
        self.planned_assignments: Dict[str, str] = {}  # booking_id -> room_id (internal plan)
        self.confirmed_assignments: Dict[str, str] = {}  # booking_id -> room_id (POST /assign sent)

        # Guest messages
        self.messages: Dict[str, Dict[str, Any]] = {}
        self.replied_message_ids: Set[str] = set()

        # Staff tracking
        self.max_cleaners: int = max_cleaners
        self.cleaning_in_flight: Dict[str, str] = {}  # room_id -> started_at hotel_time
        self.cleaning_requested_wall: Dict[str, float] = {}  # room_id -> wall time
        self.repair_workers: int = repair_workers
        self.repair_paused: bool = False
        self.repair_in_flight: Dict[str, Dict[str, Any]] = {}  # room_id -> {started_at, message_id, wall}
        self.repair_queue: List[Dict[str, Any]] = []  # [{room, priority, requested_at, reason, message_id, booking_id}]

        # Notices & overrides
        self.notices: List[Dict[str, Any]] = []
        self.blocked_rooms: Dict[str, str] = {}  # room_id -> reason
        self.no_clean_rooms: Dict[str, str] = {}  # room_id -> reason

        # Telemetry & logs
        self.events_seen: Deque[Dict[str, Any]] = deque(maxlen=250)
        self.activity_log: Deque[Dict[str, Any]] = deque(maxlen=250)
        self.auto_pilot: bool = True
        self.auto_assign: bool = True
        self.auto_clean: bool = True
        self.auto_repair: bool = True
        self.auto_reply: bool = True
        self.last_bookings_sync: float = 0.0
        self.last_rooms_sync: float = 0.0
        self.last_events_sync: float = 0.0

        self.load()

    def log_action(self, level: str, category: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        entry = {
            "wall_time": time.strftime("%H:%M:%S"),
            "hotel_time": self.hotel_time or "--:--",
            "level": level,
            "category": category,
            "message": message,
            "details": details or {},
        }
        with self._lock:
            self.activity_log.appendleft(entry)
        log_fn = getattr(logger, level.lower(), logger.info)
        log_fn("[%s] [%s] %s", entry["hotel_time"], category, message)

    def reset(self, reason: str = "manual reset") -> None:
        with self._lock:
            self.hotel_time = ""
            self.day_finished = False
            self.day_status = {}
            self.last_event_id = 0
            self.rooms = {r: _default_room_record(r) for r in all_default_rooms()}
            self.bookings = {}
            self.event_overrides = {}
            self.booking_constraints = {}
            self.planned_assignments = {}
            self.confirmed_assignments = {}
            self.messages = {}
            self.replied_message_ids = set()
            self.cleaning_in_flight = {}
            self.cleaning_requested_wall = {}
            self.repair_in_flight = {}
            self.repair_queue = []
            self.repair_paused = False
            self.max_cleaners = 2
            self.notices = []
            self.blocked_rooms = {}
            self.no_clean_rooms = {}
            self.events_seen.clear()
            self.activity_log.clear()
            self.last_bookings_sync = 0.0
            self.last_rooms_sync = 0.0
            self.last_events_sync = 0.0
        self.log_action("info", "system", f"State reset ({reason})")
        self.save()

    def update_hotel_time(self, new_time: str) -> None:
        if not new_time:
            return
        with self._lock:
            old_m = parse_hotel_time(self.hotel_time)
            new_m = parse_hotel_time(new_time)
            # Detect a brand-new day restart (e.g. jumped back from >10:00 to <08:00)
            if old_m is not None and new_m is not None and old_m - new_m > 180 and new_m <= 480:
                logger.warning("Detected hotel clock rollback %s -> %s; resetting state for new day!", self.hotel_time, new_time)
                self.reset(reason=f"new day clock {self.hotel_time} -> {new_time}")
            self.hotel_time = new_time

    def update_status(self, data: Dict[str, Any]) -> None:
        with self._lock:
            self.day_status = dict(data)
            if data.get("hotel_time"):
                self.hotel_time = str(data["hotel_time"])
            if "finished" in data:
                self.day_finished = bool(data["finished"])
            elif "day_finished" in data:
                self.day_finished = bool(data["day_finished"])
            elif str(data.get("status", "")).lower() in ("finished", "complete", "completed", "ended", "closed"):
                self.day_finished = True

    def sync_rooms(self, payload: Dict[str, Any]) -> None:
        rooms_list = payload.get("rooms")
        if rooms_list is None and isinstance(payload.get("data"), list):
            rooms_list = payload["data"]
        if not isinstance(rooms_list, list):
            return

        with self._lock:
            if payload.get("hotel_time"):
                self.hotel_time = str(payload["hotel_time"])
            self.last_rooms_sync = time.time()

            for item in rooms_list:
                if not isinstance(item, dict):
                    continue
                raw_room = item.get("room")
                if raw_room is None:
                    continue
                if isinstance(raw_room, int):
                    self.room_id_is_int = True
                elif isinstance(raw_room, str):
                    self.room_id_is_int = False
                rid = normalize_room_id(raw_room)
                rec = self.rooms.setdefault(rid, _default_room_record(rid))

                was_clean = rec["clean"]
                rec["floor"] = int(item.get("floor") or floor_from_number(rid))
                rec["position"] = position_from_number(rid)
                rec["type"] = str(item.get("type") or room_type_from_number(rid)).lower()
                occ = item.get("occupied_by")
                rec["occupied_by"] = str(occ) if occ else None
                rec["clean"] = bool(item.get("clean", True))
                rec["cleaner_inside"] = bool(item.get("cleaner_inside", False))
                rec["blocked"] = rid in self.blocked_rooms
                rec["block_reason"] = self.blocked_rooms.get(rid, "")
                rec["no_clean"] = rid in self.no_clean_rooms

                # Track when room became dirty
                if not rec["clean"]:
                    if not rec["dirty_since"] and was_clean:
                        rec["dirty_since"] = self.hotel_time
                    elif not rec["dirty_since"]:
                        rec["dirty_since"] = self.hotel_time
                else:
                    rec["dirty_since"] = None
                    rec["cleaning_started_at"] = None
                    # Clear in-flight cleaning if room is confirmed clean & cleaner left
                    if not rec["cleaner_inside"]:
                        if rid in self.cleaning_in_flight:
                            wall_age = time.time() - self.cleaning_requested_wall.get(rid, 0)
                            if wall_age > 1.5:
                                self.cleaning_in_flight.pop(rid, None)
                                self.cleaning_requested_wall.pop(rid, None)
                                rec["last_cleaned_at"] = self.hotel_time

                # Keep room occupied_by mirrored onto booking state
                if rec["occupied_by"]:
                    bid = rec["occupied_by"]
                    b = self.bookings.get(bid)
                    if b:
                        b["room"] = rid
                        if b.get("status") not in ("checked_in", "staying", "in_house"):
                            b["status"] = "checked_in"
                    self.confirmed_assignments[bid] = rid

                # Reconcile cleaning_in_flight if cleaner_inside is True
                if rec["cleaner_inside"] and rid not in self.cleaning_in_flight:
                    self.cleaning_in_flight[rid] = self.hotel_time
                    rec["cleaning_started_at"] = self.hotel_time

    def sync_bookings(self, payload: Dict[str, Any]) -> None:
        """Merge hourly /bookings report WITHOUT overwriting newer event-sourced updates."""
        bookings_list = payload.get("bookings")
        if bookings_list is None and isinstance(payload.get("data"), list):
            bookings_list = payload["data"]
        if not isinstance(bookings_list, list):
            return

        with self._lock:
            if payload.get("hotel_time"):
                self.hotel_time = str(payload["hotel_time"])
            self.last_bookings_sync = time.time()

            for raw in bookings_list:
                if not isinstance(raw, dict):
                    continue
                bid = str(raw.get("booking_id") or "").strip()
                if not bid:
                    continue

                existing = self.bookings.get(bid, {})
                merged = {**existing, **raw}
                merged["booking_id"] = bid
                if merged.get("room") is not None:
                    merged["room"] = normalize_room_id(merged["room"])
                else:
                    merged["room"] = ""

                # Re-apply authoritative event-sourced overrides on top of stale report
                overrides = self.event_overrides.get(bid, {})
                for k, v in overrides.items():
                    merged[k] = v

                # Never downgrade a confirmed room assignment we made recently if report is blank
                if not merged.get("room") and bid in self.confirmed_assignments:
                    if merged.get("status") not in ("cancelled", "checked_out", "left"):
                        merged["room"] = self.confirmed_assignments[bid]

                self.bookings[bid] = merged
                self._refresh_constraint_locked(bid)

    def _refresh_constraint_locked(self, booking_id: str) -> None:
        b = self.bookings.get(booking_id)
        if not b:
            return
        self.booking_constraints[booking_id] = parse_booking_comment(b.get("comment"), b)

    def apply_event(self, event: Dict[str, Any]) -> None:
        """Apply a single real-time event to state."""
        if not isinstance(event, dict):
            return
        eid_raw = event.get("event_id")
        try:
            eid = int(eid_raw) if eid_raw is not None else 0
        except (ValueError, TypeError):
            eid = 0

        etype = str(event.get("type") or "").strip()
        occurred_at = str(event.get("occurred_at") or self.hotel_time or "")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}

        with self._lock:
            if eid and eid <= self.last_event_id:
                return
            if eid:
                self.last_event_id = eid
            self.last_events_sync = time.time()
            self.events_seen.appendleft(
                {
                    "event_id": eid,
                    "type": etype,
                    "occurred_at": occurred_at,
                    "data": data,
                }
            )

            if etype == "booking.created":
                bid = str(data.get("booking_id") or "").strip()
                if bid:
                    booking = dict(data)
                    booking["booking_id"] = bid
                    booking.setdefault("status", "confirmed")
                    booking["room"] = normalize_room_id(booking.get("room"))
                    self.bookings[bid] = booking
                    ov = self.event_overrides.setdefault(bid, {})
                    for k, v in booking.items():
                        ov[k] = v
                    self._refresh_constraint_locked(bid)
                    self.log_action("info", "booking", f"New booking {bid} ({booking.get('guest', '?')}, {booking.get('room_type', '?')}, step_free={booking.get('step_free', False)})")

            elif etype == "booking.changed":
                bid = str(data.get("booking_id") or "").strip()
                if bid:
                    changes = {k: v for k, v in data.items() if k != "booking_id"}
                    # Handle nested {"changes": {...}} shape if backend uses it
                    if "changes" in changes and isinstance(changes["changes"], dict):
                        changes = dict(changes["changes"])
                    if "room" in changes:
                        changes["room"] = normalize_room_id(changes["room"])
                    b = self.bookings.setdefault(bid, {"booking_id": bid, "status": "confirmed", "room": ""})
                    b.update(changes)
                    ov = self.event_overrides.setdefault(bid, {})
                    ov.update(changes)
                    self._refresh_constraint_locked(bid)
                    self.log_action("info", "booking", f"Booking {bid} changed: {changes}")

            elif etype == "booking.cancelled":
                bid = str(data.get("booking_id") or "").strip()
                if bid:
                    b = self.bookings.setdefault(bid, {"booking_id": bid})
                    b["status"] = "cancelled"
                    ov = self.event_overrides.setdefault(bid, {})
                    ov["status"] = "cancelled"
                    self.planned_assignments.pop(bid, None)
                    self.confirmed_assignments.pop(bid, None)
                    # Clear room reservation if unassigned / not physically occupied
                    old_room = normalize_room_id(b.get("room"))
                    if old_room and old_room in self.rooms and self.rooms[old_room].get("occupied_by") == bid:
                        self.rooms[old_room]["occupied_by"] = None
                    b["room"] = ""
                    ov["room"] = ""
                    self.log_action("info", "booking", f"Booking {bid} cancelled")

            elif etype == "guest.arrived":
                bid = str(data.get("booking_id") or "").strip()
                if bid:
                    b = self.bookings.setdefault(bid, {"booking_id": bid})
                    # Track arrival; if already assigned & clean room they may be checked in quickly
                    b["arrived_at"] = occurred_at or self.hotel_time
                    b["waiting_for_room"] = True
                    b["status"] = "arrived"
                    ov = self.event_overrides.setdefault(bid, {})
                    ov["arrived_at"] = b["arrived_at"]
                    ov["status"] = "arrived"
                    if data.get("room"):
                        rid = normalize_room_id(data["room"])
                        b["room"] = rid
                        ov["room"] = rid
                        self.confirmed_assignments[bid] = rid
                    self._refresh_constraint_locked(bid)
                    self.log_action("info", "arrival", f"Guest arrived: {bid} ({b.get('guest', '?')}, room={b.get('room') or 'NONE'})")

            elif etype == "guest.checked_out":
                bid = str(data.get("booking_id") or "").strip()
                rid = normalize_room_id(data.get("room"))
                if bid:
                    b = self.bookings.setdefault(bid, {"booking_id": bid})
                    if not rid:
                        rid = normalize_room_id(b.get("room")) or self.confirmed_assignments.get(bid, "")
                    b["status"] = "checked_out"
                    b["waiting_for_room"] = False
                    b["checked_out_at"] = occurred_at or self.hotel_time
                    ov = self.event_overrides.setdefault(bid, {})
                    ov["status"] = "checked_out"
                    ov["waiting_for_room"] = False
                    ov["checked_out_at"] = b["checked_out_at"]
                    self.planned_assignments.pop(bid, None)
                    self.confirmed_assignments.pop(bid, None)
                if rid and rid in self.rooms:
                    rec = self.rooms[rid]
                    rec["occupied_by"] = None
                    rec["clean"] = False
                    rec["dirty_since"] = occurred_at or self.hotel_time
                    rec["last_checked_out_at"] = occurred_at or self.hotel_time
                self.log_action("info", "checkout", f"Guest {bid} checked out of room {rid or '?'} → marked DIRTY")

            elif etype == "message.received":
                mid = str(data.get("message_id") or "").strip()
                bid = str(data.get("booking_id") or "").strip()
                text = str(data.get("text") or "").strip()
                if mid and mid not in self.messages:
                    self.messages[mid] = {
                        "message_id": mid,
                        "booking_id": bid,
                        "text": text,
                        "received_at": occurred_at or self.hotel_time,
                        "replied": mid in self.replied_message_ids,
                        "reply_text": "",
                        "topics": [],
                        "escalate": False,
                        "urgent": False,
                        "needs_repair": False,
                        "repair_room": "",
                        "replied_at": "",
                        "source": "",
                        "error": "",
                    }
                    self.log_action("info", "message", f"Message {mid} from {bid}: {text[:120]}")

            elif etype == "cleaning.finished":
                rid = normalize_room_id(data.get("room"))
                if rid and rid in self.rooms:
                    rec = self.rooms[rid]
                    rec["clean"] = True
                    rec["cleaner_inside"] = False
                    rec["dirty_since"] = None
                    rec["cleaning_started_at"] = None
                    rec["last_cleaned_at"] = occurred_at or self.hotel_time
                self.cleaning_in_flight.pop(rid, None)
                self.cleaning_requested_wall.pop(rid, None)
                self.log_action("info", "cleaning", f"Cleaning finished for room {rid}")

            elif etype == "repair.finished":
                rid = normalize_room_id(data.get("room"))
                if rid and rid in self.rooms:
                    rec = self.rooms[rid]
                    rec["repair_in_progress"] = False
                    rec["repair_started_at"] = None
                    rec["last_repaired_at"] = occurred_at or self.hotel_time
                self.repair_in_flight.pop(rid, None)
                self.log_action("info", "repair", f"Repair finished for room {rid}")

            elif etype == "notice":
                text = str(data.get("text") or "").strip()
                if text:
                    parsed = parse_notice(text, hotel_time=occurred_at or self.hotel_time)
                    parsed["id"] = f"notice-{eid or len(self.notices) + 1}"
                    parsed["event_id"] = eid
                    parsed["acknowledged"] = False
                    parsed["resolved"] = False
                    self.notices.insert(0, parsed)
                    self.log_action("warning", "notice", f"NOTICE RECEIVED (deadline {parsed.get('deadline') or 'unknown'}): {text}")

            else:
                self.log_action("info", "event", f"Event {etype}: {data}")

    # ------------------------------------------------------------------
    # Mutations called after successful POST calls or manual UI actions
    # ------------------------------------------------------------------

    def record_assignment(self, booking_id: str, room_id: str, moved_from: str = "") -> None:
        rid = normalize_room_id(room_id)
        with self._lock:
            self.confirmed_assignments[booking_id] = rid
            self.planned_assignments[booking_id] = rid
            b = self.bookings.setdefault(booking_id, {"booking_id": booking_id})
            b["room"] = rid
            b["waiting_for_room"] = False
            ov = self.event_overrides.setdefault(booking_id, {})
            ov["room"] = rid
            ov["waiting_for_room"] = False
            if b.get("status") in ("arrived", "waiting"):
                b["status"] = "checked_in"
                ov["status"] = "checked_in"

            if moved_from and moved_from != rid and moved_from in self.rooms:
                if self.rooms[moved_from].get("occupied_by") == booking_id:
                    self.rooms[moved_from]["occupied_by"] = None
            if rid in self.rooms and b.get("status") in ("checked_in", "staying", "in_house"):
                self.rooms[rid]["occupied_by"] = booking_id

    def record_cleaning_started(self, room_id: str) -> None:
        rid = normalize_room_id(room_id)
        with self._lock:
            self.cleaning_in_flight[rid] = self.hotel_time
            self.cleaning_requested_wall[rid] = time.time()
            if rid in self.rooms:
                self.rooms[rid]["cleaner_inside"] = True
                self.rooms[rid]["cleaning_started_at"] = self.hotel_time

    def record_repair_started(self, room_id: str, message_id: str = "", reason: str = "") -> None:
        rid = normalize_room_id(room_id)
        with self._lock:
            self.repair_in_flight[rid] = {
                "room": rid,
                "started_at": self.hotel_time,
                "message_id": message_id,
                "reason": reason,
                "wall": time.time(),
            }
            if rid in self.rooms:
                self.rooms[rid]["repair_in_progress"] = True
                self.rooms[rid]["repair_started_at"] = self.hotel_time
            # Remove from queue
            self.repair_queue = [j for j in self.repair_queue if j.get("room") != rid or (message_id and j.get("message_id") != message_id)]

    def enqueue_repair(
        self,
        room_id: str,
        priority: int = 3,
        reason: str = "",
        message_id: str = "",
        booking_id: str = "",
    ) -> bool:
        rid = normalize_room_id(room_id)
        if not rid:
            return False
        with self._lock:
            # Skip if already repairing or already queued for this room
            if rid in self.repair_in_flight:
                return False
            for job in self.repair_queue:
                if job["room"] == rid:
                    # Upgrade priority if more urgent
                    if priority < job["priority"]:
                        job["priority"] = priority
                        job["reason"] = reason or job["reason"]
                    return False
            self.repair_queue.append(
                {
                    "room": rid,
                    "priority": priority,
                    "requested_at": self.hotel_time,
                    "reason": reason,
                    "message_id": message_id,
                    "booking_id": booking_id,
                }
            )
            self.repair_queue.sort(key=lambda j: (j["priority"], parse_hotel_time(j["requested_at"]) or 0))
            return True

    def record_reply(self, message_id: str, analysis: Dict[str, Any]) -> None:
        with self._lock:
            self.replied_message_ids.add(message_id)
            m = self.messages.setdefault(message_id, {"message_id": message_id})
            m["replied"] = True
            m["replied_at"] = self.hotel_time
            m["reply_text"] = analysis.get("reply_text", "")
            m["topics"] = analysis.get("topics", [])
            m["escalate"] = bool(analysis.get("escalate"))
            m["urgent"] = bool(analysis.get("urgent_reply"))
            m["needs_repair"] = bool(analysis.get("needs_repair"))
            m["repair_room"] = analysis.get("repair_room", "")
            m["source"] = analysis.get("source", "rules")
            m["error"] = ""

    def block_room(self, room_id: str, reason: str = "Blocked by operator") -> None:
        rid = normalize_room_id(room_id)
        with self._lock:
            self.blocked_rooms[rid] = reason
            if rid in self.rooms:
                self.rooms[rid]["blocked"] = True
                self.rooms[rid]["block_reason"] = reason
        self.log_action("warning", "control", f"Room {rid} BLOCKED: {reason}")
        self.save()

    def unblock_room(self, room_id: str) -> None:
        rid = normalize_room_id(room_id)
        with self._lock:
            self.blocked_rooms.pop(rid, None)
            if rid in self.rooms:
                self.rooms[rid]["blocked"] = False
                self.rooms[rid]["block_reason"] = ""
        self.log_action("info", "control", f"Room {rid} unblocked")
        self.save()

    def block_floor(self, floor: int, reason: str = "Floor closed") -> List[str]:
        affected: List[str] = []
        with self._lock:
            for rid, rec in self.rooms.items():
                if rec.get("floor") == floor:
                    self.blocked_rooms[rid] = reason
                    rec["blocked"] = True
                    rec["block_reason"] = reason
                    affected.append(rid)
        self.log_action("warning", "control", f"Floor {floor} BLOCKED ({len(affected)} rooms): {reason}")
        self.save()
        return sorted(affected)

    def unblock_floor(self, floor: int) -> List[str]:
        affected: List[str] = []
        with self._lock:
            for rid, rec in self.rooms.items():
                if rec.get("floor") == floor and rid in self.blocked_rooms:
                    self.blocked_rooms.pop(rid, None)
                    rec["blocked"] = False
                    rec["block_reason"] = ""
                    affected.append(rid)
        self.log_action("info", "control", f"Floor {floor} unblocked ({len(affected)} rooms)")
        self.save()
        return sorted(affected)

    def set_no_clean(self, room_id: str, disabled: bool, reason: str = "Do not clean") -> None:
        rid = normalize_room_id(room_id)
        with self._lock:
            if disabled:
                self.no_clean_rooms[rid] = reason
            else:
                self.no_clean_rooms.pop(rid, None)
            if rid in self.rooms:
                self.rooms[rid]["no_clean"] = disabled
        self.save()

    def reconcile_staff_timeouts(self, cleaning_dur: int = 30, repair_dur: int = 45) -> None:
        """Safety valve in case a finished event is delayed/dropped."""
        with self._lock:
            # Cleanings: only clear if way past duration AND room API shows cleaner_inside=False
            stale_clean = []
            for rid, started_at in self.cleaning_in_flight.items():
                elapsed = elapsed_minutes(started_at, self.hotel_time)
                wall_age = time.time() - self.cleaning_requested_wall.get(rid, 0)
                rec = self.rooms.get(rid, {})
                if wall_age > 3.0 and rec.get("clean") and not rec.get("cleaner_inside"):
                    stale_clean.append(rid)
                elif elapsed is not None and elapsed >= cleaning_dur + 20 and not rec.get("cleaner_inside"):
                    stale_clean.append(rid)
            for rid in stale_clean:
                self.cleaning_in_flight.pop(rid, None)
                self.cleaning_requested_wall.pop(rid, None)
                if rid in self.rooms:
                    self.rooms[rid]["cleaning_started_at"] = None

            # Repairs: clear only if clearly past 45 + 15 hotel minutes (since GET /rooms has no repair flag)
            stale_rep = []
            for rid, info in self.repair_in_flight.items():
                elapsed = elapsed_minutes(info.get("started_at"), self.hotel_time)
                if elapsed is not None and elapsed >= repair_dur + 15:
                    stale_rep.append(rid)
            for rid in stale_rep:
                self.repair_in_flight.pop(rid, None)
                if rid in self.rooms:
                    self.rooms[rid]["repair_in_progress"] = False
                    self.rooms[rid]["repair_started_at"] = None

    def get_active_cleaner_count(self) -> int:
        with self._lock:
            active_rooms = set(self.cleaning_in_flight.keys())
            for rid, rec in self.rooms.items():
                if rec.get("cleaner_inside"):
                    active_rooms.add(rid)
            return len(active_rooms)

    def get_active_repair_count(self) -> int:
        with self._lock:
            return len(self.repair_in_flight)

    def booking_room(self, booking_id: str) -> str:
        with self._lock:
            b = self.bookings.get(booking_id, {})
            rid = normalize_room_id(b.get("room")) or self.confirmed_assignments.get(booking_id, "")
            if rid:
                return rid
            # Check physical occupancy
            for r_id, rec in self.rooms.items():
                if rec.get("occupied_by") == booking_id:
                    return r_id
            return ""

    # ------------------------------------------------------------------
    # Persistence (atomic JSON)
    # ------------------------------------------------------------------

    def save(self) -> None:
        with self._lock:
            payload = {
                "hotel_time": self.hotel_time,
                "day_finished": self.day_finished,
                "last_event_id": self.last_event_id,
                "room_id_is_int": self.room_id_is_int,
                "rooms": self.rooms,
                "bookings": self.bookings,
                "event_overrides": self.event_overrides,
                "planned_assignments": self.planned_assignments,
                "confirmed_assignments": self.confirmed_assignments,
                "messages": self.messages,
                "replied_message_ids": sorted(self.replied_message_ids),
                "max_cleaners": self.max_cleaners,
                "cleaning_in_flight": self.cleaning_in_flight,
                "repair_workers": self.repair_workers,
                "repair_paused": self.repair_paused,
                "repair_in_flight": self.repair_in_flight,
                "repair_queue": self.repair_queue,
                "notices": self.notices,
                "blocked_rooms": self.blocked_rooms,
                "no_clean_rooms": self.no_clean_rooms,
                "auto_pilot": self.auto_pilot,
                "auto_assign": self.auto_assign,
                "auto_clean": self.auto_clean,
                "auto_repair": self.auto_repair,
                "auto_reply": self.auto_reply,
                "events_seen": list(self.events_seen)[:100],
                "activity_log": list(self.activity_log)[:150],
            }
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, self.state_file)
        except Exception as exc:
            logger.warning("Failed to persist state to %s: %s", self.state_file, exc)

    def load(self) -> None:
        if not self.state_file.exists():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Could not load state file %s: %s", self.state_file, exc)
            return
        with self._lock:
            self.hotel_time = raw.get("hotel_time", "")
            self.day_finished = bool(raw.get("day_finished", False))
            self.last_event_id = int(raw.get("last_event_id", 0))
            self.room_id_is_int = bool(raw.get("room_id_is_int", True))
            if isinstance(raw.get("rooms"), dict) and raw["rooms"]:
                self.rooms = raw["rooms"]
            self.bookings = raw.get("bookings", {}) or {}
            self.event_overrides = raw.get("event_overrides", {}) or {}
            self.planned_assignments = raw.get("planned_assignments", {}) or {}
            self.confirmed_assignments = raw.get("confirmed_assignments", {}) or {}
            self.messages = raw.get("messages", {}) or {}
            self.replied_message_ids = set(raw.get("replied_message_ids", []) or [])
            self.max_cleaners = int(raw.get("max_cleaners", self.max_cleaners))
            self.cleaning_in_flight = raw.get("cleaning_in_flight", {}) or {}
            self.repair_workers = int(raw.get("repair_workers", self.repair_workers))
            self.repair_paused = bool(raw.get("repair_paused", False))
            self.repair_in_flight = raw.get("repair_in_flight", {}) or {}
            self.repair_queue = raw.get("repair_queue", []) or []
            self.notices = raw.get("notices", []) or []
            self.blocked_rooms = raw.get("blocked_rooms", {}) or {}
            self.no_clean_rooms = raw.get("no_clean_rooms", {}) or {}
            self.auto_pilot = bool(raw.get("auto_pilot", True))
            self.auto_assign = bool(raw.get("auto_assign", True))
            self.auto_clean = bool(raw.get("auto_clean", True))
            self.auto_repair = bool(raw.get("auto_repair", True))
            self.auto_reply = bool(raw.get("auto_reply", True))
            for e in reversed(raw.get("events_seen", []) or []):
                self.events_seen.appendleft(e)
            for a in reversed(raw.get("activity_log", []) or []):
                self.activity_log.appendleft(a)
            for bid in list(self.bookings.keys()):
                self._refresh_constraint_locked(bid)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            rooms_sorted = [copy.deepcopy(self.rooms[k]) for k in sorted(self.rooms.keys())]
            bookings_list = []
            for bid, b in self.bookings.items():
                bc = copy.deepcopy(b)
                bc["constraints"] = copy.deepcopy(self.booking_constraints.get(bid, {}))
                bc["planned_room"] = self.planned_assignments.get(bid, "")
                bookings_list.append(bc)
            bookings_list.sort(
                key=lambda x: (
                    0 if x.get("status") == "arrived" else 1 if x.get("status") in ("checked_in", "staying", "in_house") else 2,
                    parse_hotel_time(x.get("arrival_time") or x.get("checkout_due")) or 9999,
                    x.get("booking_id", ""),
                )
            )
            messages_list = sorted(
                [copy.deepcopy(m) for m in self.messages.values()],
                key=lambda m: (0 if not m.get("replied") else 1, -(parse_hotel_time(m.get("received_at")) or 0)),
            )

            # Summary metrics
            occupied_count = sum(1 for r in rooms_sorted if r.get("occupied_by"))
            dirty_count = sum(1 for r in rooms_sorted if not r.get("clean") and not r.get("cleaner_inside"))
            clean_free_count = sum(1 for r in rooms_sorted if r.get("clean") and not r.get("occupied_by") and not r.get("blocked"))
            active_cleaners = len(set(self.cleaning_in_flight.keys()) | {r["room"] for r in rooms_sorted if r.get("cleaner_inside")})
            unreplied_count = sum(1 for m in messages_list if not m.get("replied"))
            waiting_guests = [b for b in bookings_list if b.get("status") == "arrived" and (not b.get("room") or b.get("waiting_for_room"))]

            return {
                "hotel_time": self.hotel_time or "--:--",
                "day_finished": self.day_finished,
                "day_status": copy.deepcopy(self.day_status),
                "last_event_id": self.last_event_id,
                "controls": {
                    "auto_pilot": self.auto_pilot,
                    "auto_assign": self.auto_assign,
                    "auto_clean": self.auto_clean,
                    "auto_repair": self.auto_repair,
                    "auto_reply": self.auto_reply,
                    "max_cleaners": self.max_cleaners,
                    "repair_workers": self.repair_workers,
                    "repair_paused": self.repair_paused,
                },
                "metrics": {
                    "occupied": occupied_count,
                    "clean_free": clean_free_count,
                    "dirty": dirty_count,
                    "cleaning": active_cleaners,
                    "max_cleaners": self.max_cleaners,
                    "repairing": len(self.repair_in_flight),
                    "repair_queue": len(self.repair_queue),
                    "blocked": len(self.blocked_rooms),
                    "waiting_guests": len(waiting_guests),
                    "unreplied_messages": unreplied_count,
                    "notices": len(self.notices),
                    "open_notices": sum(1 for n in self.notices if not n.get("resolved")),
                },
                "rooms": rooms_sorted,
                "bookings": bookings_list,
                "messages": messages_list,
                "cleaning_in_flight": copy.deepcopy(self.cleaning_in_flight),
                "repair_in_flight": copy.deepcopy(self.repair_in_flight),
                "repair_queue": copy.deepcopy(self.repair_queue),
                "notices": copy.deepcopy(self.notices),
                "blocked_rooms": copy.deepcopy(self.blocked_rooms),
                "no_clean_rooms": copy.deepcopy(self.no_clean_rooms),
                "events_seen": list(self.events_seen)[:80],
                "activity_log": list(self.activity_log)[:120],
            }

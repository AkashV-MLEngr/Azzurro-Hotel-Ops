from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List, Optional

from .api_client import HotelAPIError, RateLimitedHotelClient
from .config import Config
from .models import parse_hotel_time
from .nlp import analyze_message, analyze_message_with_ai
from .scheduler import (
    choose_best_room,
    compute_assignment_actions,
    compute_cleaning_actions,
    compute_repair_action,
)
from .state import HotelState

logger = logging.getLogger(__name__)


class HotelEngine:
    """Autonomous hotel operations loop with safe manual-override support."""

    def __init__(self, config: Config, state: HotelState, client: RateLimitedHotelClient):
        self.config = config
        self.state = state
        self.client = client

        self._stop_event = threading.Event()
        self._tick_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

        self.running = False
        self.connected = False
        self.last_error = ""
        self.last_tick_at = 0.0
        self.tick_count = 0

        self._next_status_poll = 0.0
        self._next_bookings_poll = 0.0
        self._next_rooms_poll = 0.0
        self._next_events_poll = 0.0
        self._last_save_at = 0.0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self.running = True
        self._thread = threading.Thread(target=self._run_loop, name="hotel-engine", daemon=True)
        self._thread.start()
        self.state.log_action("info", "engine", f"Engine started against {self.config.api_base_url}")

    def stop(self) -> None:
        self._stop_event.set()
        self.running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self.state.save()
        self.state.log_action("info", "engine", "Engine paused/stopped")

    def engine_status(self) -> Dict[str, Any]:
        return {
            "running": self.running,
            "connected": self.connected,
            "configured": self.config.is_configured,
            "api_base_url": self.config.api_base_url,
            "masked_key": self.config.masked_key,
            "ai_enabled": self.config.ai_enabled,
            "last_error": self.last_error,
            "last_tick_at": self.last_tick_at,
            "tick_count": self.tick_count,
            "api_stats": self.client.stats(),
        }

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.step_once()
            except Exception as exc:  # never let the loop die
                self.last_error = str(exc)
                logger.exception("Unhandled error in engine tick: %s", exc)
                self.state.log_action("error", "engine", f"Tick error: {exc}")
            self._stop_event.wait(0.35)

    def force_sync(self) -> None:
        self._next_status_poll = 0.0
        self._next_bookings_poll = 0.0
        self._next_rooms_poll = 0.0
        self._next_events_poll = 0.0

    def step_once(self) -> None:
        if not self.config.is_configured:
            self.last_error = "Missing API KEY or ADDRESS in .env"
            self.connected = False
            return

        with self._tick_lock:
            now = time.monotonic()
            dirty_rooms_hint = False
            had_new_events = False

            # 1. Poll /status periodically
            if now >= self._next_status_poll:
                try:
                    st = self.client.get_status()
                    self._next_status_poll = now + self.config.status_poll_sec
                    self.state.update_status(st)
                    self.connected = True
                    self.last_error = ""
                except HotelAPIError as exc:
                    self.connected = False
                    if exc.status_code == 409:
                        # No day running yet: poll /status gently until the day starts
                        self._next_status_poll = now + 2.0
                        self.last_error = "No hotel day running yet — waiting for you to start a day on the interview page"
                    else:
                        self._next_status_poll = now + 3.0
                        self.last_error = str(exc)
                        logger.warning("Status poll failed: %s", exc)
                    return

            if not self.connected:
                return

            # 2. Poll /bookings (hourly refreshed report, plus initial bootstrap)
            if now >= self._next_bookings_poll or self.state.last_bookings_sync == 0.0:
                self._next_bookings_poll = now + self.config.bookings_poll_sec
                try:
                    bk = self.client.get_bookings()
                    self.state.sync_bookings(bk)
                    self.connected = True
                except HotelAPIError as exc:
                    self.last_error = str(exc)
                    logger.warning("Bookings poll failed: %s", exc)

            # 3. Poll /rooms (real-time occupancy/clean/cleaner_inside)
            if now >= self._next_rooms_poll or self.state.last_rooms_sync == 0.0:
                self._next_rooms_poll = now + self.config.rooms_poll_sec
                try:
                    rm = self.client.get_rooms()
                    self.state.sync_rooms(rm)
                    self.client.room_id_is_int = self.state.room_id_is_int
                    self.connected = True
                except HotelAPIError as exc:
                    self.last_error = str(exc)
                    logger.warning("Rooms poll failed: %s", exc)

            # 4. Drain /events?after=cursor (up to 50 per page)
            if now >= self._next_events_poll or self.state.last_events_sync == 0.0:
                self._next_events_poll = now + self.config.events_poll_sec
                pages = 0
                while pages < 6:
                    pages += 1
                    try:
                        ev_resp = self.client.get_events(after=self.state.last_event_id)
                    except HotelAPIError as exc:
                        self.last_error = str(exc)
                        logger.warning("Events poll failed: %s", exc)
                        break

                    events = ev_resp.get("events") or []
                    if not isinstance(events, list):
                        events = []

                    # Detect if backend reset event IDs (new day!)
                    next_val = ev_resp.get("next")
                    if not events and isinstance(next_val, int) and next_val < self.state.last_event_id and self.state.last_event_id > 0:
                        logger.warning("Event cursor reset detected (next=%s < local=%s). Resetting state!", next_val, self.state.last_event_id)
                        self.state.reset(reason="event cursor reset")
                        self.force_sync()
                        break

                    prev_notices = len(self.state.notices)
                    for ev in events:
                        self.state.apply_event(ev)
                        etype = str(ev.get("type") or "")
                        if etype in ("guest.checked_out", "cleaning.finished", "repair.finished", "guest.arrived"):
                            dirty_rooms_hint = True
                        had_new_events = True

                    if len(self.state.notices) > prev_notices:
                        newest = self.state.notices[0]
                        print("\n" + "=" * 72)
                        print(f"!!! HOTEL NOTICE RECEIVED AT {newest.get('received_at')} (DEADLINE: {newest.get('deadline') or 'CHECK TEXT'}) !!!")
                        print(newest.get("text", ""))
                        print("=" * 72 + "\n", flush=True)

                    if isinstance(next_val, int) and next_val > self.state.last_event_id:
                        self.state.last_event_id = next_val

                    if len(events) < 50:
                        break

                if dirty_rooms_hint:
                    try:
                        rm = self.client.get_rooms()
                        self.state.sync_rooms(rm)
                        self.client.room_id_is_int = self.state.room_id_is_int
                    except HotelAPIError as exc:
                        logger.warning("Post-event room refresh failed: %s", exc)

            self.state.reconcile_staff_timeouts(
                cleaning_dur=self.config.cleaning_duration_min,
                repair_dur=self.config.repair_duration_min,
            )

            # 5. Autonomous decision & execution phase (only when day is not finished)
            if self.state.auto_pilot and not self.state.day_finished:
                # Urgent safety/guest replies FIRST (30-min safety SLA!)
                if self.state.auto_reply:
                    self._process_messages()

                # Assign rooms to waiting/evacuated/imminent arrivals
                if self.state.auto_assign:
                    self._process_assignments()

                # Re-check any repair messages that were waiting for room assignment
                if self.state.auto_repair:
                    self._process_repairs()

                # Dispatch available cleaners (max 2, never into occupied room!)
                if self.state.auto_clean:
                    self._process_cleanings()

            self.tick_count += 1
            self.last_tick_at = time.time()

            # Save state periodically or after new events
            if had_new_events or (time.monotonic() - self._last_save_at) > 5.0:
                self.state.save()
                self._last_save_at = time.monotonic()

    # ------------------------------------------------------------------
    # Autonomous Sub-Processors
    # ------------------------------------------------------------------

    def _process_messages(self) -> None:
        pending = [
            m
            for m in self.state.messages.values()
            if not m.get("replied") and m["message_id"] not in self.state.replied_message_ids
        ]
        if not pending:
            return

        # Analyze all pending first so safety messages jump straight to the front!
        analyzed_list = []
        for m in pending:
            bid = m.get("booking_id", "")
            booking = self.state.bookings.get(bid)
            room = self.state.booking_room(bid)
            if self.config.ai_enabled:
                analysis = analyze_message_with_ai(
                    m.get("text", ""),
                    booking=booking,
                    room=room,
                    gemini_key=self.config.gemini_api_key,
                    openai_key=self.config.openai_api_key,
                )
            else:
                analysis = analyze_message(m.get("text", ""), booking=booking, room=room)
            analyzed_list.append((m, analysis, bid, room))

        # Safety FIRST, then oldest received_at
        analyzed_list.sort(
            key=lambda item: (
                0 if item[1].get("urgent_reply") else 1,
                parse_hotel_time(item[0].get("received_at")) or 0,
            )
        )

        for m, analysis, bid, room in analyzed_list:
            mid = m["message_id"]
            # Queue repair if needed (even before/alongside reply)
            if analysis.get("needs_repair"):
                target_room = analysis.get("repair_room") or room
                if target_room:
                    added = self.state.enqueue_repair(
                        room_id=target_room,
                        priority=int(analysis.get("repair_priority", 3)),
                        reason=m.get("text", "")[:120],
                        message_id=mid,
                        booking_id=bid,
                    )
                    if added:
                        self.state.log_action(
                            "info",
                            "repair",
                            f"Queued repair for room {target_room} (priority {analysis.get('repair_priority')}) from {mid}",
                        )
                else:
                    # Save note so we retry once guest gets a room
                    m["repair_pending_room"] = True
                    m["repair_priority"] = int(analysis.get("repair_priority", 3))

            try:
                self.client.reply_message(
                    message_id=mid,
                    text=analysis["reply_text"],
                    topics=analysis["topics"],
                    escalate=analysis["escalate"],
                )
                self.state.record_reply(mid, analysis)
                level = "warning" if analysis.get("escalate") else "info"
                self.state.log_action(
                    level,
                    "reply",
                    f"Replied to {mid} [{','.join(analysis['topics'])}] escalate={analysis['escalate']}",
                    details={"text": analysis["reply_text"], "booking_id": bid},
                )
            except HotelAPIError as exc:
                m["error"] = str(exc)
                # If API confirms already replied, record so we stop retrying
                if exc.status_code in (400, 409) and "already" in str(exc).lower():
                    self.state.replied_message_ids.add(mid)
                    m["replied"] = True
                    m["error"] = "already replied"
                logger.warning("Failed to reply to %s: %s", mid, exc)
                self.state.log_action("error", "reply", f"Reply failed for {mid}: {exc}")

    def _process_assignments(self) -> None:
        actions = compute_assignment_actions(self.state, preassign_window_min=self.config.preassign_window_min)
        for act in actions:
            bid = act["booking_id"]
            room = act["room"]
            old_room = act.get("old_room", "")
            reason = act.get("reason", "")

            # Safety guard: ensure room isn't blocked or occupied by someone else
            rec = self.state.rooms.get(room)
            if not rec or rec.get("blocked") or not rec.get("clean"):
                continue
            if rec.get("occupied_by") and rec["occupied_by"] != bid:
                continue

            try:
                self.client.assign_room(bid, room)
                self.state.record_assignment(bid, room, moved_from=old_room)
                move_note = f" (moved from {old_room})" if old_room and old_room != room else ""
                self.state.log_action("info", "assign", f"Assigned {bid} → room {room}{move_note} [{reason}]")
            except HotelAPIError as exc:
                logger.warning("Assign failed %s -> %s: %s", bid, room, exc)
                self.state.log_action("error", "assign", f"Assign failed {bid} → {room}: {exc}")

    def _process_cleanings(self) -> None:
        rooms_to_clean = compute_cleaning_actions(self.state, deadline_min=self.config.cleaning_deadline_min)
        for rid in rooms_to_clean:
            rec = self.state.rooms.get(rid)
            if not rec or rec.get("occupied_by") or rec.get("clean") or rec.get("cleaner_inside") or rec.get("blocked") or rec.get("no_clean"):
                continue
            try:
                self.client.clean_room(rid)
                self.state.record_cleaning_started(rid)
                self.state.log_action("info", "cleaning", f"Dispatched cleaner to room {rid}")
            except HotelAPIError as exc:
                logger.warning("Clean dispatch failed for %s: %s", rid, exc)
                self.state.log_action("error", "cleaning", f"Clean failed for {rid}: {exc}")

    def _process_repairs(self) -> None:
        # Attach any pending repair messages whose booking now has a room
        for m in self.state.messages.values():
            if m.get("repair_pending_room"):
                rid = self.state.booking_room(m.get("booking_id", ""))
                if rid:
                    self.state.enqueue_repair(
                        room_id=rid,
                        priority=int(m.get("repair_priority", 3)),
                        reason=m.get("text", "")[:120],
                        message_id=m["message_id"],
                        booking_id=m.get("booking_id", ""),
                    )
                    m["repair_pending_room"] = False

        job = compute_repair_action(self.state)
        if not job:
            return
        rid = job["room"]
        try:
            self.client.repair_room(rid)
            self.state.record_repair_started(rid, message_id=job.get("message_id", ""), reason=job.get("reason", ""))
            self.state.log_action("info", "repair", f"Dispatched repair person to room {rid} ({job.get('reason', '')[:80]})")
        except HotelAPIError as exc:
            logger.warning("Repair dispatch failed for %s: %s", rid, exc)
            self.state.log_action("error", "repair", f"Repair failed for {rid}: {exc}")

    # ------------------------------------------------------------------
    # Notice Quick-Action Helpers (called from dashboard UI)
    # ------------------------------------------------------------------

    def apply_notice_plan(self, notice_id: str) -> Dict[str, Any]:
        target = None
        for n in self.state.notices:
            if n.get("id") == notice_id:
                target = n
                break
        if not target:
            raise ValueError("Notice not found")

        results: List[str] = []

        # 1. Block affected floors / rooms
        affected_rooms: set[str] = set(target.get("affected_rooms") or [])
        for fl in target.get("affected_floors") or []:
            blocked = self.state.block_floor(int(fl), reason=f"Notice: {target.get('text', '')[:60]}")
            affected_rooms.update(blocked)
            results.append(f"Blocked floor {fl} ({', '.join(blocked)})")
        for rm in target.get("affected_rooms") or []:
            self.state.block_room(rm, reason=f"Notice: {target.get('text', '')[:60]}")
            results.append(f"Blocked room {rm}")

        # 2. Adjust cleaner / repair limits if suggested
        if target.get("suggested_max_cleaners") is not None:
            mc = int(target["suggested_max_cleaners"])
            self.state.max_cleaners = mc
            results.append(f"Set max cleaners to {mc}")
        if target.get("suggested_repair_paused") is True:
            self.state.repair_paused = True
            results.append("Paused automatic repairs")

        # 3. Evacuate staying guests / reassign blocked rooms
        if affected_rooms:
            for bid, b in list(self.state.bookings.items()):
                cur = b.get("room")
                status = str(b.get("status") or "").lower()
                if cur in affected_rooms and status not in ("cancelled", "checked_out", "left", "no_show"):
                    new_room = choose_best_room(self.state, bid, allow_dirty=False)
                    if new_room and new_room != cur:
                        try:
                            self.client.assign_room(bid, new_room)
                            self.state.record_assignment(bid, new_room, moved_from=cur)
                            results.append(f"Moved {bid} ({b.get('guest', '?')}): {cur} → {new_room}")
                        except HotelAPIError as exc:
                            results.append(f"FAILED moving {bid} from {cur}: {exc}")
                    else:
                        results.append(f"NO CLEAN FREE ROOM for {bid} currently in {cur} — priority clean needed!")

        target["acknowledged"] = True
        self.state.log_action("info", "notice", f"Applied plan for {notice_id}: {'; '.join(results)}")
        self.state.save()
        return {"ok": True, "results": results}

    def evacuate_rooms(self, rooms: List[str], reason: str = "Manual evacuation") -> Dict[str, Any]:
        results: List[str] = []
        rset = {str(r).strip() for r in rooms if str(r).strip()}
        for r in sorted(rset):
            self.state.block_room(r, reason=reason)
        for bid, b in list(self.state.bookings.items()):
            cur = b.get("room")
            status = str(b.get("status") or "").lower()
            if cur in rset and status not in ("cancelled", "checked_out", "left", "no_show"):
                new_room = choose_best_room(self.state, bid, allow_dirty=False)
                if new_room and new_room != cur:
                    self.client.assign_room(bid, new_room)
                    self.state.record_assignment(bid, new_room, moved_from=cur)
                    results.append(f"Moved {bid}: {cur} → {new_room}")
                else:
                    results.append(f"No clean free room available for {bid} (in {cur})")
        self.state.save()
        return {"ok": True, "blocked": sorted(rset), "results": results}

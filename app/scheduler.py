from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Set, Tuple

from .models import (
    can_fit_room_type,
    elapsed_minutes,
    floor_from_number,
    parse_hotel_time,
    position_from_number,
    room_type_rank,
)
from .state import HotelState

logger = logging.getLogger(__name__)


def _is_active_unarrived(booking: Dict[str, Any]) -> bool:
    status = str(booking.get("status") or "").lower()
    if status in ("cancelled", "checked_out", "left", "no_show", "departed", "checked_in", "staying", "in_house", "arrived", "waiting"):
        return False
    return True


def _is_staying(booking: Dict[str, Any]) -> bool:
    status = str(booking.get("status") or "").lower()
    return status in ("checked_in", "staying", "in_house")


def _is_waiting_arrival(booking: Dict[str, Any]) -> bool:
    status = str(booking.get("status") or "").lower()
    return status in ("arrived", "waiting") or bool(booking.get("waiting_for_room"))


def _resolve_reference_room(
    constraints: Dict[str, Any],
    state: HotelState,
) -> Optional[str]:
    if constraints.get("near_room"):
        return str(constraints["near_room"])
    if constraints.get("near_booking_id"):
        ref_id = str(constraints["near_booking_id"]).lower()
        for bid, b in state.bookings.items():
            if bid.lower() == ref_id:
                return b.get("room") or state.planned_assignments.get(bid)
    if constraints.get("near_guest"):
        needle = str(constraints["near_guest"]).lower()
        for bid, b in state.bookings.items():
            gname = str(b.get("guest") or "").lower()
            if needle in gname or (needle.split()[0] in gname.split() and len(needle.split()[0]) >= 3):
                if b.get("room") or state.planned_assignments.get(bid):
                    return b.get("room") or state.planned_assignments.get(bid)
    return None


def room_satisfies_hard(room: Dict[str, Any], constraints: Dict[str, Any], allow_dirty: bool = False) -> Tuple[bool, str]:
    """Check mandatory suitability requirements."""
    if room.get("blocked"):
        return False, "blocked"
    if not allow_dirty and not room.get("clean"):
        return False, "dirty"
    if not allow_dirty and room.get("cleaner_inside"):
        return False, "cleaner_inside"

    min_type = constraints.get("min_room_type") or "single"
    if not can_fit_room_type(min_type, room.get("type")):
        return False, f"too_small({room.get('type')}<{min_type})"

    floor = int(room.get("floor") or floor_from_number(room["room"]))
    if constraints.get("require_step_free") and floor != 1:
        return False, "needs_floor_1"

    return True, "ok"


def score_room_for_booking(
    room: Dict[str, Any],
    booking: Dict[str, Any],
    constraints: Dict[str, Any],
    state: HotelState,
    ref_room: Optional[str] = None,
) -> float:
    """Lower score = better match for this booking."""
    score = 0.0
    rid = room["room"]
    floor = int(room.get("floor") or floor_from_number(rid))
    pos = int(room.get("position") or position_from_number(rid))
    rtype = str(room.get("type") or "single").lower()
    booked_type = str(booking.get("room_type") or "single").lower()
    min_type = constraints.get("min_room_type") or booked_type

    # 1. Exact room size conservation (prefer exact match over wasting family rooms!)
    target_type = constraints.get("preferred_room_type") or min_type
    size_diff = room_type_rank(rtype) - room_type_rank(target_type)
    if size_diff < 0:
        score += 40.0 * abs(size_diff)
    else:
        score += 18.0 * size_diff

    # 2. Conserve Floor 1 for step_free guests!
    if not constraints.get("require_step_free"):
        if floor == 1 and 1 not in constraints.get("preferred_floors", []):
            score += 35.0

    # 3. Avoid floors explicitly disliked in comment
    if floor in constraints.get("avoid_floors", []):
        score += 120.0

    # 4. Avoid rooms explicitly disliked in comment
    if rid in constraints.get("avoid_rooms", []):
        score += 200.0

    # 5. Explicitly requested room
    if rid in constraints.get("preferred_rooms", []):
        score -= 80.0

    # 6. Preferred floors from comment
    pref_floors = constraints.get("preferred_floors", [])
    if pref_floors:
        if floor in pref_floors:
            score -= 50.0
        else:
            min_dist = min(abs(floor - pf) for pf in pref_floors)
            score += 45.0 + min_dist * 10.0

    # 7. High/low floor preferences
    if constraints.get("prefer_high_floor"):
        score -= floor * 8.0
    if constraints.get("prefer_low_floor"):
        score += floor * 8.0

    # 8. Quiet / away from lift & lobby
    if constraints.get("prefer_quiet") or constraints.get("prefer_away_from_lift"):
        # Higher floors quieter (unless step_free forces floor 1)
        if not constraints.get("require_step_free"):
            score -= floor * 9.0
            if floor == 1:
                score += 25.0
        # End of corridor (X03, X04, X05) quieter than X01 (lift/stairs)
        if pos == 1:
            score += 28.0
        elif pos == 2:
            score += 10.0
        else:
            score -= pos * 3.0

    # 9. Near lift / entrance preference
    if constraints.get("prefer_near_lift"):
        score += pos * 7.0
        score += floor * 3.0

    # 10. Travelling with / near another room, booking, or guest
    if ref_room:
        rf = floor_from_number(ref_room)
        rp = position_from_number(ref_room)
        if floor == rf:
            score -= 60.0
            score += abs(pos - rp) * 6.0
        else:
            score += 55.0 + abs(floor - rf) * 10.0

    # 11. Avoid assigning a room currently undergoing repair unless no other choice
    if rid in state.repair_in_flight:
        score += 30.0

    # 12. Deterministic tie-breaker: prefer higher floor, slightly higher room number
    score -= floor * 0.1
    score += pos * 0.01
    return score


def _rooms_taken_by_others(state: HotelState, exclude_booking_id: str = "") -> Set[str]:
    """Rooms currently occupied or already confirmed-assigned to another active booking."""
    taken: Set[str] = set()
    for rid, rec in state.rooms.items():
        occ = rec.get("occupied_by")
        if occ and occ != exclude_booking_id:
            taken.add(rid)
    for bid, b in state.bookings.items():
        if bid == exclude_booking_id:
            continue
        status = str(b.get("status") or "").lower()
        if status in ("cancelled", "checked_out", "left", "no_show", "departed"):
            continue
        rm = b.get("room") or state.confirmed_assignments.get(bid)
        if rm:
            taken.add(str(rm))
    return taken


def choose_best_room(
    state: HotelState,
    booking_id: str,
    allow_dirty: bool = False,
    extra_excluded: Optional[Set[str]] = None,
) -> Optional[str]:
    """Pick the best suitable, free (and optionally clean) room for a booking."""
    booking = state.bookings.get(booking_id)
    if not booking:
        return None
    constraints = state.booking_constraints.get(booking_id) or {}
    taken = _rooms_taken_by_others(state, exclude_booking_id=booking_id)
    if extra_excluded:
        taken |= extra_excluded

    ref_room = _resolve_reference_room(constraints, state)

    candidates: List[Tuple[float, str]] = []
    for rid, room in state.rooms.items():
        if rid in taken:
            continue
        ok, _ = room_satisfies_hard(room, constraints, allow_dirty=allow_dirty)
        if not ok:
            continue
        s = score_room_for_booking(room, booking, constraints, state, ref_room=ref_room)
        candidates.append((s, rid))

    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]


def compute_assignment_actions(state: HotelState, preassign_window_min: int = 20) -> List[Dict[str, Any]]:
    """Compute POST /assign actions needed RIGHT NOW.

    Priorities:
    1. Arrived/waiting guests without a valid clean free room -> assign IMMEDIATELY!
    2. Staying guests whose assigned room became BLOCKED -> evacuate immediately to valid clean free room!
    3. Imminent arrivals (within preassign_window_min) without a valid clean free room -> pre-assign!
    4. Do NOT move staying guests unless their room is blocked or critically invalid.
    """
    actions: List[Dict[str, Any]] = []
    reserved_now: Set[str] = set()
    now_m = parse_hotel_time(state.hotel_time)

    # Sort priority: waiting/arrived first, then blocked staying guests, then imminent arrivals
    # Within each group, step_free and family bookings get first pick (most constrained first!)
    def _constraint_weight(bid: str) -> int:
        b = state.bookings.get(bid, {})
        c = state.booking_constraints.get(bid, {})
        w = 0
        if c.get("require_step_free") or b.get("step_free"):
            w += 100
        w += room_type_rank(c.get("min_room_type") or b.get("room_type")) * 20
        if c.get("avoid_floors") or c.get("preferred_floors") or c.get("near_guest") or c.get("near_room"):
            w += 15
        if c.get("prefer_quiet"):
            w += 5
        return -w

    # Group 1: Waiting arrivals
    waiting_ids = [bid for bid, b in state.bookings.items() if _is_waiting_arrival(b)]
    waiting_ids.sort(key=lambda bid: (parse_hotel_time(state.bookings[bid].get("arrived_at")) or 0, _constraint_weight(bid)))

    for bid in waiting_ids:
        b = state.bookings[bid]
        c = state.booking_constraints.get(bid, {})
        cur = str(b.get("room") or "")
        # Check if current room is already assigned, free (or occupied by this booking), clean, and valid!
        if cur and cur in state.rooms:
            rec = state.rooms[cur]
            ok, _ = room_satisfies_hard(rec, c, allow_dirty=False)
            occ = rec.get("occupied_by")
            if ok and (not occ or occ == bid) and cur not in reserved_now:
                # Check soft comment violation: if guest hasn't actually been checked in or room violates comment strongly,
                # see if a much better room is available
                best = choose_best_room(state, bid, allow_dirty=False, extra_excluded=reserved_now)
                if best and best != cur:
                    ref_room = _resolve_reference_room(c, state)
                    cur_score = score_room_for_booking(rec, b, c, state, ref_room)
                    best_score = score_room_for_booking(state.rooms[best], b, c, state, ref_room)
                    # Only switch before settling if significantly better (e.g. comment satisfaction)
                    if best_score + 25.0 < cur_score:
                        actions.append({"booking_id": bid, "room": best, "old_room": cur, "reason": "better comment match on arrival"})
                        reserved_now.add(best)
                        continue
                # Already good — confirm check-in
                b["waiting_for_room"] = False
                b["status"] = "checked_in"
                reserved_now.add(cur)
                continue

        # Needs assignment NOW
        chosen = choose_best_room(state, bid, allow_dirty=False, extra_excluded=reserved_now)
        if chosen:
            actions.append({"booking_id": bid, "room": chosen, "old_room": cur, "reason": "arrived guest needs room"})
            reserved_now.add(chosen)
        else:
            # No clean room free right now — note it so cleaning dispatcher prioritizes a suitable dirty room!
            dirty_cand = choose_best_room(state, bid, allow_dirty=True, extra_excluded=reserved_now)
            if dirty_cand:
                state.planned_assignments[bid] = dirty_cand

    # Group 2: Staying guests in BLOCKED rooms (e.g. notice evacuation)
    staying_blocked = [
        bid
        for bid, b in state.bookings.items()
        if _is_staying(b) and b.get("room") and b["room"] in state.blocked_rooms
    ]
    staying_blocked.sort(key=_constraint_weight)
    for bid in staying_blocked:
        cur = state.bookings[bid]["room"]
        chosen = choose_best_room(state, bid, allow_dirty=False, extra_excluded=reserved_now)
        if chosen and chosen != cur:
            actions.append({"booking_id": bid, "room": chosen, "old_room": cur, "reason": f"evacuate blocked room {cur}"})
            reserved_now.add(chosen)

    # Group 3: Imminent unarrived bookings (within preassign_window_min)
    upcoming_ids = [bid for bid, b in state.bookings.items() if _is_active_unarrived(b)]
    upcoming_ids.sort(key=lambda bid: (parse_hotel_time(state.bookings[bid].get("arrival_time")) or 9999, _constraint_weight(bid)))

    for bid in upcoming_ids:
        b = state.bookings[bid]
        c = state.booking_constraints.get(bid, {})
        arr_m = parse_hotel_time(b.get("arrival_time"))
        # Early check-in comment expands pre-assign window slightly
        window = preassign_window_min + (30 if c.get("early_checkin") else 0)
        is_imminent = (arr_m is not None and now_m is not None and -10 <= (arr_m - now_m) <= window)
        cur = str(b.get("room") or "")

        # Validate existing assigned room if one exists
        if cur and cur in state.rooms:
            rec = state.rooms[cur]
            ok, reason = room_satisfies_hard(rec, c, allow_dirty=False)
            occ = rec.get("occupied_by")
            # Reassign existing pre-assignment if room is blocked, violates hard rule, or occupied by someone else close to arrival
            if (not ok and (reason in ("blocked", "needs_floor_1") or reason.startswith("too_small") or is_imminent)) or (occ and occ != bid):
                chosen = choose_best_room(state, bid, allow_dirty=False, extra_excluded=reserved_now)
                if chosen and chosen != cur:
                    actions.append({"booking_id": bid, "room": chosen, "old_room": cur, "reason": f"fix invalid room ({reason})"})
                    reserved_now.add(chosen)
                    continue
            # Also check if an existing unarrived room strongly violates a comment preference
            if is_imminent and ok and not occ:
                best = choose_best_room(state, bid, allow_dirty=False, extra_excluded=reserved_now)
                if best and best != cur:
                    ref_room = _resolve_reference_room(c, state)
                    if score_room_for_booking(state.rooms[best], b, c, state, ref_room) + 30.0 < score_room_for_booking(rec, b, c, state, ref_room):
                        actions.append({"booking_id": bid, "room": best, "old_room": cur, "reason": "match guest comment before arrival"})
                        reserved_now.add(best)
                        continue
            reserved_now.add(cur)
            continue

        # No room assigned yet: pre-assign if imminent!
        if is_imminent:
            chosen = choose_best_room(state, bid, allow_dirty=False, extra_excluded=reserved_now)
            if chosen:
                actions.append({"booking_id": bid, "room": chosen, "old_room": "", "reason": f"pre-assign for {b.get('arrival_time')} arrival"})
                reserved_now.add(chosen)
            else:
                dirty_cand = choose_best_room(state, bid, allow_dirty=True, extra_excluded=reserved_now)
                if dirty_cand:
                    state.planned_assignments[bid] = dirty_cand

    return actions


def compute_cleaning_actions(state: HotelState, deadline_min: int = 240) -> List[str]:
    """Return ordered list of dirty rooms to dispatch cleaners to right now.

    Hard safety invariants:
    - NEVER send a cleaner into an occupied room!
    - NEVER send a cleaner into a clean room or one with cleaner_inside=True!
    - Respect max_cleaners (default 2) and blocked/no_clean rooms!
    """
    active = state.get_active_cleaner_count()
    available_slots = max(0, state.max_cleaners - active)
    if available_slots <= 0:
        return []

    now_m = parse_hotel_time(state.hotel_time)

    # Identify rooms urgently needed by waiting or imminent arrivals with no clean room
    urgent_rooms: Set[str] = set()
    needed_floor1 = False
    needed_family = False
    for bid, b in state.bookings.items():
        if _is_waiting_arrival(b):
            c = state.booking_constraints.get(bid, {})
            if not choose_best_room(state, bid, allow_dirty=False):
                planned = state.planned_assignments.get(bid)
                if planned:
                    urgent_rooms.add(planned)
                if c.get("require_step_free") or b.get("step_free"):
                    needed_floor1 = True
                if (c.get("min_room_type") or b.get("room_type")) == "family":
                    needed_family = True
        elif _is_active_unarrived(b):
            arr_m = parse_hotel_time(b.get("arrival_time"))
            if arr_m is not None and now_m is not None and -10 <= (arr_m - now_m) <= 60:
                if not b.get("room") and not choose_best_room(state, bid, allow_dirty=False):
                    planned = state.planned_assignments.get(bid)
                    if planned:
                        urgent_rooms.add(planned)

    # Count clean free supply by type/floor for smart tie-breaking
    clean_floor1 = sum(1 for r in state.rooms.values() if r["floor"] == 1 and r["clean"] and not r.get("occupied_by") and not r.get("blocked"))
    clean_family = sum(1 for r in state.rooms.values() if r["type"] == "family" and r["clean"] and not r.get("occupied_by") and not r.get("blocked"))

    candidates: List[Tuple[Tuple[int, int, int, str], str]] = []
    for rid, rec in state.rooms.items():
        # Hard safety checks!
        if rec.get("clean"):
            continue
        if rec.get("occupied_by"):
            continue
        if rec.get("cleaner_inside") or rid in state.cleaning_in_flight:
            continue
        if rec.get("blocked") or rec.get("no_clean"):
            continue
        # Also double-check no checked_in booking points to this room
        if any(_is_staying(b) and b.get("room") == rid for b in state.bookings.values()):
            continue

        dirty_age = elapsed_minutes(rec.get("dirty_since"), state.hotel_time)
        dirty_age_val = dirty_age if dirty_age is not None else 0

        # Priority tier (smaller = more urgent):
        # 0 = waiting/imminent guest has NO clean room
        # 1 = approaching 4-hour cleaning deadline (>= 150 min dirty)
        # 2 = scarce supply (last floor 1 or family room)
        # 3 = normal FIFO (oldest dirty first)
        if rid in urgent_rooms:
            tier = 0
        elif needed_floor1 and rec.get("floor") == 1:
            tier = 0
        elif needed_family and rec.get("type") == "family":
            tier = 0
        elif dirty_age_val >= deadline_min - 90:
            tier = 1
        elif (rec.get("floor") == 1 and clean_floor1 == 0) or (rec.get("type") == "family" and clean_family == 0):
            tier = 2
        else:
            tier = 3

        sort_key = (tier, -dirty_age_val, -room_type_rank(rec.get("type")), rid)
        candidates.append((sort_key, rid))

    candidates.sort(key=lambda x: x[0])
    return [rid for _, rid in candidates[:available_slots]]


def compute_repair_action(state: HotelState) -> Optional[Dict[str, Any]]:
    """Return the single highest-priority repair job if the repair person is free."""
    if state.repair_paused:
        return None
    if state.get_active_repair_count() >= state.repair_workers:
        return None
    if not state.repair_queue:
        return None

    # Sort by urgency (safety=1, critical=2, normal=3), then oldest request time first
    jobs = sorted(
        state.repair_queue,
        key=lambda j: (
            int(j.get("priority", 3)),
            parse_hotel_time(j.get("requested_at")) or 0,
        ),
    )
    for job in jobs:
        rid = job.get("room")
        if not rid or rid not in state.rooms:
            continue
        if rid in state.repair_in_flight:
            continue
        return job
    return None

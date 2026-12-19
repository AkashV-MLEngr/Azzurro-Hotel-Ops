from __future__ import annotations

from typing import Dict, List, Optional, Tuple

ROOM_TYPE_RANK: Dict[str, int] = {
    "single": 1,
    "double": 2,
    "family": 3,
}

RANK_TO_ROOM_TYPE: Dict[int, str] = {v: k for k, v in ROOM_TYPE_RANK.items()}

VALID_TOPICS: Tuple[str, ...] = (
    "room_problem",
    "noise",
    "late_arrival",
    "early_checkin",
    "refund",
    "lost_property",
    "safety",
    "question",
)

HOTEL_START_MINUTES = 6 * 60   # 06:00
HOTEL_END_MINUTES = 22 * 60    # 22:00


def room_type_from_number(room: str | int) -> str:
    """Infer room type from room number: ends in 1/2=single, 3/4=double, 5=family."""
    s = str(room).strip()
    if not s:
        return "single"
    last = s[-1]
    if last in ("1", "2"):
        return "single"
    if last in ("3", "4"):
        return "double"
    if last == "5":
        return "family"
    return "single"


def floor_from_number(room: str | int) -> int:
    s = str(room).strip()
    try:
        n = int(s)
        return n // 100
    except ValueError:
        return 1


def position_from_number(room: str | int) -> int:
    s = str(room).strip()
    try:
        return int(s) % 100
    except ValueError:
        return 1


def all_default_rooms() -> List[str]:
    return [f"{floor}0{pos}" for floor in range(1, 5) for pos in range(1, 6)]


def room_type_rank(room_type: str | None) -> int:
    return ROOM_TYPE_RANK.get((room_type or "single").strip().lower(), 1)


def can_fit_room_type(booked_type: str | None, candidate_type: str | None) -> bool:
    """Guests may receive a bigger room than booked, never smaller."""
    return room_type_rank(candidate_type) >= room_type_rank(booked_type)


def parse_hotel_time(value: str | None) -> Optional[int]:
    """Parse 'HH:MM' (or ISO timestamp containing 'HH:MM') into minutes since 00:00."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    # Handle full ISO datetime like '2026-12-19T08:30:00Z' or '08:30'
    if "T" in text:
        text = text.split("T", 1)[1]
    if " " in text and ":" in text:
        parts = [p for p in text.split(" ") if ":" in p]
        if parts:
            text = parts[-1]
    text = text.replace("Z", "").split("+", 1)[0]
    parts = text.split(":")
    if len(parts) < 2:
        return None
    try:
        hh = int(parts[0])
        mm = int(parts[1])
        if 0 <= hh <= 30 and 0 <= mm <= 59:
            return hh * 60 + mm
    except ValueError:
        return None
    return None


def format_hotel_time(minutes: int | None) -> str:
    if minutes is None:
        return "--:--"
    hh = (minutes // 60) % 24
    mm = minutes % 60
    return f"{hh:02d}:{mm:02d}"


def normalize_room_id(room: str | int | None) -> str:
    if room is None:
        return ""
    return str(room).strip()


def elapsed_minutes(start_time: str | None, current_time: str | None) -> Optional[int]:
    s = parse_hotel_time(start_time)
    c = parse_hotel_time(current_time)
    if s is None or c is None:
        return None
    diff = c - s
    if diff < -720:  # crossed midnight
        diff += 1440
    return diff

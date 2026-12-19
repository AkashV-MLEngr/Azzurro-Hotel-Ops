from __future__ import annotations

from flask import Blueprint, current_app, jsonify, render_template, request

from .api_client import HotelAPIError
from .models import VALID_TOPICS

bp = Blueprint("hotel", __name__)


def _deps():
    return current_app.config["HOTEL_ENGINE"], current_app.config["HOTEL_STATE"], current_app.config["HOTEL_CLIENT"]


@bp.get("/")
def index():
    return render_template("index.html", valid_topics=list(VALID_TOPICS))


@bp.get("/api/dashboard")
def dashboard():
    engine, state, _ = _deps()
    snap = state.snapshot()
    snap["engine"] = engine.engine_status()
    return jsonify(snap)


@bp.post("/api/control/toggle")
def toggle_control():
    engine, state, _ = _deps()
    body = request.get_json(silent=True) or {}
    key = body.get("key")
    val = body.get("value")

    if key == "engine_running":
        if bool(val):
            engine.start()
        else:
            engine.stop()
        return jsonify({"ok": True, "engine_running": engine.running})

    if key in ("auto_pilot", "auto_assign", "auto_clean", "auto_repair", "auto_reply", "repair_paused"):
        setattr(state, key, bool(val))
        state.log_action("info", "control", f"Set {key} = {bool(val)}")
        state.save()
        return jsonify({"ok": True, key: getattr(state, key)})

    if key == "max_cleaners":
        try:
            n = max(0, min(4, int(val)))
        except (ValueError, TypeError):
            return jsonify({"ok": False, "error": "Invalid integer"}), 400
        state.max_cleaners = n
        state.log_action("info", "control", f"Set max_cleaners = {n}")
        state.save()
        return jsonify({"ok": True, "max_cleaners": n})

    return jsonify({"ok": False, "error": f"Unknown control key: {key}"}), 400


@bp.post("/api/control/sync")
def force_sync():
    engine, _, _ = _deps()
    engine.force_sync()
    engine.step_once()
    return jsonify({"ok": True})


@bp.post("/api/control/reset")
def reset_state():
    engine, state, _ = _deps()
    state.reset(reason="dashboard reset button")
    engine.force_sync()
    return jsonify({"ok": True})


@bp.post("/api/control/block_room")
def block_room():
    _, state, _ = _deps()
    body = request.get_json(silent=True) or {}
    room = str(body.get("room") or "").strip()
    blocked = bool(body.get("blocked", True))
    reason = str(body.get("reason") or "Manual block").strip()
    if not room:
        return jsonify({"ok": False, "error": "room is required"}), 400
    if blocked:
        state.block_room(room, reason=reason)
    else:
        state.unblock_room(room)
    return jsonify({"ok": True})


@bp.post("/api/control/no_clean")
def no_clean_room():
    _, state, _ = _deps()
    body = request.get_json(silent=True) or {}
    room = str(body.get("room") or "").strip()
    disabled = bool(body.get("no_clean", True))
    if not room:
        return jsonify({"ok": False, "error": "room is required"}), 400
    state.set_no_clean(room, disabled=disabled)
    state.log_action("info", "control", f"Room {room} no_clean={disabled}")
    return jsonify({"ok": True})


@bp.post("/api/control/block_floor")
def block_floor():
    _, state, _ = _deps()
    body = request.get_json(silent=True) or {}
    try:
        floor = int(body.get("floor"))
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "floor must be 1..4"}), 400
    blocked = bool(body.get("blocked", True))
    reason = str(body.get("reason") or f"Floor {floor} closed").strip()
    if blocked:
        rooms = state.block_floor(floor, reason=reason)
    else:
        rooms = state.unblock_floor(floor)
    return jsonify({"ok": True, "rooms": rooms})


@bp.post("/api/control/evacuate_floor")
def evacuate_floor():
    engine, state, _ = _deps()
    body = request.get_json(silent=True) or {}
    try:
        floor = int(body.get("floor"))
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "floor must be 1..4"}), 400
    rooms = [f"{floor}0{p}" for p in range(1, 6)]
    try:
        res = engine.evacuate_rooms(rooms, reason=str(body.get("reason") or f"Evacuated floor {floor}"))
        return jsonify(res)
    except HotelAPIError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502


@bp.post("/api/notices/<notice_id>/apply")
def apply_notice(notice_id: str):
    engine, _, _ = _deps()
    try:
        return jsonify(engine.apply_notice_plan(notice_id))
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404
    except HotelAPIError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502


@bp.post("/api/notices/<notice_id>/resolve")
def resolve_notice(notice_id: str):
    _, state, _ = _deps()
    for n in state.notices:
        if n.get("id") == notice_id:
            n["resolved"] = True
            n["acknowledged"] = True
            state.log_action("info", "notice", f"Marked notice {notice_id} resolved")
            state.save()
            return jsonify({"ok": True})
    return jsonify({"ok": False, "error": "Notice not found"}), 404


# Manual direct API actions (for emergency overrides / notice handling)
@bp.post("/api/manual/assign")
def manual_assign():
    _, state, client = _deps()
    body = request.get_json(silent=True) or {}
    booking_id = str(body.get("booking_id") or "").strip()
    room = str(body.get("room") or "").strip()
    if not booking_id or not room:
        return jsonify({"ok": False, "error": "booking_id and room are required"}), 400
    old_room = state.booking_room(booking_id)
    try:
        resp = client.assign_room(booking_id, room)
        state.record_assignment(booking_id, room, moved_from=old_room)
        state.log_action("info", "manual", f"Manual assign: {booking_id} → room {room} (from {old_room or 'none'})")
        state.save()
        return jsonify({"ok": True, "response": resp})
    except HotelAPIError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502


@bp.post("/api/manual/clean")
def manual_clean():
    _, state, client = _deps()
    body = request.get_json(silent=True) or {}
    room = str(body.get("room") or "").strip()
    if not room:
        return jsonify({"ok": False, "error": "room is required"}), 400
    rec = state.rooms.get(room)
    if rec and rec.get("occupied_by") and not body.get("force"):
        return jsonify({"ok": False, "error": f"Safety block: room {room} is occupied by {rec['occupied_by']}!"}), 409
    try:
        resp = client.clean_room(room)
        state.record_cleaning_started(room)
        state.log_action("info", "manual", f"Manual clean dispatched: room {room}")
        state.save()
        return jsonify({"ok": True, "response": resp})
    except HotelAPIError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502


@bp.post("/api/manual/repair")
def manual_repair():
    _, state, client = _deps()
    body = request.get_json(silent=True) or {}
    room = str(body.get("room") or "").strip()
    if not room:
        return jsonify({"ok": False, "error": "room is required"}), 400
    try:
        resp = client.repair_room(room)
        state.record_repair_started(room, reason="manual repair")
        state.log_action("info", "manual", f"Manual repair dispatched: room {room}")
        state.save()
        return jsonify({"ok": True, "response": resp})
    except HotelAPIError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502


@bp.post("/api/manual/reply")
def manual_reply():
    _, state, client = _deps()
    body = request.get_json(silent=True) or {}
    message_id = str(body.get("message_id") or "").strip()
    text = str(body.get("text") or "").strip()
    topics = [t for t in (body.get("topics") or []) if t in VALID_TOPICS]
    escalate = bool(body.get("escalate", False))
    if not message_id or not text:
        return jsonify({"ok": False, "error": "message_id and text are required"}), 400
    if not topics:
        topics = ["question"]
    try:
        resp = client.reply_message(message_id, text, topics, escalate)
        state.record_reply(
            message_id,
            {"reply_text": text, "topics": topics, "escalate": escalate, "source": "manual"},
        )
        state.log_action("info", "manual", f"Manual reply sent to {message_id} [{','.join(topics)}] escalate={escalate}")
        state.save()
        return jsonify({"ok": True, "response": resp})
    except HotelAPIError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502


@bp.post("/api/manual/raw")
def manual_raw():
    """Escape-hatch raw API caller for unexpected notices."""
    _, state, client = _deps()
    body = request.get_json(silent=True) or {}
    method = str(body.get("method") or "GET").upper()
    path = str(body.get("path") or "/status").strip()
    payload = body.get("body")
    if method not in ("GET", "POST"):
        return jsonify({"ok": False, "error": "Only GET and POST supported"}), 400
    try:
        resp = client.request(method, path, json_body=payload if isinstance(payload, dict) else None, retry_on_server_error=False)
        state.log_action("info", "manual_raw", f"{method} {path} succeeded")
        return jsonify({"ok": True, "response": resp})
    except HotelAPIError as exc:
        return jsonify({"ok": False, "error": str(exc), "status_code": exc.status_code, "body": exc.body}), 502

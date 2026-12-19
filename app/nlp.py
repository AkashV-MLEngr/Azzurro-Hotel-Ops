from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

from .models import VALID_TOPICS, room_type_rank

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_FLOOR_WORD_MAP = {
    "ground": 1,
    "first": 1,
    "1st": 1,
    "one": 1,
    "second": 2,
    "2nd": 2,
    "two": 2,
    "third": 3,
    "3rd": 3,
    "three": 3,
    "fourth": 4,
    "4th": 4,
    "four": 4,
    "top": 4,
}


def _extract_rooms(text: str) -> List[str]:
    """Extract valid hotel room numbers (101..405) including ranges like '301-305' or '301 to 304'."""
    rooms: Set[str] = set()
    # Ranges first
    for m in re.finditer(r"\b([1-4]0[1-5])\s*(?:-|–|—|to|through)\s*([1-4]0[1-5])\b", text, re.I):
        a, b = int(m.group(1)), int(m.group(2))
        if a > b:
            a, b = b, a
        for r in range(a, b + 1):
            if 1 <= (r // 100) <= 4 and 1 <= (r % 100) <= 5:
                rooms.add(str(r))
    # Individual rooms
    for m in re.finditer(r"\b([1-4]0[1-5])\b", text):
        rooms.add(m.group(1))
    return sorted(rooms)


def _extract_floors(text: str) -> List[int]:
    floors: Set[int] = set()
    for m in re.finditer(r"\b(ground|first|1st|second|2nd|third|3rd|fourth|4th|top|[1-4])\s+(?:floor|level|storey|story)\b", text, re.I):
        tok = m.group(1).lower()
        f = int(tok) if tok.isdigit() else _FLOOR_WORD_MAP.get(tok)
        if f and 1 <= f <= 4:
            floors.add(f)
    for m in re.finditer(r"\b(?:floor|level)\s+([1-4]|one|two|three|four)\b", text, re.I):
        tok = m.group(1).lower()
        f = int(tok) if tok.isdigit() else _FLOOR_WORD_MAP.get(tok)
        if f and 1 <= f <= 4:
            floors.add(f)
    return sorted(floors)


def _is_negated_before(text: str, match_start: int, window: int = 24) -> bool:
    prefix = text[max(0, match_start - window):match_start].lower()
    return bool(re.search(r"\b(not|no|never|avoid|don't|dont|without|except|rather than|away from|prefer not|instead of)\b", prefix))


# ---------------------------------------------------------------------------
# Booking Comment Constraint Parser
# ---------------------------------------------------------------------------

def parse_booking_comment(comment: str | None, booking: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """Parse free-text booking comments into structured room suitability constraints."""
    text = (comment or "").strip()
    lower = text.lower()
    booking = booking or {}

    constraints: Dict[str, Any] = {
        "raw": text,
        "require_step_free": bool(booking.get("step_free")),
        "min_room_type": (booking.get("room_type") or "single").lower(),
        "preferred_room_type": None,
        "allowed_floors": [],
        "preferred_floors": [],
        "avoid_floors": [],
        "preferred_rooms": [],
        "avoid_rooms": [],
        "prefer_quiet": False,
        "prefer_away_from_lift": False,
        "prefer_near_lift": False,
        "prefer_high_floor": False,
        "prefer_low_floor": False,
        "near_guest": None,
        "near_booking_id": None,
        "near_room": None,
        "early_checkin": False,
        "late_arrival": False,
        "needs_cot_or_family": False,
        "reasons": [],
    }

    if constraints["require_step_free"]:
        constraints["allowed_floors"] = [1]
        constraints["reasons"].append("step_free → floor 1")

    # Note: children > 0 on a single booking cannot comfortably fit in a single room
    children = 0
    try:
        children = int(booking.get("children") or 0)
    except (ValueError, TypeError):
        children = 0

    if children > 0:
        if room_type_rank(constraints["min_room_type"]) < room_type_rank("double"):
            constraints["preferred_room_type"] = "family"
            constraints["reasons"].append(f"{children} child(ren) with single booking → upgrade preferred")
        elif room_type_rank(constraints["min_room_type"]) < room_type_rank("family"):
            # Soft preference for family if children present
            constraints["needs_cot_or_family"] = True
            constraints["reasons"].append(f"{children} child(ren) → prefer family/extra space")

    if not text:
        return constraints

    # 1. Negated floor phrases ("not ground floor", "avoid floor 1", "not on the 4th floor")
    avoid_floors: Set[int] = set()
    for m in re.finditer(
        r"\b(?:not|no|avoid|never|away from|hate|don't want|dont want|prefer not|rather not|off)\s+(?:on\s+|the\s+)?(?:a\s+)?"
        r"(ground|first|1st|second|2nd|third|3rd|fourth|4th|top|[1-4])\s*(?:floor|level)?\b",
        lower,
    ):
        tok = m.group(1).lower()
        f = int(tok) if tok.isdigit() else _FLOOR_WORD_MAP.get(tok)
        if f and 1 <= f <= 4 and not (tok == "1" and "floor" not in m.group(0) and "level" not in m.group(0)):
            avoid_floors.add(f)

    # Also match "avoid floor 3" / "not floor 2"
    for m in re.finditer(r"\b(?:not|no|avoid|away from|off)\s+(?:the\s+)?(?:floor|level)\s+([1-4])\b", lower):
        avoid_floors.add(int(m.group(1)))

    # "avoid ground floor" / "no ground floor"
    if re.search(r"\b(?:not|no|avoid|don't want|dont want|away from)\s+(?:on\s+)?(?:the\s+)?ground\b", lower):
        avoid_floors.add(1)

    # "avoid top floor" / "not top floor"
    if re.search(r"\b(?:not|no|avoid|don't want|dont want|away from)\s+(?:on\s+)?(?:the\s+)?top\b", lower):
        avoid_floors.add(4)

    constraints["avoid_floors"] = sorted(avoid_floors)
    for f in constraints["avoid_floors"]:
        constraints["reasons"].append(f"avoid floor {f}")

    # 2. Step-free / accessibility / ground floor / no stairs -> MUST be floor 1!
    step_free_patterns = [
        r"\bstep[\s-]*free\b",
        r"\bwheelchair\b",
        r"\bmobility\b",
        r"\bno stairs\b",
        r"\bcan(?:'|no)?t (?:do|use|climb|take|manage) stairs\b",
        r"\bstruggles? with stairs\b",
        r"\bdifficulty (?:with|walking|climbing)\b",
        r"\bbad (?:knee|knees|hip|hips|back|leg|legs)\b",
        r"\bcrutches\b",
        r"\bwalker\b",
        r"\bdisabled\b",
        r"\baccessible\b",
        r"\baccessibility\b",
        r"\bground[\s-]*floor\b",
        r"\bfirst[\s-]*floor\b",
        r"\b1st[\s-]*floor\b",
        r"\bfloor\s*1\b",
        r"\bdownstairs\b",
        r"\bpram\b",
        r"\bstroller\b",
        r"\bbuggy\b",
        r"\bpushchair\b",
        r"\bheavy luggage\b",
        r"\bbig (?:suitcase|luggage|bag)\b",
        r"\bno lift\b",
        r"\bno elevator\b",
        r"\belderly\b",
        r"\bpregnant\b",
        r"\bheart condition\b",
        r"\bknee injury\b",
        r"\bbroken (?:leg|foot|ankle)\b",
    ]
    step_free_hit = False
    for pat in step_free_patterns:
        for m in re.finditer(pat, lower):
            # Ignore if specifically negated ("not ground floor", "no need for ground floor")
            if pat in (r"\bground[\s-]*floor\b", r"\bfirst[\s-]*floor\b", r"\b1st[\s-]*floor\b", r"\bfloor\s*1\b"):
                if _is_negated_before(lower, m.start()):
                    continue
                if 1 in avoid_floors:
                    continue
            if re.search(r"\b(don't need|no need for|not)\b", lower[max(0, m.start() - 20):m.start()]):
                continue
            step_free_hit = True
            break
        if step_free_hit:
            break

    if step_free_hit:
        constraints["require_step_free"] = True
        constraints["allowed_floors"] = [1]
        if "step_free → floor 1" not in constraints["reasons"]:
            constraints["reasons"].append("comment requires floor 1 / step-free")

    # 3. Specific floor mentions (not negated)
    if not constraints["require_step_free"]:
        pref_floors: Set[int] = set()
        for m in re.finditer(r"\b(ground|first|1st|second|2nd|third|3rd|fourth|4th|top|[1-4])\s+(?:floor|level|storey|story)\b", lower):
            if _is_negated_before(lower, m.start()):
                continue
            tok = m.group(1).lower()
            f = int(tok) if tok.isdigit() else _FLOOR_WORD_MAP.get(tok)
            if f and 1 <= f <= 4 and f not in avoid_floors:
                pref_floors.add(f)
                if f == 1:
                    constraints["require_step_free"] = True
                    constraints["allowed_floors"] = [1]
        for m in re.finditer(r"\b(?:floor|level)\s+([1-4])\b", lower):
            if _is_negated_before(lower, m.start()):
                continue
            f = int(m.group(1))
            if f not in avoid_floors:
                pref_floors.add(f)
                if f == 1:
                    constraints["require_step_free"] = True
                    constraints["allowed_floors"] = [1]

        # "higher floor" / "high floor" / "upper floor"
        if re.search(r"\b(?:high|higher|upper|top)\s*(?:floor|level)?\b", lower) and not re.search(
            r"\b(?:not|no|avoid|don't want|dont want)\s+(?:a\s+|the\s+)?(?:high|higher|upper|top)\b", lower
        ):
            if re.search(r"\btop\s*(?:floor|level)\b", lower) and 4 not in avoid_floors:
                pref_floors.add(4)
                constraints["reasons"].append("prefers top floor (4)")
            elif re.search(r"\b(?:high|higher|upper)\s*(?:floor|level)\b", lower):
                constraints["prefer_high_floor"] = True
                for f in (3, 4):
                    if f not in avoid_floors:
                        pref_floors.add(f)
                constraints["reasons"].append("prefers high floor (3–4)")

        # "low floor" / "lower floor"
        if re.search(r"\b(?:low|lower)\s+(?:floor|level)\b", lower) and not re.search(
            r"\b(?:not|no|avoid)\s+(?:a\s+|the\s+)?(?:low|lower)\s+(?:floor|level)\b", lower
        ):
            constraints["prefer_low_floor"] = True
            for f in (1, 2):
                if f not in avoid_floors:
                    pref_floors.add(f)
            constraints["reasons"].append("prefers low floor (1–2)")

        # "view" / "scenic" -> prefer high floor
        if re.search(r"\b(?:good view|nice view|great view|city view|with a view|better view)\b", lower):
            constraints["prefer_high_floor"] = True
            for f in (3, 4):
                if f not in avoid_floors:
                    pref_floors.add(f)
            constraints["reasons"].append("view requested → prefer high floor")

        if pref_floors and not constraints["allowed_floors"]:
            constraints["preferred_floors"] = sorted(pref_floors)
            # If guest explicitly named a single floor like "floor 3", treat strongly
            if re.search(r"\b(?:must be|only|need|require|please put me on)\b.*\bfloor\b|\bfloor\s+[1-4]\b", lower):
                if len(pref_floors) == 1:
                    constraints["reasons"].append(f"requests floor {list(pref_floors)[0]}")

    # 4. Quiet / noise sensitivity / away from lift, stairs, street, entrance
    if re.search(
        r"\b(quiet|quieter|peaceful|light sleeper|sensitive to noise|hate noise|need to sleep|night shift|"
        r"working remotely|zoom|migraine|baby sleeping|nap|away from (?:the )?(?:lift|elevator|stairs|lobby|entrance|street|road|noise|reception|bar|corridor)|"
        r"back of (?:the )?(?:hotel|building)|end of (?:the )?(?:hall|corridor))\b",
        lower,
    ):
        constraints["prefer_quiet"] = True
        constraints["prefer_away_from_lift"] = True
        if not constraints["require_step_free"] and 1 not in avoid_floors:
            constraints["reasons"].append("quiet requested → higher floor / away from X01")
        else:
            constraints["reasons"].append("quiet requested → away from X01")

    # 5. Near lift / elevator / reception / entrance
    if re.search(r"\b(?:near|close to|next to|by)\s+(?:the\s+)?(?:lift|elevator|stairs|reception|lobby|entrance)\b", lower):
        if not _is_negated_before(lower, lower.find("near") if "near" in lower else 0):
            constraints["prefer_near_lift"] = True
            constraints["reasons"].append("prefers near lift/entrance (X01–X02)")

    # 6. Room size / upgrade / bed / kids / cot / crib
    if re.search(r"\b(family room|extra bed|cot|crib|playpen|toddler|infant|baby|two kids|2 kids|children|spacious|bigger room|larger room|more space|travel cot)\b", lower):
        if not re.search(r"\b(no kids|no children|without children|without kids|no baby|no cot|no crib)\b", lower):
            constraints["needs_cot_or_family"] = True
            # Upgrade required if comment explicitly asks for family/cot/crib/extra bed
            if re.search(r"\b(family room|extra bed|cot|crib|travel cot|playpen|bigger room|larger room|need more space)\b", lower):
                if room_type_rank(constraints["min_room_type"]) < room_type_rank("family"):
                    constraints["min_room_type"] = "family"
                    constraints["reasons"].append("comment requires family room")
            elif room_type_rank(constraints["min_room_type"]) < room_type_rank("family"):
                constraints["preferred_room_type"] = "family"
                constraints["reasons"].append("comment mentions baby/kids → prefer family")

    # Two people / double / partner / king / queen in a single booking
    if room_type_rank(constraints["min_room_type"]) < room_type_rank("double"):
        if re.search(r"\b(double room|double bed|king bed|queen bed|two of us|2 people|two people|partner|spouse|wife|husband|couple|boyfriend|girlfriend|friend joining|sharing with)\b", lower):
            constraints["min_room_type"] = "double"
            constraints["reasons"].append("comment requires at least double room")

    # Honeymoon / anniversary / celebrating -> nice quiet/bigger room preference (soft)
    if re.search(r"\b(honeymoon|anniversary)\b", lower) and not constraints["prefer_quiet"]:
        constraints["prefer_quiet"] = True
        constraints["reasons"].append("special occasion → prefer quiet/nice room")

    # 7. Specific room numbers requested or avoided
    for m in re.finditer(r"\b(?:not|avoid|never|hate|don't want|dont want|except)\s+(?:room\s*)?([1-4]0[1-5])\b", lower):
        constraints["avoid_rooms"].append(m.group(1))
        constraints["reasons"].append(f"avoid room {m.group(1)}")

    for m in re.finditer(r"\b(?:room\s*)?([1-4]0[1-5])\b", lower):
        rm = m.group(1)
        if rm in constraints["avoid_rooms"]:
            continue
        if re.search(r"\b(next to|near|close to|beside|adjacent to|opposite)\s+(?:room\s*)?" + rm + r"\b", lower):
            constraints["near_room"] = rm
            constraints["reasons"].append(f"near room {rm}")
        elif not _is_negated_before(lower, m.start()):
            constraints["preferred_rooms"].append(rm)
            constraints["reasons"].append(f"prefers room {rm}")

    # 8. Travelling with / next to / same floor as another guest or booking
    m_bkg = re.search(r"\b(?:same floor as|next to|near|close to|with|beside|adjacent to|joining)\s+(?:booking\s+)?([A-Z]{1,4}[-_]?\d{1,6})\b", text, re.I)
    if m_bkg:
        cand = m_bkg.group(1)
        if not re.match(r"^[1-4]0[1-5]$", cand) and cand.lower() not in ("room", "the", "my", "our", "his", "her"):
            constraints["near_booking_id"] = cand
            constraints["reasons"].append(f"near booking {cand}")

    m_guest = re.search(
        r"\b(?:same floor as|next to|near|close to|travell?ing with|staying with|adjacent to|joining|with my (?:friend|brother|sister|parents|mum|mom|dad|colleague|partner))\s+"
        r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)",
        text,
    )
    if m_guest:
        name = m_guest.group(1).strip()
        if name.lower() not in ("room", "booking", "floor", "ground", "stairs", "lift", "elevator", "children", "kids", "baby", "dog", "cat", "husband", "wife", "partner", "early", "late"):
            constraints["near_guest"] = name
            constraints["reasons"].append(f"near guest {name}")

    # 9. Early check-in / late arrival
    if re.search(r"\b(early check[\s-]*in|arrive early|arriving early|check in early|morning arrival)\b", lower):
        constraints["early_checkin"] = True
        constraints["reasons"].append("early check-in noted")
    if re.search(r"\b(late arrival|arriving late|late check[\s-]*in|delayed flight|delayed train|after 10|after 22|midnight)\b", lower):
        constraints["late_arrival"] = True
        constraints["reasons"].append("late arrival noted")

    constraints["preferred_rooms"] = sorted(set(constraints["preferred_rooms"]))
    constraints["avoid_rooms"] = sorted(set(constraints["avoid_rooms"]))
    constraints["reasons"] = list(dict.fromkeys(constraints["reasons"]))
    return constraints


# ---------------------------------------------------------------------------
# Guest Message Classifier, Escalation Guard & Reply Generator
# ---------------------------------------------------------------------------

_SAFETY_PATTERNS = [
    r"\b(hurt|injury|injured|injure|bleeding|bleed|blood|cut my|cut myself|wound|sprain|broken bone|concussion)\b",
    r"\b(fell|fallen|fall down|slipped|slip|tripped|trip hazard|wet floor.*fall|stairs.*fall)\b",
    r"\b(fire|smoke|smoking|burning smell|smells like burning|flames|spark|sparks|sparking)\b",
    r"\b(gas leak|smell gas|smells like gas|gas smell|carbon monoxide|co alarm|fumes|chemical smell)\b",
    r"\b(electric shock|electrocut|exposed wire|live wire|bare wire|wiring.*exposed|short circuit)\b",
    r"\b(broken glass|shattered glass|sharp edge|shard|shards)\b",
    r"\b(scald|scalding|burned|burnt|burn my|burn myself|boiling water|overheating)\b",
    r"\b(trapped|stuck inside|stuck in (?:the )?(?:lift|elevator|bathroom|room)|locked in|can'?t get out|cannot get out)\b",
    r"\b(fainted|fainting|collapsed|unconscious|chest pain|can'?t breathe|cannot breathe|choking|seizure|allergic reaction|anaphylaxis|ambulance|999|911|112|hospital|emergency|medical)\b",
    r"\b(intruder|break[\s-]*in|broke in|someone trying to open|stranger inside|threat|threatening|assault|violent|violence|weapon|knife|gun|harass|harassing|harassment|unsafe|in danger|danger|dangerous|hazard|hazardous|police|call the police)\b",
    r"\b(lock won'?t lock|door won'?t lock|can'?t lock|cannot lock|front door open|broken lock.*unsafe|flooding.*socket|water.*outlet|water.*socket|water.*electri)\b",
    r"\b(ceiling.*collaps|falling plaster|falling tile|mold.*asthma|black mould.*breath|glass.*floor)\b",
    r"\b(child.*(?:hurt|bleed|stuck|fall|fell|cut|burn|danger|missing|lost)|kid.*(?:hurt|bleed|stuck|fall|fell|cut|burn|danger|missing))\b",
]

_REFUND_PATTERNS = [
    r"\brefund\b",
    r"\bmoney back\b",
    r"\bcompensat(?:e|ion|ed|ing)\b",
    r"\breimburs(?:e|ement|ed|ing)\b",
    r"\bchargeback\b",
    r"\bdiscount\b",
    r"\bmoney off\b",
    r"\bfree night\b",
    r"\bwaive (?:the )?(?:fee|charge|night|cost|bill)\b",
    r"\bnot paying\b",
    r"\brefuse to pay\b",
    r"\bcredit (?:back|to my card|my account)\b",
    r"\bpartial refund\b",
    r"\breduce (?:the )?(?:bill|rate|price|cost|charge)\b",
    r"\blower (?:the )?(?:rate|price|bill)\b",
    r"\bovercharged\b",
    r"\bbilled twice\b",
    r"\bcharged twice\b",
    r"\bdouble charged\b",
    r"\bget my money\b",
    r"\bwant a credit\b",
    r"\bknock something off\b",
    r"\bgive me back\b",
    r"\bpay for (?:this|the night|my dinner|the taxi)\b",
]

_ROOM_PROBLEM_PATTERNS = [
    r"\b(broken|not working|doesn'?t work|don'?t work|isn'?t working|stopped working|out of order|faulty|defective|malfunction)\b",
    r"\b(leak|leaking|leaks|dripping|drip|flood|flooding|puddle|wet carpet|water coming through|water on the floor)\b",
    r"\b(clogged|blocked|backed up|won'?t drain|not draining|overflowing)\b",
    r"\b(no hot water|cold shower|shower is cold|water is cold|no water|water pressure)\b",
    r"\b(heating|radiator|heater|air con|air conditioning|ac\b|a/c|thermostat|freezing|too cold|too hot|boiler)\b",
    r"\b(light|lights|lamp|bulb|power|electricity|socket|outlet|plug|switch|no power|flickering|dark in)\b",
    r"\b(tv|television|remote|wifi|wi-fi|internet|no signal)\b",
    r"\b(toilet|flush|shower|tap|faucet|sink|drain|bathtub|bath|basin)\b",
    r"\b(lock|keycard|key card|door|handle|window|blinds|curtain|safe|hinge|jammed|stuck|won'?t close|won'?t open|won'?t shut)\b",
    r"\b(fridge|kettle|hairdryer|hair dryer|iron|coffee machine|microwave|fan|extractor)\b",
    r"\b(dirty|filthy|unclean|stain|stained|hair in|hairs|smell|smells|stinks|bad odour|odor|mould|mold|damp|bug|bugs|insect|spider|cockroach|ant|ants|bedbug|bed bug|pest|mouse|mice)\b",
    r"\b(missing towel|no towel|no towels|missing pillow|no soap|no toilet paper|no shampoo|no sheets|damp bedding|torn|cracked|loose|wobbly|collapsed|squeak)\b",
    r"\b(smoke|spark|exposed wire|broken glass|burning smell|gas leak|carbon monoxide)\b",
]

_REPAIR_ACTION_PATTERNS = [
    r"\b(broken|not working|doesn'?t work|don'?t work|isn'?t working|stopped working|out of order|faulty|defective|malfunction)\b",
    r"\b(leak|leaking|dripping|drip|flood|flooding|water coming through)\b",
    r"\b(clogged|blocked|backed up|won'?t drain|not draining|overflowing)\b",
    r"\b(no hot water|cold shower|shower is cold|no water|heating|radiator|heater|air con|air conditioning|\bac\b|a/c|thermostat|boiler)\b",
    r"\b(bulb|light.*out|flickering|no power|socket|outlet|switch|power cut|fuse)\b",
    r"\b(tv|television|remote|wifi router|internet.*down)\b",
    r"\b(toilet|flush|shower|tap|faucet|sink|drain).*(?:broken|stuck|loose|leak|block|clog|cold|drip|run|won'?t|not)\b",
    r"\b(lock|door|handle|window|curtain|blind|hinge|safe|bed frame|chair|drawer|wardrobe|mirror|tile|glass).*(?:broken|stuck|jam|loose|crack|won'?t|not|fall|came off|snap|smash|shatter)\b",
    r"\b(fridge|kettle|hairdryer|hair dryer|iron|coffee machine|extractor|fan).*(?:broken|dead|not|doesn'?t|won'?t|spark|leak)\b",
    r"\b(banging|clanking|hissing|rattling).*(?:radiator|pipe|heater|ac|fan|boiler)\b",
    r"\b(exposed wire|live wire|sparking|sparks|broken glass|shattered|gas leak)\b",
    r"\b(fix|repair|maintenance|handyman|plumber|electrician|send someone to look)\b",
]

_NOISE_PATTERNS = [
    r"\b(noise|noisy|loud|too loud|shouting|screaming|yelling|arguing|fighting|music|bass|party|parties|banging|stamping|slamming|drilling|construction|siren|barking|snoring|disturb|disturbance|disturbing|can'?t sleep|cannot sleep|keep me awake|woke me up|keeps waking|thin walls|footsteps|rowdy|drunk)\b",
    r"\b(tv.*loud|next door.*loud|hallway.*loud|corridor.*loud|upstairs.*loud|outside.*loud)\b",
]

_LATE_ARRIVAL_PATTERNS = [
    r"\b(late arrival|arriving late|arrive late|late check[\s-]*in|check in late|checking in late|running late|be late|delayed|flight delayed|train delayed|missed (?:my )?(?:flight|train|bus)|stuck in traffic|after midnight|after 10\s*pm|after 22|after 11\s*pm|after 23|arrive at (?:2[0-3]|10|11)\b|arriving around (?:2[0-3]|10|11))\b",
    r"\b(won'?t arrive until|will arrive around (?:2[0-3]|0[0-2]))\b",
]

_EARLY_CHECKIN_PATTERNS = [
    r"\b(early check[\s-]*in|check[\s-]*in early|checking in early|arrive early|arriving early|early arrival|drop (?:off )?(?:my |our )?(?:bags|luggage) early|leave (?:my |our )?(?:bags|luggage)|room ready early|ready before|before check[\s-]*in|morning check[\s-]*in|land(?:ing)? early|get in early)\b",
]

_LOST_PROPERTY_PATTERNS = [
    r"\b(lost|left behind|left my|left our|left a|forgot|forgotten|misplaced|missing my|can'?t find my|cannot find my|did (?:i|we) leave|did anyone find|found a|found someone'?s|lost property|lost and found|lost item|left in (?:the |my )?room)\b",
]

_QUESTION_PATTERNS = [
    r"\?",
    r"\b(what time|where is|where are|where can|how do|how can|do you have|is there|are there|can i|could i|may i|would it be possible|could you tell|can you tell|what is|wifi password|wi-fi password|password for|breakfast|parking|check[\s-]*out time|late check[\s-]*out|directions|address|restaurant|gym|pool|spa|taxi|airport|shuttle|invoice|receipt|ironing board|extra pillow|adapter|plug adapter|laundry|menu|hours)\b",
]


def _matches_any(text: str, patterns: List[str]) -> bool:
    return any(re.search(p, text, re.I) for p in patterns)


def _sanitise_no_refund_promise(reply_text: str) -> str:
    """Guarantee that we never promise a refund, compensation, or discount."""
    forbidden = [
        r"\bwe will (?:issue |give |provide |process )?(?:you )?(?:a )?(?:full |partial )?refund\b",
        r"\byou will (?:get|receive) (?:a )?(?:refund|money back|compensation|discount)\b",
        r"\byou'?ll (?:get|receive) (?:a )?(?:refund|money back|compensation|discount)\b",
        r"\brefund (?:is |has been )?approved\b",
        r"\bhappy to refund\b",
        r"\bwe(?:'ll| will) refund\b",
        r"\bwe(?:'ll| will) compensate\b",
        r"\bwe(?:'ll| will) give you (?:your )?money back\b",
        r"\bwe(?:'ll| will) waive\b",
    ]
    if any(re.search(p, reply_text, re.I) for p in forbidden):
        return (
            "Thank you for letting us know. I cannot approve or promise refunds or compensation directly, "
            "as only a manager can make that decision. I have escalated your request to our manager, who will review it and follow up with you."
        )
    return reply_text


def analyze_message(
    text: str,
    booking: Dict[str, Any] | None = None,
    room: str = "",
) -> Dict[str, Any]:
    """Classify a guest message into topics, escalation flag, repair dispatch decision, and draft reply."""
    raw = (text or "").strip()
    lower = raw.lower()
    guest_name = (booking or {}).get("guest") or ""
    first_name = guest_name.split()[0] if guest_name else "there"

    topics: List[str] = []

    is_safety = _matches_any(lower, _SAFETY_PATTERNS)
    is_refund = _matches_any(lower, _REFUND_PATTERNS)
    is_room_problem = _matches_any(lower, _ROOM_PROBLEM_PATTERNS)
    is_noise = _matches_any(lower, _NOISE_PATTERNS)
    is_late = _matches_any(lower, _LATE_ARRIVAL_PATTERNS)
    is_early = _matches_any(lower, _EARLY_CHECKIN_PATTERNS)
    is_lost = _matches_any(lower, _LOST_PROPERTY_PATTERNS)
    is_question = _matches_any(lower, _QUESTION_PATTERNS)

    # Extra safety guard: "locked out" is room_problem (NOT safety), while "locked in" is safety
    if is_safety and "locked out" in lower and not re.search(
        r"\b(locked in|trapped|hurt|bleed|fire|smoke|gas|spark|glass|blood|threat|danger|child|baby|pregnant|medical|cold|freezing)\b",
        lower,
    ):
        is_safety = False
        is_room_problem = True

    if is_room_problem:
        topics.append("room_problem")
    if is_noise:
        topics.append("noise")
    if is_late:
        topics.append("late_arrival")
    if is_early:
        topics.append("early_checkin")
    if is_refund:
        topics.append("refund")
    if is_lost:
        topics.append("lost_property")
    if is_safety:
        topics.append("safety")
    if is_question:
        # Don't add question only because of generic "?" if guest solely demanded refund?
        # Wait: spec says "every topic that applies". If they ask "Can I get a refund?" both refund and question apply.
        topics.append("question")

    if not topics:
        topics.append("question")

    # Determine if repair should be dispatched
    needs_repair = False
    repair_priority = 0
    if _matches_any(lower, _REPAIR_ACTION_PATTERNS):
        # Avoid false positives like "did you fix my invoice" or "lost my broken watch" or pure noise complaint
        if not (is_lost and not is_room_problem) and not re.search(r"\b(fix|repair) (?:my )?(?:invoice|bill|booking|reservation|name)\b", lower):
            needs_repair = True
            if is_safety:
                repair_priority = 1
            elif re.search(r"\b(no hot water|no water|toilet|lock|door won'?t|window won'?t|no power|heating|radiator|boiler|flood|leak|ac\b|air con)\b", lower):
                repair_priority = 2
            else:
                repair_priority = 3

    # CRITICAL RULE: escalate is true ONLY for refund or safety
    escalate = bool(is_safety or is_refund)
    urgent_reply = bool(is_safety)

    # Compose polite, tailored, compliant reply
    parts: List[str] = [f"Hi {first_name}, thank you for contacting us."]

    if is_safety:
        parts.append(
            "Your safety is our immediate priority. I have escalated this urgently to our hotel manager and on-duty team right away. "
            "If anyone is in immediate danger or injured, please call emergency services immediately."
        )
    if needs_repair:
        target = f"room {room}" if room else "your room"
        parts.append(
            f"I have logged the maintenance issue for {target} and scheduled our repair person to attend as soon as possible."
        )
    elif is_room_problem:
        parts.append(
            "I am sorry about the issue with your room. Our team has been notified and will look into resolving this promptly."
        )
    if is_noise:
        parts.append(
            "I am sorry about the noise disturbance. We will address this straight away so you can enjoy a quiet stay."
        )
    if is_late:
        parts.append(
            "Thank you for letting us know about your late arrival. We have noted this on your booking so your room will be held for you."
        )
    if is_early:
        parts.append(
            "We have noted your early check-in request. We will do our best to prepare a suitable room as early as possible, subject to availability."
        )
    if is_lost:
        parts.append(
            "I have logged your lost property report and will check with housekeeping and reception. Please share any extra details to help us identify the item."
        )
    if is_refund:
        parts.append(
            "Regarding your refund/compensation request, only a manager is authorised to approve refunds or discounts, so I cannot promise one here. "
            "I have escalated your message to our manager, who will review it and follow up with you directly."
        )
    if is_question and len(parts) == 1:
        parts.append(
            "Thank you for your question. Our reception team has noted it and is happy to assist with any details you need during your stay."
        )
    elif is_question and not is_refund and not is_safety and "help" not in " ".join(parts).lower():
        parts.append("Please let us know if there is anything else we can help you with.")

    # Mention room if text explicitly references a room number we didn't have
    explicit_rooms = _extract_rooms(raw)
    detected_room = room or (explicit_rooms[0] if explicit_rooms else "")

    reply_text = _sanitise_no_refund_promise(" ".join(parts))

    # Deduplicate while preserving VALID_TOPICS ordering
    clean_topics = [t for t in VALID_TOPICS if t in topics]

    return {
        "topics": clean_topics,
        "escalate": escalate,
        "needs_repair": needs_repair,
        "repair_priority": repair_priority,
        "repair_room": detected_room if needs_repair else "",
        "urgent_reply": urgent_reply,
        "reply_text": reply_text,
        "summary": _summarize_analysis(clean_topics, escalate, needs_repair, detected_room),
        "source": "rules",
    }


def _summarize_analysis(topics: List[str], escalate: bool, needs_repair: bool, repair_room: str) -> str:
    bits = [f"topics={','.join(topics)}"]
    if escalate:
        bits.append("ESCALATE")
    if needs_repair:
        bits.append(f"repair:{repair_room or 'TBD'}")
    return " | ".join(bits)


# ---------------------------------------------------------------------------
# Notice Parser (for mid-day disruption notices)
# ---------------------------------------------------------------------------

def parse_notice(text: str, hotel_time: str | None = None) -> Dict[str, Any]:
    """Parse a plain-English operational notice into actionable hints for the dashboard."""
    raw = (text or "").strip()
    lower = raw.lower()

    # Deadline detection: "by 14:30", "before 15:00", "deadline 16:00", "within 1 hour"
    deadline: Optional[str] = None
    m_dl = re.search(r"\b(?:by|before|until|deadline(?:\s+is)?|no later than)\s+(\d{1,2}:\d{2})\b", lower)
    if m_dl:
        deadline = m_dl.group(1).zfill(5)
    else:
        m_any = re.search(r"\b(\d{1,2}:\d{2})\b", lower)
        if m_any:
            deadline = m_any.group(1).zfill(5)

    affected_rooms = _extract_rooms(raw)
    affected_floors = _extract_floors(raw)

    # Expand floor numbers to rooms if floor-wide shutdown/evacuation mentioned
    action_type = "general"
    suggested_max_cleaners: Optional[int] = None
    suggested_repair_paused: Optional[bool] = None
    suggested_actions: List[str] = []

    if re.search(r"\b(cleaner|cleaners|housekeeping)\b", lower) and re.search(
        r"\b(sick|ill|home|off|unavailable|short|only one|only 1|down to 1|called in)\b", lower
    ):
        action_type = "cleaner_limit"
        suggested_max_cleaners = 1 if re.search(r"\b(one|1)\b", lower) else 0
        suggested_actions.append(f"Reduce max active cleaners to {suggested_max_cleaners}")

    if re.search(r"\b(repair|maintenance|handyman|plumber|engineer)\b", lower) and re.search(
        r"\b(sick|ill|off|unavailable|delayed|gone|left|busy|out)\b", lower
    ):
        action_type = "repair_unavailable"
        suggested_repair_paused = True
        suggested_actions.append("Pause automatic repair dispatching until further notice")

    is_evac = bool(
        re.search(
            r"\b(evacuat|vacate|move (?:all )?guests?|out of service|out of order|closed|close|shut ?down|unavailable|"
            r"unusable|uninhabitable|water leak|flood|pipe burst|burst pipe|power cut|power outage|gas|fire|pest|bed ?bug|mould|mold|"
            r"fumigat|renovat|maintenance|hazard|unsafe|no water|no power|no heating|broken)\b",
            lower,
        )
    )
    if is_evac and (affected_rooms or affected_floors):
        action_type = "block_and_evacuate"
        if affected_floors:
            suggested_actions.append(f"Block floor(s) {', '.join(map(str, affected_floors))} from new assignments & cleaning")
        if affected_rooms:
            suggested_actions.append(f"Block room(s) {', '.join(affected_rooms)} from new assignments & cleaning")
        suggested_actions.append("Move any staying guests in affected room(s) to suitable clean, free rooms")
        suggested_actions.append("Re-plan any upcoming arrivals assigned to affected room(s)")
    elif re.search(r"\b(do not clean|don't clean|no cleaning|stop cleaning)\b", lower):
        action_type = "block_cleaning"
        suggested_actions.append("Pause cleaning on affected rooms/floors")
    elif not suggested_actions:
        suggested_actions.append("Read notice carefully and use the Room Controls / Raw API tab to respond before the deadline")

    if deadline:
        suggested_actions.append(f"Complete before deadline: {deadline}")

    return {
        "text": raw,
        "received_at": hotel_time or "",
        "deadline": deadline,
        "affected_rooms": affected_rooms,
        "affected_floors": affected_floors,
        "action_type": action_type,
        "suggested_max_cleaners": suggested_max_cleaners,
        "suggested_repair_paused": suggested_repair_paused,
        "suggested_actions": suggested_actions,
    }


# ---------------------------------------------------------------------------
# Optional AI (Gemini / OpenAI) Enhancement via lightweight REST
# ---------------------------------------------------------------------------

def _call_llm_json(prompt: str, gemini_key: str = "", openai_key: str = "", timeout: float = 6.0) -> Optional[Dict[str, Any]]:
    try:
        if gemini_key:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={gemini_key}"
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.1,
                    "responseMimeType": "application/json",
                },
            }
            resp = requests.post(url, json=payload, timeout=timeout)
            if resp.ok:
                data = resp.json()
                txt = data["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(txt)
        elif openai_key:
            url = "https://api.openai.com/v1/chat/completions"
            headers = {"Authorization": f"Bearer {openai_key}", "Content-Type": "application/json"}
            payload = {
                "model": "gpt-4o-mini",
                "temperature": 0.1,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "user", "content": prompt}],
            }
            resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
            if resp.ok:
                data = resp.json()
                txt = data["choices"][0]["message"]["content"]
                return json.loads(txt)
    except Exception as exc:
        logger.warning("Optional LLM call failed, falling back to rules: %s", exc)
    return None


def analyze_message_with_ai(
    text: str,
    booking: Dict[str, Any] | None = None,
    room: str = "",
    gemini_key: str = "",
    openai_key: str = "",
) -> Dict[str, Any]:
    """Combine deterministic safety-guaranteed rules with optional LLM classification & reply drafting."""
    base = analyze_message(text, booking=booking, room=room)
    if not (gemini_key or openai_key):
        return base

    prompt = f"""You are a hotel operations assistant. Classify this guest message and write a concise, polite reply.
Guest booking info: {json.dumps(booking or {}, ensure_ascii=False)}
Assigned room: {room or 'unassigned'}
Message: {json.dumps(text, ensure_ascii=False)}

Allowed topics: {list(VALID_TOPICS)}
Rules:
1. Include EVERY topic that applies.
2. escalate MUST be true ONLY if the guest wants money back/refund/compensation OR someone could get hurt (safety). Otherwise false.
3. NEVER promise a refund, compensation, or money back. Say only a manager can approve it and it has been escalated.
4. needs_repair is true only if something physical in the room is broken/faulty/leaking/blocked and needs a repair person.

Return strict JSON with keys:
{{"topics": [...], "escalate": bool, "needs_repair": bool, "reply_text": "..."}}
"""
    ai_res = _call_llm_json(prompt, gemini_key=gemini_key, openai_key=openai_key)
    if not isinstance(ai_res, dict):
        return base

    ai_topics = [t for t in ai_res.get("topics", []) if t in VALID_TOPICS]
    # Union deterministic critical topics with AI topics so we never miss safety/refund
    merged = set(ai_topics) | set(base["topics"])
    # Trust AI to avoid adding bogus question if deterministic also didn't have it, keep order
    final_topics = [t for t in VALID_TOPICS if t in merged] or base["topics"]

    # Hard safety invariant: escalate iff safety or refund
    final_escalate = ("safety" in final_topics) or ("refund" in final_topics) or bool(base["escalate"])
    final_needs_repair = bool(base["needs_repair"] or ai_res.get("needs_repair"))
    reply_text = str(ai_res.get("reply_text") or base["reply_text"]).strip()
    reply_text = _sanitise_no_refund_promise(reply_text)

    return {
        **base,
        "topics": final_topics,
        "escalate": final_escalate,
        "needs_repair": final_needs_repair,
        "repair_room": (room or base["repair_room"]) if final_needs_repair else "",
        "urgent_reply": "safety" in final_topics,
        "reply_text": reply_text,
        "summary": _summarize_analysis(final_topics, final_escalate, final_needs_repair, room or base["repair_room"]),
        "source": "ai+rules",
    }

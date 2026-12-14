
import os
import re
import time
import logging
import requests

from collections import deque
from datetime import datetime, timedelta
from typing import Any, Optional

BASE_URL = "https://ai-interview.azzurrohotels.com/api/hotel/v1"
API_KEY = os.getenv("HOTEL_API_KEY")

if not API_KEY:
    raise SystemExit(
        "Missing HOTEL_API_KEY. Set it in your terminal first."
    )

REQUEST_INTERVAL = 0.205
POLL_INTERVAL = 0.35
HTTP_TIMEOUT = 15

CLEANER_LIMIT = 2
CLEANING_MINUTES = 30
REPAIR_MINUTES = 45

CLEANING_DEADLINE_MINUTES = 240
MESSAGE_DEADLINE_MINUTES = 120
SAFETY_DEADLINE_MINUTES = 30
REPAIR_DEADLINE_MINUTES = 120

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("hotel-manager")

session = requests.Session()
session.headers.update({
    "Authorization": f"Bearer {API_KEY}",
    "Content-Type": "application/json"
})


last_request = 0.0
event_cursor = 0

processed_events = set()
answered_messages = set()

bookings_cache = {}
waiting_guests = {}
pending_room_moves = {}

cleaning_started = {}
repair_started = {}

cleaning_queue = deque()
repair_queue = deque()

blocked_rooms = set()
notice_deadlines = {}
notice_release_times = {}

repair_busy = False

last_booking_refresh = 0.0
last_room_refresh = 0.0

cached_rooms = []
cached_hotel_time = None


assigned_this_cycle = set()




def request(method, path, **kwargs):
    global last_request

    delay = REQUEST_INTERVAL - (
        time.monotonic() - last_request
    )

    if delay > 0:
        time.sleep(delay)

    response = session.request(
        method,
        BASE_URL + path,
        timeout=HTTP_TIMEOUT,
        **kwargs
    )

    last_request = time.monotonic()
    return response


def api_get(path, params=None, attempts=3):
    for attempt in range(attempts):
        try:
            response = request(
                "GET",
                path,
                params=params
            )

            if response.status_code == 200:
                return response.json()

            if response.status_code in (
                429, 500, 502, 503, 504
            ):
                time.sleep(0.8 * (attempt + 1))
                continue

            response.raise_for_status()

        except requests.RequestException as exc:
            log.warning("GET %s failed: %s", path, exc)

            if attempt == attempts - 1:
                raise

            time.sleep(0.8 * (attempt + 1))

    raise RuntimeError("GET failed: " + path)


def api_post(path, payload):
    """
    Do not blindly retry POST requests:
    a network timeout can occur after the server
    has already processed the request.
    """
    try:
        response = request(
            "POST",
            path,
            json=payload
        )

        if 200 <= response.status_code < 300:
            try:
                return response.json()
            except ValueError:
                return {"success": True}

        if response.status_code == 409:
            log.info("Conflict on %s: %s", path, payload)
            return None

        if response.status_code in (429, 503):
            log.warning(
                "Temporary API failure on %s: %s",
                path,
                response.status_code
            )
            return None

        log.error(
            "POST %s failed: %s %s",
            path,
            response.status_code,
            response.text[:300]
        )

        return None

    except requests.RequestException as exc:
        log.error("POST %s connection error: %s", path, exc)
        return None


def extract_list(data, *possible_keys):
    if isinstance(data, list):
        return data

    if isinstance(data, dict):
        for key in possible_keys:
            value = data.get(key)
            if isinstance(value, list):
                return value

    return []


def hotel_time(data=None):
    """
    Keep the API's hotel clock as the primary clock.
    """
    global cached_hotel_time

    if isinstance(data, dict):
        value = data.get("hotel_time")

        if value:
            cached_hotel_time = value

    return cached_hotel_time


def refresh_rooms(force=False):
    global cached_rooms, last_room_refresh

    if (
        not force
        and time.monotonic() - last_room_refresh < 1.0
    ):
        return cached_rooms

    result = api_get("/rooms")

    cached_rooms = extract_list(result, "rooms")
    last_room_refresh = time.monotonic()

    hotel_time(result)

    return cached_rooms


def refresh_bookings(force=False):
    global last_booking_refresh, bookings_cache

    # The booking endpoint is only refreshed once per
    # hotel hour, so do not call it on every event.
    if (
        not force
        and time.monotonic() - last_booking_refresh < 20
    ):
        return bookings_cache

    result = api_get("/bookings")

    bookings = extract_list(result, "bookings")

    for booking in bookings:
        booking_id = booking.get("booking_id")

        if booking_id is not None:
            key = str(booking_id)

            # The booking report can be stale. Keep newer fields received
            # through booking.created / booking.changed events.
            merged = dict(booking)
            merged.update(bookings_cache.get(key, {}))
            bookings_cache[key] = merged

    last_booking_refresh = time.monotonic()
    hotel_time(result)

    return bookings_cache


def get_booking(booking_id):
    if booking_id is None:
        return None

    key = str(booking_id)

    if key in bookings_cache:
        return bookings_cache[key]

    refresh_bookings(force=True)

    return bookings_cache.get(key)


def get_room(room_number, rooms=None):
    rooms = rooms if rooms is not None else refresh_rooms()

    for room in rooms:
        if str(room.get("room")) == str(room_number):
            return room

    return None


def room_rank(value):
    value = str(value or "").lower()

    if "family" in value:
        return 3

    if "double" in value:
        return 2

    if "single" in value:
        return 1

    return 1


def get_room_type(room):
    """
    Prefer the room type supplied by the API.
    Fall back to the hotel's room-number convention only when metadata
    is missing, so valid rooms are not accidentally ignored.
    """
    for key in ("room_type", "type", "category"):
        value = room.get(key)
        if isinstance(value, dict):
            value = value.get("name") or value.get("type")
        value = str(value or "").strip().lower()

        if "family" in value:
            return "family"
        if "double" in value or "twin" in value:
            return "double"
        if "single" in value:
            return "single"

    try:
        digit = int(room["room"]) % 10
    except (KeyError, TypeError, ValueError):
        return None

    if digit in (1, 2):
        return "single"
    if digit in (3, 4):
        return "double"
    if digit == 5:
        return "family"
    return None


def is_vacant(room):
    """Recognize both null and empty occupant records as vacant."""
    occupant = room.get("occupied_by")

    if occupant is None or occupant is False:
        return True

    if isinstance(occupant, str):
        return occupant.strip().lower() in (
            "", "none", "null", "false", "free", "vacant", "unoccupied"
        )

    if isinstance(occupant, dict):
        # APIs sometimes return an empty object, or an object whose
        # guest identifier/name is null, for an unoccupied room.
        identity_fields = (
            "booking_id", "guest_id", "name", "guest",
            "guest_name", "id"
        )
        return not any(
            occupant.get(key) not in (None, "", False)
            for key in identity_fields
        )

    if isinstance(occupant, (list, tuple, set)):
        return len(occupant) == 0

    return False


def is_clean(room):
    """Accept the common boolean and textual clean-status representations."""
    value = room.get("clean")
    if value is None:
        value = room.get("clean_status", room.get("status"))

    if isinstance(value, dict):
        value = value.get("status") or value.get("clean")

    return (
        value is True
        or value == 1
        or str(value or "").strip().lower()
        in ("true", "yes", "clean", "ready", "available", "1")
    )


def cleaner_present(room):
    return bool(room.get("cleaner_inside", False))


def room_number(room):
    try:
        return int(room["room"])
    except (KeyError, ValueError, TypeError):
        return None



def room_floor(room):
    """Return a numeric floor when the API provides one."""
    value = room.get("floor")
    if value is None:
        number = room_number(room)
        return number // 100 if number is not None else 0

    try:
        return int(value)
    except (TypeError, ValueError):
        match = re.search(r"\\d+", str(value))
        return int(match.group()) if match else 0


def booking_comment(booking):
    """Collect comment/request text from top-level and nested API fields."""
    found = []
    seen = set()
    keywords = ("comment", "request", "preference", "instruction", "note")

    def collect_all_text(value):
        # Once a comment/request field is found, keep every text value
        # inside it (some API versions wrap comments as {"text": ...}).
        if isinstance(value, str) and value.strip():
            value = value.strip()
            if value.lower() not in seen:
                seen.add(value.lower())
                found.append(value)
        elif isinstance(value, list):
            for item in value:
                collect_all_text(item)
        elif isinstance(value, dict):
            for child in value.values():
                collect_all_text(child)

    def walk_booking(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if any(word in str(key).lower() for word in keywords):
                    collect_all_text(child)
                elif isinstance(child, (dict, list)):
                    walk_booking(child)
        elif isinstance(value, list):
            for item in value:
                walk_booking(item)

    walk_booking(booking)
    return " | ".join(found)


def comment_requirements(comment):
    """Convert written room requests into hard rules and soft preferences."""
    text = re.sub(r"\s+", " ", str(comment or "").lower()).strip()
    minimum_floor = None

    floor_patterns = (
        r"\bfloor\s*([1-4])\s*(?:or\s+(?:higher|above)|and\s+above|\+)",
        r"\bat\s+least\s+(?:the\s+)?([1-4])(?:st|nd|rd|th)?\s+floor\b",
        r"\b([1-4])(?:st|nd|rd|th)?\s+floor\s+(?:or\s+)?(?:higher|above)\b",
        r"\b(?:on|at)\s+(?:the\s+)?([1-4])(?:st|nd|rd|th)?\s+floor\s+or\s+above\b",
    )
    for pattern in floor_patterns:
        match = re.search(pattern, text)
        if match:
            minimum_floor = int(match.group(1))
            break

    above_match = re.search(
        r"\babove\s+(?:the\s+)?([1-4])(?:st|nd|rd|th)?\s+floor\b", text
    )
    if above_match and minimum_floor is None:
        minimum_floor = min(4, int(above_match.group(1)) + 1)

    low_floor = any(phrase in text for phrase in (
        "ground floor", "lower floor", "low floor", "lowest floor",
        "near the entrance"
    ))
    high_floor = any(phrase in text for phrase in (
        "high floor", "higher floor", "upper floor", "top floor",
        "away from street noise", "street noise", "not on the ground floor"
    ))

    upgrade_phrases = (
        "bigger bed", "larger bed", "king bed", "king-size bed",
        "bigger room", "larger room", "more space", "extra space",
        "extra guest", "additional guest", "another guest",
        "another person", "one more person", "joining me", "joining us",
        "is joining", "are joining", "will join us", "coming with me",
        "coming with us", "sister is joining", "brother is joining",
        "two of us", "both of us", "need an upgrade", "room upgrade",
        "upgrade our room", "bigger than i booked", "larger than i booked",
        "bigger than booked", "larger than booked", "bigger bed than",
        "larger bed than", "more people", "extra person", "additional person",
        "someone is joining", "someone joining us", "guest is joining"
    )
    upgrade = any(phrase in text for phrase in upgrade_phrases)

    quiet = any(phrase in text for phrase in (
        "quiet", "peaceful", "away from noise", "away from street",
        "street noise", "road noise", "noise keeps me awake",
        "away from lift", "away from elevator"
    ))
    near_lift = any(phrase in text for phrase in (
        "near lift", "near the lift", "near elevator", "near the elevator"
    ))
    accessibility = any(phrase in text for phrase in (
        "wheelchair", "accessible", "step free", "step-free",
        "mobility access", "mobility assistance"
    ))
    adjacent = any(phrase in text for phrase in (
        "next door", "adjacent", "connecting rooms", "near family",
        "near each other", "rooms together"
    ))

    return {
        "quiet": quiet,
        "high_floor": high_floor,
        "minimum_floor": minimum_floor,
        "low_floor": low_floor,
        "near_lift": near_lift,
        "adjacent": adjacent,
        "accessibility": accessibility,
        "upgrade": upgrade
    }


def required_room_rank(booking):
    """Return the minimum room size, including a clear upgrade request."""
    requested = room_rank(booking.get("room_type", "single"))
    requirements = comment_requirements(booking_comment(booking))

    if requirements["upgrade"]:
        requested = min(3, requested + 1)

    return requested


def room_comment_score(booking, room):
    """
    Score preferences only when the room data actually
    exposes relevant information.
    """
    comment = booking_comment(booking)
    preferences = comment_requirements(comment)

    score = 0

    floor = room_floor(room)

    if preferences["high_floor"] or preferences["quiet"]:
       
        score += floor * 10

    if preferences["low_floor"]:
        score -= floor * 10

    
    searchable = " ".join(
        str(room.get(key, ""))
        for key in (
            "features",
            "description",
            "location",
            "notes",
            "view",
            "position"
        )
    ).lower()

    if preferences["quiet"]:
        if any(word in searchable for word in (
            "quiet", "courtyard", "soundproof"
        )):
            score += 100

        if any(word in searchable for word in (
            "noisy", "street", "lift", "elevator"
        )):
            score -= 100

    if preferences["near_lift"]:
        if "lift" in searchable or "elevator" in searchable:
            score += 100

    if preferences["adjacent"]:
        if any(word in searchable for word in ("adjacent", "connecting", "near family", "next door")):
            score += 100

    if preferences["accessibility"]:
        if "accessible" in searchable:
            score += 100

    return score


def suitable_room(booking, room):
    number = room_number(room)

    if number is None:
        return False

    if number in blocked_rooms:
        return False

    if not is_vacant(room):
        return False

    if not is_clean(room):
        return False

    if cleaner_present(room):
        return False

    actual_room_type = get_room_type(room)
    if actual_room_type is None:
        return False

    if room_rank(actual_room_type) < required_room_rank(booking):
        return False

    preferences = comment_requirements(booking_comment(booking))

    
    if preferences["minimum_floor"] is not None:
        if room_floor(room) < preferences["minimum_floor"]:
            return False

    if booking.get("step_free"):
        if room_floor(room) != 1:
            return False

    
    if preferences["accessibility"]:
        features = str(
            room.get("features", "")
        ).lower()

        if features and "accessible" not in features:
            return False

    return True


def choose_room(booking, rooms=None, exclude=None):
    rooms = rooms if rooms is not None else refresh_rooms()
    exclude = {str(x) for x in (exclude or set())}

    choices = []

    for room in rooms:
        number = room_number(room)

        if number is None:
            continue

        if str(number) in exclude:
            continue

        if not suitable_room(booking, room):
            continue

        actual_room_type = get_room_type(room)
        if actual_room_type is None:
            continue

        size = room_rank(actual_room_type)
        preference = room_comment_score(booking, room)

        # Avoid unnecessarily assigning a family room
        # when a smaller suitable room is available.
        choices.append((
            -preference,
            size,
            number
        ))

    if not choices:
        
        vacant = [room for room in rooms if is_vacant(room)]
        clean_vacant = [room for room in vacant if is_clean(room)]
        log.warning(
            "No suitable room for booking %s: vacant=%s, clean_vacant=%s, "
            "blocked=%s, required_type=%s. Check room type/floor/clean metadata.",
            booking.get("booking_id"),
            len(vacant),
            len(clean_vacant),
            len(blocked_rooms),
            required_room_rank(booking),
        )
        return None

    choices.sort()

    return choices[0][2]


def current_room_for_booking(booking, rooms):
    """Find the room currently occupied by this booking, if any."""
    assigned = booking.get("room")
    if assigned is not None:
        room = get_room(assigned, rooms)
        if room is not None and not is_vacant(room):
            return room

    guest = booking.get("guest")
    if isinstance(guest, dict):
        guest_name = guest.get("name") or guest.get("guest_name")
    else:
        guest_name = guest

    if guest_name:
        for room in rooms:
            occupant = room.get("occupied_by")
            if isinstance(occupant, dict):
                occupant_name = occupant.get("name") or occupant.get("guest")
            else:
                occupant_name = occupant
            if str(occupant_name).strip().lower() == str(guest_name).strip().lower():
                return room

    return None


def room_meets_booking_requirements(booking, room, rooms=None):
    """Check hard requirements and whether a free room better matches preferences."""
    if room is None:
        return False

    actual_type = get_room_type(room)
    if actual_type is None or room_rank(actual_type) < required_room_rank(booking):
        return False

    preferences = comment_requirements(booking_comment(booking))
    floor = room_floor(room)

    if preferences["minimum_floor"] is not None and floor < preferences["minimum_floor"]:
        return False
    if booking.get("step_free") and floor != 1:
        return False

    
    soft_request = any(preferences[key] for key in (
        "quiet", "high_floor", "low_floor", "near_lift", "adjacent"
    ))
    if soft_request and rooms is not None:
        current_score = room_comment_score(booking, room)
        current_number = room_number(room)
        better_scores = []
        for candidate in rooms:
            if room_number(candidate) == current_number:
                continue
            if suitable_room(booking, candidate):
                better_scores.append(room_comment_score(booking, candidate))
        if better_scores and max(better_scores) > current_score:
            return False

    return True


def move_booking_if_needed(booking_id, booking=None, request_text=""):
    """Move an already checked-in guest only when the current room is unsuitable."""
    key = str(booking_id)
    booking = booking or get_booking(booking_id)
    if not booking:
        return False

   
    if request_text:
        old_comment = booking_comment(booking)
        booking["comment"] = (old_comment + " | " + request_text).strip(" |")
        bookings_cache[key] = booking

    rooms = refresh_rooms(force=True)
    current_room = current_room_for_booking(booking, rooms)
    if current_room is None:
        return False

    current_number = room_number(current_room)
    if room_meets_booking_requirements(booking, current_room, rooms):
        pending_room_moves.pop(key, None)
        return True

    new_number = choose_room(booking, rooms, exclude={current_number})
    if new_number is None:
        pending_room_moves[key] = booking
        log.warning(
            "Guest %s needs a better room, but no suitable clean room is free yet.",
            key
        )
        return False

    result = api_post("/assign", {"booking_id": booking_id, "room": new_number})
    if result is None:
        pending_room_moves[key] = booking
        return False

    pending_room_moves.pop(key, None)
    log.info("Moved booking %s from room %s to better room %s", key, current_number, new_number)
    refresh_rooms(force=True)
    return True



def assign_booking(booking_id, booking=None):
    if booking_id is None:
        return False

    key = str(booking_id)
    if key in assigned_this_cycle:
        return False

    booking = booking or get_booking(booking_id)
    if not booking:
        log.warning("Booking not available: %s", booking_id)
        waiting_guests[key] = None
        return False

    comment = booking_comment(booking)
    if comment:
        log.info(
            "Booking %s guest request: %r; minimum room rank=%s",
            key, comment, required_room_rank(booking)
        )

    rooms = refresh_rooms(force=True)
    current_room = current_room_for_booking(booking, rooms)
    if current_room is not None:
        # Guest already has a room. Move only if a request makes it unsuitable.
        moved_or_ok = move_booking_if_needed(booking_id, booking)
        assigned_this_cycle.add(key)
        return moved_or_ok

    number = choose_room(booking, rooms)
    if number is None:
        waiting_guests[key] = booking
        log.warning(
            "No usable room for booking %s yet (minimum room rank=%s, request=%r)",
            key, required_room_rank(booking), comment
        )
        return False

    result = api_post("/assign", {"booking_id": booking_id, "room": number})
    if result is None:
        waiting_guests[key] = booking
        return False

    assigned_this_cycle.add(key)
    waiting_guests.pop(key, None)
    log.info("Assigned booking %s to room %s", key, number)
    refresh_rooms(force=True)
    return True


def retry_waiting_guests():
    if not waiting_guests:
        return

    # Retry in insertion order.
    for booking_id in list(waiting_guests.keys()):
        booking = waiting_guests.get(booking_id)

        if booking is None:
            waiting_guests.pop(booking_id, None)
            continue

        assign_booking(booking_id, booking)



def cleaner_count(rooms):
    return sum(
        1 for room in rooms
        if cleaner_present(room)
    )


def enqueue_cleaning(number, priority=False):
    if number is None:
        return

    if number in cleaning_started:
        return

    if number in cleaning_queue:
        if priority:
            cleaning_queue.remove(number)
            cleaning_queue.appendleft(number)
        return

    if priority:
        cleaning_queue.appendleft(number)
    else:
        cleaning_queue.append(number)


def collect_dirty_rooms():
    rooms = refresh_rooms(force=True)

    for room in rooms:
        number = room_number(room)

        if number is None:
            continue

        if not is_vacant(room):
            continue

        if is_clean(room):
            continue

        if cleaner_present(room):
            continue

        enqueue_cleaning(
            number,
            priority=(number in blocked_rooms)
        )


def start_cleaning_jobs():
    rooms = refresh_rooms(force=True)
    busy = cleaner_count(rooms)

    collect_dirty_rooms()

    while busy < CLEANER_LIMIT and cleaning_queue:
        number = cleaning_queue.popleft()

        if number in cleaning_started:
            continue

        if number not in {
            room_number(room) for room in rooms
        }:
            continue

        room = get_room(number, rooms)

        if room is None:
            continue

        if not is_vacant(room):
            continue

        if is_clean(room):
            continue

        if cleaner_present(room):
            continue

        result = api_post("/clean", {
            "room": number
        })

        if result is None:
            # Retry later rather than marking as started.
            cleaning_queue.appendleft(number)
            break

        cleaning_started[number] = time.monotonic()
        busy += 1

        log.info("Cleaning started: room %s", number)

        rooms = refresh_rooms(force=True)



def enqueue_repair(number):
    if number is None:
        return

    if number in repair_started:
        return

    if number not in repair_queue:
        repair_queue.append(number)


def process_repair_queue():
    global repair_busy

    if repair_busy:
        return

    if not repair_queue:
        return

    number = repair_queue[0]

    result = api_post("/repair", {
        "room": number
    })

    if result is None:
        return

    repair_queue.popleft()

    repair_started[number] = time.monotonic()
    repair_busy = True

    log.info("Repair started: room %s", number)

TOPIC_WORDS = {
    "room_problem": (
        "broken", "not working", "doesn't work",
        "does not work", "malfunction", "leaking",
        "leak", "blocked", "fault", "stopped working",
        "no hot water", "air conditioning", "ac not working"
    ),

    "noise": (
        "noise", "noisy", "loud", "party",
        "disturbance", "music", "shouting"
    ),

    "late_arrival": (
        "late arrival", "arrive late", "arriving late",
        "after midnight", "late check-in", "delayed flight"
    ),

    "early_checkin": (
        "early check", "check in early",
        "before check-in", "early arrival"
    ),

    "refund": (
        "refund", "money back", "reimburse",
        "reimbursement", "charge back", "charged twice"
    ),

    "lost_property": (
        "lost", "left behind", "missing item",
        "forgot", "misplaced", "lost property"
    ),

    "safety": (
        "hurt", "injury", "injured", "unsafe",
        "danger", "fire", "smoke", "emergency",
        "gas leak", "medical", "electric shock",
        "threat", "harassment", "violence"
    )
}


def classify_message(message):
    text = str(message or "").lower()

    topics = []

    for topic, words in TOPIC_WORDS.items():
        if any(word in text for word in words):
            topics.append(topic)

    if not topics:
        topics.append("question")

    return topics


def create_reply(topics):
    if "safety" in topics:
        return (
            "Thank you for alerting us. Your safety is our priority. "
            "We are escalating this matter to the manager and requesting "
            "immediate assistance from the appropriate team. Please contact "
            "reception immediately if you are in danger."
        )

    if "refund" in topics:
        return (
            "Thank you for contacting us. We have forwarded your refund "
            "request to the manager for review. The manager will assess "
            "your request and confirm the outcome. We cannot promise "
            "a refund before that decision."
        )

    if "room_problem" in topics:
        return (
            "We apologise for the inconvenience. We have logged your "
            "room issue and requested assistance from our maintenance "
            "team. Please contact reception immediately if the issue "
            "creates a safety concern."
        )

    if "noise" in topics:
        return (
            "We apologise for the disturbance. We have notified our "
            "team and asked them to investigate and resolve the issue."
        )

    if "lost_property" in topics:
        return (
            "Thank you for informing us. We will check with our team "
            "and follow up regarding your missing property."
        )

    if "late_arrival" in topics:
        return (
            "Thank you for informing us. We have noted your expected "
            "late arrival. Please contact reception if your arrival "
            "time changes."
        )

    if "early_checkin" in topics:
        return (
            "Thank you for your request. Early check-in depends on "
            "room availability. Our reception team can confirm this "
            "closer to your arrival."
        )

    return (
        "Thank you for your message. We have received your request "
        "and our front desk team will be happy to assist you."
    )


def is_room_request(text):
    requirements = comment_requirements(text)
    return any(requirements[key] for key in (
        "quiet", "high_floor", "minimum_floor", "low_floor",
        "near_lift", "adjacent", "accessibility", "upgrade"
    ))


def handle_message(event):
    data = event.get("data", {})

    message_id = data.get("message_id")
    booking_id = data.get("booking_id")
    message = data.get("text", "")

    if message_id is None:
        return

    message_key = str(message_id)

    if message_key in answered_messages:
        return

    topics = classify_message(message)

    safety = "safety" in topics
    refund = "refund" in topics
    escalate = safety or refund

    message_text = str(message or "")
    message_requirements = comment_requirements(message_text)
    room_request = is_room_request(message_text)
    if booking_id is not None and room_request:
        booking = get_booking(booking_id)
        if booking:
            moved = move_booking_if_needed(
                booking_id, booking, request_text=message_text
            )
            if moved:
                log.info("Handled bigger-room request for booking %s", booking_id)
            else:
                log.info("Bigger-room request queued for booking %s", booking_id)

    if "room_problem" in topics and booking_id is not None:
        booking = get_booking(booking_id)

        if booking:
            number = booking.get("room")

            if number is not None:
                enqueue_repair(int(number))

    if room_request:
        reply = (
            "Thank you for letting us know. We have noted your room preference. "
            "We are checking availability and will arrange a suitable room if one is available."
        )
    else:
        reply = create_reply(topics)

    result = api_post("/reply", {
        "message_id": message_id,
        "text": reply,
        "topics": topics,
        "escalate": escalate
    })

    if result is not None:
        answered_messages.add(message_key)
        log.info("Answered message %s", message_key)


# ============================================================
# MANAGER NOTICE
# ============================================================

def extract_room_numbers(text):
    """
    Handles examples such as:
    room 104
    rooms 104 and 302
    rooms 104, 302 and 305
    """
    text = str(text or "").lower()

    found = set()

    patterns = [
        r"\brooms?\b\s*((?:\d{3}\s*(?:,|and|&)?\s*)+)",
        r"\b(\d{3})\s*(?:and|&|,)\s*(\d{3})\b"
    ]

    for pattern in patterns:
        for match in re.finditer(pattern, text):
            for number in re.findall(r"\d{3}", match.group(0)):
                value = int(number)

                if 101 <= value <= 405:
                    if value // 100 in (1, 2, 3, 4):
                        found.add(value)

    # Catch a single room number too.
    for number in re.findall(
        r"\broom\s+(\d{3})\b",
        text
    ):
        value = int(number)

        if value // 100 in (1, 2, 3, 4):
            found.add(value)

    return found


def parse_notice_deadline(text):
    """
    Recognizes clock deadlines such as 16:59 or 4:30 pm.
    The API hotel clock remains authoritative.
    """
    text = str(text or "").lower()

    match = re.search(
        r"\b(\d{1,2}):(\d{2})\s*(am|pm)?\b",
        text
    )

    if not match:
        return None

    hour = int(match.group(1))
    minute = int(match.group(2))
    suffix = match.group(3)

    if suffix == "pm" and hour < 12:
        hour += 12

    if suffix == "am" and hour == 12:
        hour = 0

    if hour > 23 or minute > 59:
        return None

    return hour * 60 + minute


def notice_requires_cleaning(text):
    text = str(text or "").lower()

    return any(word in text for word in (
        "clean", "cleaned", "cleanliness"
    ))


def notice_requires_empty(text):
    text = str(text or "").lower()

    return any(word in text for word in (
        "empty", "vacant", "clear", "evacuate",
        "unoccupied", "no guests"
    ))


def handle_notice(event):
    data = event.get("data", {})
    text = str(data.get("text", ""))

    log.warning("MANAGER NOTICE: %s", text)

    targets = extract_room_numbers(text)

    if not targets:
        log.error(
            "Notice contains no identifiable room numbers. "
            "Manager review required: %s",
            text
        )
        return

    deadline = parse_notice_deadline(text)

    for number in targets:
        blocked_rooms.add(number)

        if deadline is not None:
            notice_deadlines[number] = deadline

    # Move occupants only when the notice requires rooms empty.
    if notice_requires_empty(text):
        prepare_notice_rooms(targets)

    # Prioritize the required rooms in the cleaning queue.
    if notice_requires_cleaning(text):
        rooms = refresh_rooms(force=True)

        for number in targets:
            room = get_room(number, rooms)

            if room is None:
                log.error("Notice room not found: %s", number)
                continue

            if not is_vacant(room):
                log.error(
                    "Notice room is still occupied: %s",
                    number
                )
                continue

            if not is_clean(room):
                enqueue_cleaning(number, priority=True)

    start_cleaning_jobs()


def prepare_notice_rooms(targets):
    """
    Move current occupants only when the notice requires it.
    Use current room occupancy as the primary source.
    """
    rooms = refresh_rooms(force=True)

    for target in sorted(targets):
        room = get_room(target, rooms)

        if room is None:
            continue

        occupant = room.get("occupied_by")

        if is_vacant(room):
            continue

        booking = None

        # Find the booking corresponding to the actual occupant.
        for candidate in bookings_cache.values():
            candidate_room = candidate.get("room")

            if str(candidate_room) == str(target):
                status = str(
                    candidate.get("status", "")
                ).lower()

                if status not in (
                    "cancelled", "checked_out", "completed"
                ):
                    booking = candidate
                    break

        if booking is None:
            refresh_bookings(force=True)

            for candidate in bookings_cache.values():
                if str(candidate.get("room")) == str(target):
                    status = str(
                        candidate.get("status", "")
                    ).lower()

                    if status not in (
                        "cancelled", "checked_out", "completed"
                    ):
                        booking = candidate
                        break

        if booking is None:
            log.error(
                "Cannot safely identify occupant %s in room %s",
                occupant,
                target
            )
            continue

        new_room = choose_room(
            booking,
            refresh_rooms(force=True),
            exclude={target}
        )

        if new_room is None:
            log.error(
                "No suitable relocation room for booking %s",
                booking.get("booking_id")
            )
            continue

        result = api_post("/assign", {
            "booking_id": booking["booking_id"],
            "room": new_room
        })

        if result is not None:
            log.info(
                "Notice relocation: %s -> %s",
                target,
                new_room
            )

    refresh_rooms(force=True)

    # Confirm that restricted rooms are vacant before cleaning.
    for target in targets:
        room = get_room(
            target,
            refresh_rooms(force=True)
        )

        if room is None:
            continue

        if not is_vacant(room):
            log.error(
                "Notice requirement not yet met: room %s occupied",
                target
            )


def update_booking_from_event(event):
    """
    Keep the local booking cache current from event payloads.

    /bookings is refreshed only once per hotel hour and may be stale.
    booking.created commonly contains the booking fields directly in
    event.data, not inside a nested "booking" object.
    """
    data = event.get("data", {})
    if not isinstance(data, dict):
        return

    booking_data = data.get("booking")

    if isinstance(booking_data, dict):
        booking_data = dict(booking_data)
    else:
       
        booking_data = {
            key: value for key, value in data.items()
            if key not in ("event_id", "occurred_at", "type")
        }

 
    changes = data.get("changes")
    if isinstance(changes, dict):
        booking_data.update(changes)

    booking_id = (
        booking_data.get("booking_id")
        if isinstance(booking_data, dict) else None
    )
    if booking_id is None:
        booking_id = data.get("booking_id")

    if booking_id is None:
        return

    key = str(booking_id)
    if not isinstance(booking_data, dict):
        booking_data = {}

 
    merged = dict(bookings_cache.get(key, {}))
    merged.update(booking_data)
    merged["booking_id"] = booking_id

    useful_fields = (
        "room_type", "comment", "comments", "special_requests",
        "step_free", "children", "guest", "arrival_time"
    )
    has_booking_details = any(field in merged for field in useful_fields)

    if len(merged) > 1:
        bookings_cache[key] = merged

    if not has_booking_details:
        
        refresh_bookings(force=True)

    return booking_id


def handle_event(event):
    global repair_busy

    event_type = event.get("type")
    data = event.get("data", {})

    if event_type in (
        "booking.created",
        "booking.changed"
    ):
        update_booking_from_event(event)

        nested_booking = data.get("booking")
        booking_id = data.get("booking_id")
        if booking_id is None and isinstance(nested_booking, dict):
            booking_id = nested_booking.get("booking_id")

        if booking_id is not None:
            booking = get_booking(booking_id)

            if booking:
                bookings_cache[str(booking_id)] = booking
                comment = booking_comment(booking)
                if comment:
                    log.info(
                        "Booking %s comment captured: %r | required_room_rank=%s",
                        booking_id, comment, required_room_rank(booking)
                    )
                # If the guest is already in a room, enforce any new request now.
                move_booking_if_needed(booking_id, booking)

    elif event_type == "booking.cancelled":
        booking_id = data.get("booking_id")

        if booking_id is not None:
            bookings_cache.pop(str(booking_id), None)
            waiting_guests.pop(str(booking_id), None)
            pending_room_moves.pop(str(booking_id), None)

    elif event_type == "guest.arrived":
        booking_id = data.get("booking_id")
        nested_booking = data.get("booking")
        if booking_id is None and isinstance(nested_booking, dict):
            booking_id = nested_booking.get("booking_id")

        if booking_id is not None:
            update_booking_from_event(event)

            booking = get_booking(booking_id)

            if booking:
                assign_booking(booking_id, booking)
            else:
                waiting_guests[str(booking_id)] = None

    elif event_type == "guest.checked_out":
        number = data.get("room")

        if number is not None:
            try:
                enqueue_cleaning(int(number))
            except (ValueError, TypeError):
                pass

        log.info(
            "Guest checked out: %s",
            data.get("booking_id")
        )

    elif event_type == "message.received":
        handle_message(event)

    elif event_type == "cleaning.finished":
        number = data.get("room")

        if number is not None:
            try:
                number = int(number)
                cleaning_started.pop(number, None)

                log.info("Cleaning finished: %s", number)

                if number in blocked_rooms:
                    refresh_rooms(force=True)

            except (ValueError, TypeError):
                pass

    elif event_type == "repair.finished":
        number = data.get("room")

        if number is not None:
            try:
                repair_started.pop(int(number), None)
            except (ValueError, TypeError):
                pass

        repair_busy = False

        log.info("Repair completed: %s", number)

    elif event_type == "notice":
        handle_notice(event)


def reconcile_room_state():
    """
    Use the live room snapshot to recover from missed events.
    """
    rooms = refresh_rooms(force=True)

    active_cleaning = set()
    active_repairs = set()

    for room in rooms:
        number = room_number(room)

        if number is None:
            continue

        if cleaner_present(room):
            active_cleaning.add(number)

        if is_vacant(room) and not is_clean(room):
            enqueue_cleaning(
                number,
                priority=(number in blocked_rooms)
            )

   
    for number in list(cleaning_started):
        room = get_room(number, rooms)

        if room is None:
            cleaning_started.pop(number, None)
            continue

        if is_clean(room):
            cleaning_started.pop(number, None)

    
    for number in active_cleaning:
        cleaning_started.setdefault(
            number,
            time.monotonic()
        )

    return rooms


def process_waiting_guests():
    """Keep retrying every arrival until a suitable room is assigned or booking ends."""
    if not waiting_guests:
        return

    for booking_id in list(waiting_guests.keys()):
        booking = waiting_guests.get(booking_id)
        if booking is None:
            booking = get_booking(booking_id)
        if not booking:
            continue

        status = str(booking.get("status", "")).lower()
        if status in ("cancelled", "checked_out", "completed", "left", "departed"):
            waiting_guests.pop(booking_id, None)
            continue

        
        assigned_this_cycle.discard(str(booking_id))
        assign_booking(booking_id, booking)



def fetch_events():
    global event_cursor

    result = api_get(
        "/events",
        params={"after": event_cursor}
    )

    events = extract_list(result, "events")

    # Prefer the server-provided cursor.
    if isinstance(result, dict):
        next_cursor = result.get(
            "next_after",
            result.get("after")
        )

        if next_cursor is not None:
            event_cursor = next_cursor

        elif events:
            last_id = events[-1].get("event_id")

            if last_id is not None:
                event_cursor = last_id

    return events


def run_operations():
    reconcile_room_state()

    start_cleaning_jobs()
    process_repair_queue()

    process_pending_room_moves()
    process_waiting_guests()


def process_pending_room_moves():
    """Retry requested room upgrades as soon as a clean suitable room opens."""
    for booking_id in list(pending_room_moves.keys()):
        booking = pending_room_moves.get(booking_id)
        if booking is None:
            booking = get_booking(booking_id)
        if not booking:
            continue
        move_booking_if_needed(booking_id, booking)


def main():
    global repair_busy

    log.info("Azzur Hotels autonomous manager started.")

    refresh_rooms(force=True)
    refresh_bookings(force=True)

    while True:
        try:
            status = api_get("/status")
            hotel_time(status)

            if status.get("finished") is True:
                log.info("HOTEL DAY FINISHED.")
                break

            assigned_this_cycle.clear()

            events = fetch_events()

            for event in events:
                event_id = event.get("event_id")

                if event_id is not None:
                    if str(event_id) in processed_events:
                        continue

                try:
                    handle_event(event)

                    if event_id is not None:
                        processed_events.add(str(event_id))

                except Exception:
                    log.exception(
                        "Failed to process event: %s",
                        event
                    )

                    # Do not mark failed events as processed.
                    continue

            run_operations()

            time.sleep(POLL_INTERVAL)

        except requests.RequestException:
            log.exception("Temporary API connection failure.")
            time.sleep(2)

        except Exception:
            log.exception("Unexpected manager error.")
            time.sleep(1)


if __name__ == "__main__":
    try:
        main()

    except KeyboardInterrupt:
        log.info("Manager stopped by user.")

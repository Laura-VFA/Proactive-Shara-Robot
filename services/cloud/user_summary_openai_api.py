"""
User memory summary.

The flow of summarize_user_profile is:

  1. The model receives the current memory + the new messages, and answers ONLY with a list of operations
     (ADD / UPDATE / DELETE / NOOP) - Based on mem0 https://arxiv.org/abs/2504.19413. It never rewrites the whole memory.
  2. `apply_operations` applies those operations in code, skipping the invalid ones one by one.
  3. `prune_summary` forgets by time (expired events / topics) and `archive_memories` keeps what was forgotten.

Memory structure (see `empty_summary`):
  profile -> stable data: name, personal_info, relationships, preferences, life_and_routine
  portrait -> personality_traits, emotional_state, communication_style
  ongoing_topics -> open situations with a status ("dolor de espalda": improving)
  recent_events -> things that happened on a date ("Jugó a Magic con amigos")
"""

import copy
import json
import logging

from datetime import datetime
from openai import OpenAI

from .utils import load_json, save_json

client = OpenAI(timeout=240, max_retries=2)  # 4 min per attempt; transient errors are retried by the client
logger = logging.getLogger("UserSummaryUpdater")
ops_logger = logging.getLogger("SummaryOperations")  # Own log file (logs/summary_operations.log), see files/logging.conf


DEFAULT_PROMPT_FILE = "files/summary_prompt.txt"
ARCHIVE_FILE = "files/memory/archived_memories.json"  # Expired events/topics are moved here instead of being deleted -- JUST FOR TESTING PURPOSES --

DATE_FORMAT = "%d-%m-%Y"

# Forgetting policy (applied by code after the model operations)
EVENT_TTL_DAYS = {"low": 7, "medium": 30, "high": None}  # days since the event was last mentioned; None = never expires
IMPORTANCE_RANK = {"low": 0, "medium": 1, "high": 2}
MAX_EVENTS = 50  # Safety ceiling for low/medium events (context size). "high" events are never limited
TOPIC_TTL_DAYS = 30  # days without being mentioned before an open topic is forgotten
RESOLVED_TOPIC_TTL_DAYS = 7  # same, for topics with status "resolved"
TOPIC_STATUSES = {"active", "improving", "worsening", "pending", "resolved"}

# Memory sections and how operations address them
SCALAR_FIELDS = {"profile": {"name"}, "portrait": {"emotional_state", "communication_style"}}  # id = field name
DICT_SECTIONS = {"profile.personal_info", "profile.preferences.favorites"}  # id = key
STRING_LISTS = {"profile.preferences.hobbies", "profile.preferences.dislikes", "profile.life_and_routine", "portrait.personality_traits"}  # id = exact text
ITEM_LISTS = {  # id = item id
    "profile.relationships": ("rl", {"relation", "name", "note"}),
    "ongoing_topics": ("tp", {"topic", "status", "since", "last_mentioned", "note", "follow_up"}),
    "recent_events": ("ev", {"date", "last_mentioned", "note", "importance"}),
}


# Load prompt from file
def load_prompt(filename=DEFAULT_PROMPT_FILE):
    with open(filename, "r", encoding="utf-8") as file:
        return file.read().strip()

summary_prompt = load_prompt()


def empty_summary():
    """Memory of a user we know nothing about. It is also the template of the structure every memory must follow."""
    return {
        "last_updated": "",
        "profile": {
            "name": "",
            "personal_info": {},
            "relationships": [],
            "preferences": {"favorites": {}, "hobbies": [], "dislikes": []},
            "life_and_routine": [],
        },
        "portrait": {"personality_traits": [], "emotional_state": "", "communication_style": ""},
        "ongoing_topics": [],
        "recent_events": [],
    }


# ---------------------------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------------------------
def _parse_date(value):
    """Convert "07-12-2026" (or "07-12-2026 10:14", only the first 10 characters count) to a datetime. None if it is not a valid date."""
    parsed = None
    try:
        parsed = datetime.strptime(str(value).strip()[:10], DATE_FORMAT)
    except ValueError:
        pass
    return parsed


def _valid_date(value, default):
    """Return the date as "DD-MM-YYYY" if it is valid, otherwise `default`.
    Example: _valid_date("ayer", "07-12-2026") -> "07-12-2026"  (the model wrote a non-date)"""
    return str(value).strip()[:10] if _parse_date(value) else default


def _get_container(summary, path):
    """Walk the summary following a dotted path and return what is there (a dict or a list).
    Example: _get_container(summary, "profile.preferences.hobbies") -> summary["profile"]["preferences"]["hobbies"]"""
    node = summary
    for key in path.split("."):
        node = node[key]
    return node


def _merge_defaults(default, value):
    """Keep only the known structure, filling missing parts with defaults.
    Keys that are not in the template are dropped, and a value of the wrong type is replaced by the default.
    Example: _merge_defaults({"a": [], "b": ""}, {"a": [1], "x": 5}) -> {"a": [1], "b": ""}"""
    if isinstance(default, dict) and default:
        value = value if isinstance(value, dict) else {}
        merged = {key: _merge_defaults(sub_default, value.get(key)) for key, sub_default in default.items()}
    else:
        merged = copy.deepcopy(value) if isinstance(value, type(default)) else copy.deepcopy(default)

    return merged


def _next_id(prefix, items):
    """Next free id for a list: highest number in use + 1, so ids of deleted entries are never reused while a higher one exists.
    Example: _next_id("ev", [{"id": "ev_001"}, {"id": "ev_004"}]) -> "ev_005"; for an empty list -> "ev_001" """
    numbers = [int(item["id"][len(prefix) + 1:]) for item in items if str(item.get("id", "")).startswith(f"{prefix}_") and item["id"][len(prefix) + 1:].isdigit()]
    return f"{prefix}_{max(numbers, default=0) + 1:03d}"


def _as_text(value):
    """Return the value as clean text. Raises ValueError if it is empty (the operation will be skipped)."""
    text = str(value).strip() if value is not None else ""
    if not text:
        raise ValueError("empty value")
    return text


def normalize_summary(summary):
    """Return a summary with the current structure, filling missing parts with defaults."""
    return _merge_defaults(empty_summary(), summary if isinstance(summary, dict) else {})


# ---------------------------------------------------------------------------------------------
# Items of the ITEM_LISTS sections
# ---------------------------------------------------------------------------------------------
def _complete_topic(item, today):
    if not str(item.get("topic", "")).strip():
        raise ValueError("topic is required")
    if item.setdefault("status", "active") not in TOPIC_STATUSES:
        raise ValueError(f"invalid status {item['status']}")
    item["last_mentioned"] = _valid_date(item.get("last_mentioned"), today)
    item["since"] = _valid_date(item.get("since"), item["last_mentioned"])
    item["note"] = str(item.get("note", "")).strip()
    item["follow_up"] = bool(item.get("follow_up", False))


def _complete_event(item, today):
    if not str(item.get("note", "")).strip():
        raise ValueError("note is required")
    item["date"] = _valid_date(item.get("date"), today)
    item["last_mentioned"] = _valid_date(item.get("last_mentioned"), item["date"])
    if item.get("importance") not in IMPORTANCE_RANK:
        item["importance"] = "medium"


def _complete_relationship(item):
    for field in ("relation", "name", "note"):
        item[field] = str(item.get(field, "")).strip()


def _complete_item(section, item, today):
    """Fill defaults and sanitize an item of an ITEM_LISTS section. Raises ValueError if it is not valid.
    The model may leave fields out or write them badly; this makes the stored item always complete.
    Example (recent_events): {"note": "Jugó a Magic"} on 07-12-2026
        -> {"note": "Jugó a Magic", "date": "07-12-2026", "last_mentioned": "07-12-2026", "importance": "medium"}"""
    if section == "ongoing_topics":
        _complete_topic(item, today)
    elif section == "recent_events":
        _complete_event(item, today)
    else:  # profile.relationships
        _complete_relationship(item)

    return item


def _add_item(container, section, prefix, allowed_fields, value, today):
    if not isinstance(value, dict):
        raise ValueError("value must be an object")

    item = {key: val for key, val in value.items() if key in allowed_fields}  # ignore fields the model invented
    item = _complete_item(section, item, today)
    item["id"] = _next_id(prefix, container)  # the id is always assigned by code, never by the model
    container.append(item)


def _update_item(item, section, allowed_fields, value, today):
    if not isinstance(value, dict):
        raise ValueError("value must be an object")

    # Partial update: start from the current item and overwrite only the fields the model sent.
    # Note that a field is replaced as a whole: a new "note" does not append to the old one.
    candidate = {**item, **{key: val for key, val in value.items() if key in allowed_fields}}
    item.update(_complete_item(section, candidate, today))


# ---------------------------------------------------------------------------------------------
# Operations (one function per kind of section, see the constants at the top)
# ---------------------------------------------------------------------------------------------
def _apply_scalar_operation(summary, section, kind, target, value):
    """e.g. portrait.emotional_state: UPDATE overwrites it, DELETE empties it"""
    if target not in SCALAR_FIELDS[section]:
        raise ValueError(f"unknown field '{target}'")
    _get_container(summary, section)[target] = "" if kind == "DELETE" else _as_text(value)


def _apply_dict_operation(summary, section, kind, target, value):
    """e.g. favorites: ADD and UPDATE both set the key, DELETE removes it"""
    container = _get_container(summary, section)
    if not target:
        raise ValueError("missing id")

    if kind == "DELETE":
        container.pop(target)
    else:
        container[target] = _as_text(value)


def _apply_string_list_operation(summary, section, kind, target, value):
    """e.g. hobbies: entries have no id, so UPDATE / DELETE need their EXACT text as id"""
    container = _get_container(summary, section)

    if kind == "ADD":
        text = _as_text(value)
        if text not in container:  # never duplicate an identical text
            container.append(text)
    elif kind == "UPDATE":
        container[container.index(target)] = _as_text(value)
    else:
        container.remove(target)


def _apply_item_list_operation(summary, section, kind, target, value, today):
    """e.g. recent_events: list of objects, each with an id like "ev_003" """
    prefix, allowed_fields = ITEM_LISTS[section]
    container = _get_container(summary, section)

    if kind == "ADD":
        _add_item(container, section, prefix, allowed_fields, value, today)
    else:
        # UPDATE / DELETE: look for the existing entry by id
        item = next((i for i in container if i["id"] == target), None)
        if item is None:
            raise KeyError(f"id '{target}' not found in {section}")

        if kind == "DELETE":
            container.remove(item)
        else:
            _update_item(item, section, allowed_fields, value, today)


def _apply_operation(summary, operation, today):
    """Apply ONE operation to the summary (in place). Raises KeyError / ValueError if it is invalid; the caller skips it.

    An operation has the form {"op": "ADD|UPDATE|DELETE|NOOP", "section": ..., "id": ..., "value": ..., "reason": ...}.
    Examples:
      {"op": "ADD", "section": "recent_events", "value": {"note": "Jugó a Magic", "importance": "medium"}}  -> new event, id assigned here
      {"op": "UPDATE", "section": "ongoing_topics", "id": "tp_003", "value": {"status": "improving"}}  -> only the given fields change
      {"op": "DELETE", "section": "profile.preferences.favorites", "id": "color"}  -> remove that key
      {"op": "NOOP", "reason": "ya está recogido"}  -> nothing happens
    """
    kind = str(operation.get("op", "")).upper()
    if kind not in ("ADD", "UPDATE", "DELETE", "NOOP"):
        raise ValueError(f"unknown op '{kind}'")

    if kind != "NOOP":
        section, target, value = operation.get("section"), operation.get("id"), operation.get("value")

        # One branch per kind of section (see the constants at the top)
        if section in SCALAR_FIELDS:
            _apply_scalar_operation(summary, section, kind, target, value)
        elif section in DICT_SECTIONS:
            _apply_dict_operation(summary, section, kind, target, value)
        elif section in STRING_LISTS:
            _apply_string_list_operation(summary, section, kind, target, value)
        elif section in ITEM_LISTS:
            _apply_item_list_operation(summary, section, kind, target, value, today)
        else:
            raise ValueError(f"unknown section '{section}'")


def apply_operations(summary, operations, today, username=""):
    """Apply the model operations to the summary, in order. Invalid operations are skipped one by one
    (and written to the operations log), so one model mistake never blocks the rest.
    Example: [ADD favorite, UPDATE "ev_999" (does not exist), ADD event] -> the 1st and 3rd are applied, the 2nd is skipped."""
    for operation in operations:
        try:
            _apply_operation(summary, operation, today)
        except (KeyError, ValueError, TypeError, AttributeError) as e:
            ops_logger.warning(f"[{username}] Operation skipped ({type(e).__name__}: {e}) :: {json.dumps(operation, ensure_ascii=False)}")


# ---------------------------------------------------------------------------------------------
# Forgetting
# ---------------------------------------------------------------------------------------------
def _age_days(item, fields, now):
    """Days since the most recent of the given date fields of an item (0 if none is a valid date).
    Example: item {"date": "01-11-2026", "last_mentioned": "05-12-2026"}, fields ("date", "last_mentioned"), now 07-12-2026 -> 2"""
    dates = [d for d in (_parse_date(item.get(field)) for field in fields) if d]
    return (now - max(dates)).days if dates else 0


def _split_expired_events(events, now, username):
    """Events that expired by age (the time counts from the latest of "date" and "last_mentioned").
    Returns (kept events, removed entries)."""
    kept, removed = [], []

    for event in events:
        ttl = EVENT_TTL_DAYS[event["importance"]]
        if ttl is not None and _age_days(event, ("date", "last_mentioned"), now) > ttl:
            ops_logger.info(f"[{username}] Event expired :: {json.dumps(event, ensure_ascii=False)}")
            removed.append({"kind": "event", "reason": "expired", "item": event})
        else:
            kept.append(event)

    return kept, removed


def _cap_events(events, now, username):
    """Cap on the number of events. It only applies to low/medium: "high" events (life milestones) are never dropped.
    Returns (kept events, removed entries)."""
    removed = []
    milestones = [e for e in events if e["importance"] == "high"]
    others = [e for e in events if e["importance"] != "high"]

    if len(others) > MAX_EVENTS:  # Keep the most important, then the most recent
        others.sort(key=lambda e: (IMPORTANCE_RANK[e["importance"]], _age_days(e, ("date", "last_mentioned"), now) * -1), reverse=True)
        for event in others[MAX_EVENTS:]:
            ops_logger.info(f"[{username}] Event dropped (limit {MAX_EVENTS}) :: {json.dumps(event, ensure_ascii=False)}")
            removed.append({"kind": "event", "reason": "limit", "item": event})
        others = others[:MAX_EVENTS]

    return milestones + others, removed


def _split_stale_topics(topics, now, username):
    """Topics that were not mentioned for too long (resolved ones go first). Returns (kept topics, removed entries)."""
    kept, removed = [], []

    for topic in topics:
        ttl = RESOLVED_TOPIC_TTL_DAYS if topic["status"] == "resolved" else TOPIC_TTL_DAYS
        if _age_days(topic, ("last_mentioned",), now) > ttl:
            ops_logger.info(f"[{username}] Topic expired :: {json.dumps(topic, ensure_ascii=False)}")
            removed.append({"kind": "topic", "reason": "expired", "item": topic})
        else:
            kept.append(topic)

    return kept, removed


def prune_summary(summary, now, username=""):
    """Forget by age: events expire according to their importance, stale topics are removed, events are capped.
    Returns the removed entries as [{"kind", "reason", "item"}] so they can be archived.
    Example, with now = 07-12-2026:
      - "low" event last mentioned 20-11-2026 (17 days > 7)  -> removed, reason "expired"
      - "medium" event last mentioned 02-12-2026 (5 days <= 30)  -> kept
      - "high" event from 18-11-2026 -> kept, "high" never expires
      - "resolved" topic last mentioned 20-11-2026 (17 days > 7) -> removed, reason "expired"
    """
    # 1. Events that expired by age (the time counts from the latest of "date" and "last_mentioned")
    events, expired_events = _split_expired_events(summary["recent_events"], now, username)

    # 2. Cap on the number of events. It only applies to low/medium: "high" events (life milestones) are never dropped
    events, dropped_events = _cap_events(events, now, username)
    summary["recent_events"] = sorted(events, key=lambda e: _parse_date(e["date"]) or now)  # keep them in chronological order

    # 3. Topics that were not mentioned for too long (resolved ones go first)
    summary["ongoing_topics"], stale_topics = _split_stale_topics(summary["ongoing_topics"], now, username)

    return expired_events + dropped_events + stale_topics


def archive_memories(username, removed, today, filename=ARCHIVE_FILE):
    """Keep the forgotten events and topics in a separate file, out of the context loaded by the robot.
    Example of what is stored in the file:
      {"Laura": [{"kind": "event", "reason": "expired", "item": {...the removed event...}, "archived_on": "07-12-2026"}]}
    """
    if removed:
        try:
            archive = load_json(filename, {})
            archive.setdefault(username, []).extend({**entry, "archived_on": today} for entry in removed)
            save_json(filename, archive)
        except Exception as e:  # The archive must never break the summary update
            logger.warning(f"Could not archive {len(removed)} forgotten memories for {username}. {str(e)}")


# ---------------------------------------------------------------------------------------------
# Model request
# ---------------------------------------------------------------------------------------------
def _format_message(message):
    """Compact ONE stored message. Returns None when it has to be skipped (malformed or a proactive turn without user input)."""
    formatted = None

    try:
        data = json.loads(message["content"])
        malformed = False
    except (json.JSONDecodeError, TypeError):
        malformed = True  # Skip malformed messages

    if not malformed:
        if message["role"] == "user":
            if data.get("user_input"):  # Skip empty inputs (proactive question triggers)
                formatted = {"date": data.get("timestamp"), "user": data["user_input"]}
        else:
            formatted = {"robot": data.get("response")}

    return formatted


def format_messages(messages):
    """Compact stored messages, dropping the context_data noise.
    Example:
      stored: {"role": "user", "content": "{\\"username\\": \\"Laura\\", \\"proactive_question\\": \\"\\", \\"user_input\\": \\"Hola\\", \\"timestamp\\": \\"07-12-2026 10:14\\"}"}
      result: {"date": "07-12-2026 10:14", "user": "Hola"}
    Robot messages keep only their text ({"robot": "..."}) and proactive turns without user input are dropped."""
    formatted = (_format_message(message) for message in messages)
    return [entry for entry in formatted if entry is not None]


def _request_operations(payload):
    """Ask the model for the memory operations. Returns (full result, list of operations)."""
    response = client.chat.completions.create(
        model="gpt-6-sol", # or gpt-6-luna with high reasoning
        response_format={"type": "json_object"},
        reasoning_effort="medium",
        messages=[
            {"role": "developer", "content": summary_prompt},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ],
    )

    result = json.loads(response.choices[0].message.content)
    operations = result["operations"]

    if not isinstance(operations, list):
        raise ValueError("Invalid operations structure")

    return result, operations


def _log_model_decisions(username, result, operations):
    """Log what the model decided before applying it (logs/summary_operations.log)"""
    ops_logger.info(f"[{username}] Extracted facts :: {json.dumps(result.get('extracted_facts'), ensure_ascii=False)}")
    for operation in operations:
        ops_logger.info(f"[{username}] Operation :: {json.dumps(operation, ensure_ascii=False)}")


def summarize_user_profile(username, previous_summary, current_messages):
    """Return the updated user summary. Raises an exception on any failure,
    so the caller can keep the conversations for a later retry.

    Example: summarize_user_profile("Laura", summary_of_yesterday, messages_of_today)
      1. the model gets the current memory (with ids) + today's messages
      2. it answers {"extracted_facts": [...], "operations": [{"op": "UPDATE", "section": "ongoing_topics", "id": "tp_003", ...}]}
      3. the operations are applied, old stuff is forgotten / archived, and the new memory is returned
    """

    now = datetime.now()
    today = now.strftime(DATE_FORMAT)

    summary = normalize_summary(previous_summary)  # the model sees (and the code edits) a complete structure
    payload = {
        "today_date": today,
        "username": username,
        "current_summary": summary,
        "conversations": format_messages(current_messages),
    }

    result, operations = _request_operations(payload)
    _log_model_decisions(username, result, operations)

    apply_operations(summary, [op for op in operations if isinstance(op, dict)], today, username)
    removed = prune_summary(summary, now, username)  # forget by time AFTER the model operations, so a re-mentioned item survives
    archive_memories(username, removed, today)
    summary["last_updated"] = today  # update date of summary
    summary["profile"]["name"] = summary["profile"]["name"] or username  # default to the username until the user says otherwise
    return summary

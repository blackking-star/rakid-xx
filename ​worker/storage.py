import copy
import json
import os
from datetime import datetime

from worker.config import STATE_FILE, BST, PT, UTC, DEFAULT_SLOTS_BST, DEFAULT_VIRAL_BST, MAX_RETRIES
from worker.limit_guardian import evaluate_emergency


def _default_state():
    now = datetime.now(BST)
    return {
        "mode": "automatic",
        "paused": False,
        "emergency_stop": False,
        "daily_slots_bst": list(DEFAULT_SLOTS_BST),
        "viral_times_bst": list(DEFAULT_VIRAL_BST),
        "queue": [],
        "uploaded_history": [],
        "failed_queue": [],
        "ai_cache": {},
        "scheduled_slots": {},
        "last_channel_msg_id": 0,
        "last_alert": "",
        "last_block_notice": "",
        "usage": {
            "date": now.strftime("%Y-%m-%d"),
            "pt_date": datetime.now(PT).strftime("%Y-%m-%d"),
            "utc_date": datetime.now(UTC).strftime("%Y-%m-%d"),
            "month": now.strftime("%Y-%m"),
            "youtube_units_today": 0,
            "gemini_requests_today": 0,
            "groq_requests_today": 0,
            "groq_audio_sec_today": 0,
            "telegram_errors_today": 0,
            "github_minutes_month": 0,
            "uploads_today": 0,
            "uploads_month": 0,
        },
        "pending_manual_schedule": {},
    }


def _merge_defaults(state):
    """Old state.json files keep working: any missing key is filled from defaults."""
    defaults = _default_state()
    for key, value in defaults.items():
        if key not in state:
            state[key] = copy.deepcopy(value)
    usage = state.setdefault("usage", {})
    for key, value in defaults["usage"].items():
        usage.setdefault(key, value)
    return state


def _apply_resets(state):
    """Reset each quota on ITS OWN real schedule.

    * uploads / telegram errors  -> Bangladesh midnight (BST)
    * YouTube + Gemini quota     -> midnight Pacific Time
    * Groq daily quota           -> midnight UTC
    * GitHub minutes / monthly   -> 1st of the month (BST)
    """
    usage = state["usage"]
    bst_day = datetime.now(BST).strftime("%Y-%m-%d")
    pt_day = datetime.now(PT).strftime("%Y-%m-%d")
    utc_day = datetime.now(UTC).strftime("%Y-%m-%d")
    month = datetime.now(BST).strftime("%Y-%m")

    if usage.get("date") != bst_day:
        usage["date"] = bst_day
        usage["uploads_today"] = 0
        usage["telegram_errors_today"] = 0
    if usage.get("pt_date") != pt_day:
        usage["pt_date"] = pt_day
        usage["youtube_units_today"] = 0
        usage["gemini_requests_today"] = 0
    if usage.get("utc_date") != utc_day:
        usage["utc_date"] = utc_day
        usage["groq_requests_today"] = 0
        usage["groq_audio_sec_today"] = 0
    if usage.get("month") != month:
        usage["month"] = month
        usage["github_minutes_month"] = 0
        usage["uploads_month"] = 0

    # Auto-resume only when NO limit is still exhausted.
    state["emergency_stop"] = evaluate_emergency(state)


def load_state():
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    state = None
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            print(f"state.json unreadable ({e}) - starting from defaults")
    if not isinstance(state, dict):
        state = _default_state()
    _merge_defaults(state)
    _apply_resets(state)
    return state


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    # keep the file small (it lives in git)
    cache = state.get("ai_cache", {})
    if len(cache) > 300:
        for k in list(cache.keys())[: len(cache) - 300]:
            cache.pop(k, None)
    hist = state.get("uploaded_history", [])
    if len(hist) > 2000:
        state["uploaded_history"] = hist[-2000:]

    tmp_path = STATE_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, STATE_FILE)


def is_already_uploaded(state, msg_id, file_unique_id=None):
    for item in state.get("uploaded_history", []):
        if item.get("msg_id") == msg_id:
            return True
        if file_unique_id and item.get("file_unique_id") == file_unique_id:
            return True
    return False


def move_to_failed(state, item, error):
    """Remove from queue, store in failed_queue with an attempt counter. Returns (retries, gave_up)."""
    retries = int(item.get("retries", 0)) + 1
    entry = {k: v for k, v in item.items() if k != "error"}
    entry["retries"] = retries
    entry["error"] = str(error)[:300]
    entry["gave_up"] = retries > MAX_RETRIES
    state["queue"] = [q for q in state.get("queue", []) if q.get("msg_id") != item.get("msg_id")]
    state["failed_queue"] = [f for f in state.get("failed_queue", []) if f.get("msg_id") != item.get("msg_id")]
    state["failed_queue"].append(entry)
    return retries, entry["gave_up"]

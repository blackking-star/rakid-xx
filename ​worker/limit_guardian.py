from worker.config import LIMITS, THRESHOLDS, YT_UPLOAD_COST, YT_WRITE_COST, temp_disk_free_gb


def _pct(value, limit):
    return round((value / limit) * 100, 1) if limit else 0.0


def get_percentages(state):
    u = state.get("usage", {})
    groq_req = _pct(u.get("groq_requests_today", 0), LIMITS["groq_requests_daily"])
    groq_aud = _pct(u.get("groq_audio_sec_today", 0), LIMITS["groq_audio_sec_daily"])
    return {
        "youtube": _pct(u.get("youtube_units_today", 0), LIMITS["youtube_units_daily"]),
        "gemini": _pct(u.get("gemini_requests_today", 0), LIMITS["gemini_requests_daily"]),
        "groq": max(groq_req, groq_aud),
        "github": _pct(u.get("github_minutes_month", 0), LIMITS["github_minutes_monthly"]),
        "telegram": _pct(u.get("telegram_errors_today", 0), LIMITS["telegram_errors_daily"]),
    }


def get_status_level(pct):
    if pct >= THRESHOLDS["emergency"]:
        return "EMERGENCY_STOP"
    if pct >= THRESHOLDS["stop_heavy"]:
        return "STOP_HEAVY"
    if pct >= THRESHOLDS["reduce"]:
        return "REDUCE_USAGE"
    if pct >= THRESHOLDS["warning"]:
        return "WARNING"
    return "NORMAL"


def evaluate_emergency(state):
    """Emergency Stop = a hard resource (YouTube / GitHub) is exhausted, or BOTH free AIs are exhausted."""
    p = get_percentages(state)
    return bool(
        p["youtube"] >= THRESHOLDS["emergency"]
        or p["github"] >= THRESHOLDS["emergency"]
        or (p["gemini"] >= THRESHOLDS["emergency"] and p["groq"] >= THRESHOLDS["emergency"])
    )


def overall_level(state):
    """Level shown in alerts. EMERGENCY_STOP only when the system really stopped."""
    if state.get("emergency_stop"):
        return "EMERGENCY_STOP", max(get_percentages(state).values())
    max_pct = max(get_percentages(state).values())
    level = get_status_level(max_pct)
    if level == "EMERGENCY_STOP":
        level = "STOP_HEAVY"
    return level, max_pct


def should_reduce(state):
    """>=85% on the AI side: skip audio transcription, use fewer frames."""
    p = get_percentages(state)
    return max(p["gemini"], p["groq"]) >= THRESHOLDS["reduce"]


def can_upload(state):
    if state.get("paused"):
        return False, "System PAUSED (Resume চাপুন)।"
    if state.get("emergency_stop"):
        return False, "Emergency Stop চালু — কোটা রিসেট হলে অটো-রিজিউম হবে।"
    u = state.get("usage", {})
    if u.get("uploads_today", 0) >= LIMITS["max_uploads_daily"]:
        return False, f"Daily upload limit ({LIMITS['max_uploads_daily']}) reached."
    pcts = get_percentages(state)
    yt_used = u.get("youtube_units_today", 0)
    need = YT_UPLOAD_COST + YT_WRITE_COST + 10
    if pcts["youtube"] >= THRESHOLDS["stop_heavy"] or (yt_used + need) > LIMITS["youtube_units_daily"]:
        return False, "YouTube daily quota near limit (95%+)."
    if pcts["github"] >= THRESHOLDS["stop_heavy"]:
        return False, "GitHub Actions monthly minutes near limit (95%+)."
    if pcts["telegram"] >= THRESHOLDS["stop_heavy"]:
        return False, "Telegram error limit reached today (too many download failures)."
    return True, "OK"


def can_use_gemini(state):
    if state.get("emergency_stop"):
        return False
    return get_percentages(state)["gemini"] < THRESHOLDS["stop_heavy"]


def can_use_groq(state):
    if state.get("emergency_stop"):
        return False
    return get_percentages(state)["groq"] < THRESHOLDS["stop_heavy"]


def add_usage(state, youtube_units=0, gemini_reqs=0, groq_reqs=0, groq_audio_sec=0,
              github_mins=0, uploads=0, telegram_errors=0):
    u = state.setdefault("usage", {})
    u["youtube_units_today"] = u.get("youtube_units_today", 0) + youtube_units
    u["gemini_requests_today"] = u.get("gemini_requests_today", 0) + gemini_reqs
    u["groq_requests_today"] = u.get("groq_requests_today", 0) + groq_reqs
    u["groq_audio_sec_today"] = u.get("groq_audio_sec_today", 0) + groq_audio_sec
    u["github_minutes_month"] = round(u.get("github_minutes_month", 0) + github_mins, 2)
    u["uploads_today"] = u.get("uploads_today", 0) + uploads
    u["uploads_month"] = u.get("uploads_month", 0) + uploads
    u["telegram_errors_today"] = u.get("telegram_errors_today", 0) + telegram_errors

    if evaluate_emergency(state):
        state["emergency_stop"] = True
    pcts = get_percentages(state)
    return get_status_level(max(pcts.values())), pcts


def format_usage_summary(state):
    u = state.get("usage", {})
    pcts = get_percentages(state)
    free_gb = temp_disk_free_gb()
    return (
        f"📊 **Limit Guardian Usage ({u.get('date', '')})**\n"
        f"• YouTube Quota: {u.get('youtube_units_today', 0)}/{LIMITS['youtube_units_daily']} ({pcts['youtube']}%) — {get_status_level(pcts['youtube'])}\n"
        f"• Gemini API: {u.get('gemini_requests_today', 0)}/{LIMITS['gemini_requests_daily']} ({pcts['gemini']}%)\n"
        f"• Groq API: {u.get('groq_requests_today', 0)}/{LIMITS['groq_requests_daily']} req | "
        f"{u.get('groq_audio_sec_today', 0)}/{LIMITS['groq_audio_sec_daily']}s audio ({pcts['groq']}%)\n"
        f"• GitHub Actions: {u.get('github_minutes_month', 0)}/{LIMITS['github_minutes_monthly']} mins ({pcts['github']}%)\n"
        f"• Telegram Errors: {u.get('telegram_errors_today', 0)}/{LIMITS['telegram_errors_daily']} ({pcts['telegram']}%)\n"
        f"• Temp Storage Free: {free_gb} GB\n"
        f"• Uploads Today: {u.get('uploads_today', 0)}/{LIMITS['max_uploads_daily']} | Month: {u.get('uploads_month', 0)}\n"
        f"• Emergency Stop: {state.get('emergency_stop', False)}"
    )

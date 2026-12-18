import hashlib
import math
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta

from worker.config import (
    BST,
    UTC,
    LIMITS,
    MAX_RETRIES,
    DEFAULT_SLOTS_BST,
    redact,
)
from worker.storage import load_state, save_state, move_to_failed, is_already_uploaded
from worker.limit_guardian import (
    can_upload,
    add_usage,
    overall_level,
    format_usage_summary,
)
from worker.telegram_client import (
    fetch_next_video,
    scan_channel,
    mark_channel_message,
    send_bot_message,
    send_post_upload_controls,
)
from worker.ai_engine import generate_seo_metadata
from worker.video_editor import add_logo, LOGO_PATH
from worker.youtube_client import (
    upload_video,
    update_video_status,
    delete_video,
    analyze_channel_viral_times,
)

def _env_int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


LEAD_MINUTES = 5  # YouTube needs publishAt safely in the future (manual "Upload Now")
AUTO_LEAD_MINUTES = 20  # auto slots are used only if they are >= 20 min away -> upload always finishes in time
HORIZON_DAYS = 1  # evening run: fills the free fixed slots of today (still ahead) AND of the next HORIZON_DAYS day(s)
DAILY_TARGET = 4  # videos per day in automatic mode
AUTO_MAX_PER_RUN = 8  # safety cap for one run (normally 4 = one full day)
MAX_FAILS_IN_A_ROW = 2  # a run gives up after this many failed uploads in a row (the next run retries)
LOW_QUEUE_DAYS = _env_int("LOW_QUEUE_DAYS", 3)  # warn when fewer than this many days of videos are left
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


# ----------------------------------------------------------- time / slots
def _to_utc_iso(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_hhmm(s):
    hh, mm = str(s).strip().split(":")
    return int(hh), int(mm)


def _prune_slots(state):
    now_iso = _to_utc_iso(datetime.now(BST))
    slots = state.setdefault("scheduled_slots", {})
    for vid in [v for v, iso in slots.items() if iso <= now_iso]:
        slots.pop(vid, None)
    return slots


def _valid_hhmm(slots):
    out = []
    for s in slots or []:
        try:
            out.append(_parse_hhmm(s))
        except Exception:
            continue
    return sorted(set(out))


def _auto_slots(state):
    """Daily publish times for automatic mode = the best (viral) hours from the channel analytics."""
    viral = _valid_hhmm(state.get("viral_times_bst"))[:4]
    daily = _valid_hhmm(state.get("daily_slots_bst")) or _valid_hhmm(DEFAULT_SLOTS_BST)
    for d in daily:  # little analytics data -> pad with the normal daily slots (max 4/day)
        if len(viral) < 4 and d not in viral:
            viral.append(d)
    return ["%02d:%02d" % t for t in sorted(set(viral))]


def _slot_datetimes(slots_bst, lead_min, through_date=None, days=60):
    """All future slot datetimes (BST) in time order; with through_date only slots up to the END of that BST day."""
    now = datetime.now(BST)
    valid = _valid_hhmm(slots_bst) or _valid_hhmm(DEFAULT_SLOTS_BST)
    for day in range(days):
        base = now + timedelta(days=day)
        if through_date and base.date() > through_date:
            return
        for hh, mm in valid:
            dt = base.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if dt <= now + timedelta(minutes=lead_min):
                continue
            yield dt


def _free_slots(state, slots_bst, lead_min, through_date=None, limit=10, daily_cap=None):
    """Upcoming slots that no other scheduled video already uses -> [(utc_iso, 'YYYY-MM-DD HH:MM BST'), ...]

    daily_cap: at most this many videos per BST day IN TOTAL (already scheduled ones count). The viral hours
    change from day to day, so a day that already holds its videos at older times must not get extra ones.
    """
    taken = set(_prune_slots(state).values())
    per_day = {}
    for iso in taken:
        d = _iso_to_bst(iso).strftime("%Y-%m-%d")
        per_day[d] = per_day.get(d, 0) + 1
    out = []
    for dt in _slot_datetimes(slots_bst, lead_min, through_date):
        iso = _to_utc_iso(dt)
        if iso in taken:
            continue
        day = dt.strftime("%Y-%m-%d")
        if daily_cap and per_day.get(day, 0) >= daily_cap:
            continue
        per_day[day] = per_day.get(day, 0) + 1
        out.append((iso, dt.strftime("%Y-%m-%d %H:%M BST")))
        if len(out) >= limit:
            break
    return out


def _next_free_slot(state, slots_bst, lead_min=LEAD_MINUTES):
    """Next BST slot in the future that no other scheduled video already uses."""
    found = _free_slots(state, slots_bst, lead_min, None, 1)
    if not found:
        raise RuntimeError("No free schedule slot found in the next 60 days")
    return found[0]


def _manual_bst_to_utc_iso(dt_str):
    dt = datetime.strptime(dt_str.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=BST)
    if dt <= datetime.now(BST) + timedelta(minutes=LEAD_MINUTES):
        raise ValueError("সময়টি অতীতে বা খুব কাছে — ভবিষ্যতের সময় দিন (কমপক্ষে ৫ মিনিট পর)।")
    return _to_utc_iso(dt), dt.strftime("%Y-%m-%d %H:%M BST")


def _next_viral_label(state):
    try:
        _, human = _next_free_slot(state, _auto_slots(state))
        return human
    except Exception:
        return "N/A"


# ------------------------------------------------------------ bookkeeping
def _set_history(state, video_id, status=None, publish_at=None):
    for item in state.get("uploaded_history", []):
        if item.get("video_id") == video_id:
            if status:
                item["status"] = status
            item["publish_at"] = publish_at
            return


def _check_and_notify_thresholds(state):
    """One alert per level per day (no spam on every run)."""
    level, max_pct = overall_level(state)
    if level not in ("WARNING", "REDUCE_USAGE", "STOP_HEAVY", "EMERGENCY_STOP"):
        return
    key = f"{level}:{state.get('usage', {}).get('date', '')}"
    if state.get("last_alert") == key:
        return
    state["last_alert"] = key
    send_bot_message(
        f"🚨 **Limit Guardian Alert: `{level}` ({max_pct}%)**\n\n"
        f"{format_usage_summary(state)}\n\n"
        f"পেইড API ব্যবহার সম্পূর্ণ নিষিদ্ধ — কোটা রিসেট হলে কাজ স্বয়ংক্রিয়ভাবে চালু হবে।"
    )


def _requeue_failed_videos(state):
    failed = state.get("failed_queue", [])
    if not failed:
        return
    remaining = []
    queued_ids = {q["msg_id"] for q in state.get("queue", [])}
    for f_item in failed:
        retries = int(f_item.get("retries", 0))
        if retries <= MAX_RETRIES and not f_item.get("gave_up") and f_item["msg_id"] not in queued_ids:
            entry = {k: v for k, v in f_item.items() if k not in ("error", "gave_up")}
            state.setdefault("queue", []).insert(0, entry)
            queued_ids.add(f_item["msg_id"])
        else:
            remaining.append(f_item)
    state["failed_queue"] = remaining


def _notify_blocked(state, reason, trigger):
    paused = bool(state.get("paused"))
    today = state.get("usage", {}).get("date", "")
    if trigger == "workflow_dispatch":
        send_bot_message(f"⚠️ **আপলোড বিরত রাখা হয়েছে:** {reason}")
    elif not paused and state.get("last_block_notice") != today:
        state["last_block_notice"] = today
        send_bot_message(f"⚠️ **অটো-আপলোড বিরত (আজ):** {reason}")
    else:
        print(f"Upload skipped: {reason}")


# ------------------------------------------------- schedule plan + low-queue alert
def _iso_to_bst(iso):
    return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).astimezone(BST)


def _label(item):
    cap = (item.get("caption") or "").strip().replace("\n", " ")
    if cap:
        return cap[:40]
    mid = int(item.get("msg_id", 0) or 0)
    return f"বটের ভিডিও #{abs(mid)}" if mid < 0 else f"চ্যানেল ভিডিও #{mid}"


def _build_plan(state):
    """Date/time for EVERY waiting video, saved in state.json (the bot shows it)."""
    now_iso = _to_utc_iso(datetime.now(BST))
    mode = state.get("mode", "automatic")
    slots = _auto_slots(state)
    entries = {}
    for h in state.get("uploaded_history", []):
        iso = h.get("publish_at")
        if iso and iso > now_iso and str(h.get("status", "")).startswith("scheduled"):
            entries[iso] = ("S", (h.get("title") or h.get("video_id") or "")[:40])
    scheduled = len(entries)
    pending = list(state.get("queue", [])) + [f for f in state.get("failed_queue", []) if not f.get("gave_up")]
    planned = 0
    if mode == "automatic" and pending:
        it = iter(pending)
        for dt in _slot_datetimes(slots, AUTO_LEAD_MINUTES, None, days=200):
            iso = _to_utc_iso(dt)
            if iso in entries:
                continue
            q = next(it, None)
            if q is None:
                break
            entries[iso] = ("P", _label(q))
            planned += 1
    items = []
    for iso in sorted(entries)[:400]:
        kind, label = entries[iso]
        items.append([_iso_to_bst(iso).strftime("%Y-%m-%d %H:%M"), kind, label])
    state["plan"] = {
        "updated": datetime.now(BST).strftime("%Y-%m-%d %H:%M"),
        "mode": mode,
        "slots": slots,
        "pending": len(pending),
        "scheduled": scheduled,
        "planned": planned,
        "items": items,
    }
    return state["plan"]


def _check_low_queue(state):
    """Warn (max once per day per level) when the waiting videos are about to run out."""
    if state.get("mode", "automatic") != "automatic" or state.get("paused"):
        return
    if state.get("last_scan_ok") is False:
        return  # channel could not be read -> the queue number is not trustworthy
    plan = state.get("plan") or _build_plan(state)
    per_day = max(1, len(plan.get("slots") or []))
    pending = int(plan.get("pending", 0))
    if pending >= LOW_QUEUE_DAYS * per_day:
        return
    level = "empty" if pending == 0 else "low"
    key = f"{datetime.now(BST).strftime('%Y-%m-%d')}:{level}"
    if state.get("last_low_queue_alert") == key:
        return
    state["last_low_queue_alert"] = key
    sched = [i for i in plan.get("items", []) if i[1] == "S"]
    last_sched = sched[-1][0] if sched else "—"
    if pending == 0:
        head = "📭 **চ্যানেলে আর কোনো ভিডিও নেই!**"
    else:
        head = f"⚠️ **ভিডিও কমে গেছে!** চ্যানেলে আপলোডের অপেক্ষায় আছে মাত্র **{pending}** টি (~{round(pending / per_day, 1)} দিন চলবে)।"
    send_bot_message(
        f"{head}\n"
        f"✅ YouTube-এ শিডিউল করা আছে: {plan.get('scheduled', 0)} টি (শেষটি: `{last_sched}` BST)\n"
        f"📥 নতুন ভিডিও চ্যানেলে দিয়ে রাখুন। তারপর বটে 🔄 Refresh Plan চাপুন, নইলে পরের রানে নিজেই ধরবে।"
    )


_WEEK = ["সোম", "মঙ্গল", "বুধ", "বৃহস্পতি", "শুক্র", "শনি", "রবি"]


def _day_title(day):
    d = datetime.strptime(day, "%Y-%m-%d").date()
    today = datetime.now(BST).date()
    tag = ", আজ" if d == today else ", আগামীকাল" if d == today + timedelta(days=1) else ""
    return f"{day} ({_WEEK[d.weekday()]}{tag})"


def _plan_digest(plan, title, days=2):
    """Short text: how long the videos last + the next days date by date."""
    items = plan.get("items", [])
    by_day = {}
    for when, kind, label in items:
        day, hhmm = when.split(" ")
        by_day.setdefault(day, []).append((hhmm, kind, label))
    lines = [title]
    if items:
        lines.append(f"📊 মোট {len(items)} ভিডিও → **{len(by_day)} দিন** চলবে (শেষ দিন: `{list(by_day)[-1]}`)")
    lines.append(f"✅ YouTube-এ শিডিউল হয়ে আছে: {plan.get('scheduled', 0)} | 🕒 আপলোড বাকি: {plan.get('planned', 0)}")
    for day in list(by_day)[:days]:
        lines.append(f"\n📆 **{_day_title(day)}** — {len(by_day[day])} টি")
        for hhmm, kind, label in by_day[day]:
            lines.append(f"{'✅' if kind == 'S' else '🕒'} `{hhmm}` — {label}")
    lines.append("\nপুরো দিন-ভিত্তিক তালিকা: বটে **📅 Schedule Plan**")
    return "\n".join(lines)


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _find_duplicate(state, msg_id, file_unique_id, sha):
    """Video id of an already uploaded copy of this video (same Telegram file or identical bytes), else None."""
    for h in state.get("uploaded_history", []):
        if h.get("msg_id") == msg_id or (file_unique_id and h.get("file_unique_id") == file_unique_id) \
                or (sha and h.get("sha256") == sha):
            return h.get("video_id") or "?"
    return None


# ----------------------------------------------------------------- upload
def _upload_targets(state, trigger):
    """Which publish slots must be filled now. Manual mode -> one private upload without a slot.

    Automatic mode: the slots are the viral hours (they change by themselves with the channel analytics).
    The midnight run (00:00 BST) fills ALL of that day's missing slots (4 per day); the morning backup run (08:45 BST)
    only fills what is still missing today. A run after 12:00 BST (manual) also covers tomorrow.
    """
    if state.get("mode", "automatic") != "automatic":
        return [(None, None)]
    slots = _auto_slots(state)
    lead = LEAD_MINUTES if trigger == "workflow_dispatch" else AUTO_LEAD_MINUTES
    now = datetime.now(BST)
    # evening main run (after 12:00 BST) -> fill today's leftovers + ALL of tomorrow;
    # morning backup run (before 12:00 BST) -> only today's missing slots (never starts tomorrow early)
    through = (now + timedelta(days=HORIZON_DAYS if now.hour >= 12 else 0)).date()
    targets = _free_slots(state, slots, lead, through, AUTO_MAX_PER_RUN, DAILY_TARGET)
    if not targets and trigger == "workflow_dispatch":  # "Upload Now": always do something
        targets = _free_slots(state, slots, lead, None, 1)
    return targets


def _upload_one(state, trigger, viral_summary, target):
    """Download -> AI title/description/tags -> upload -> schedule. Returns 'ok' | 'none' | 'fail'."""
    publish_at_iso, human_time = target
    sha = None
    for _ in range(6):  # a duplicate is dropped and the next video takes the same slot
        item, video_path = fetch_next_video(state)
        if not item or not video_path or not os.path.exists(video_path):
            print("No downloadable pending videos.")
            return "none"
        sha = _sha256_file(video_path)
        same = _find_duplicate(state, item["msg_id"], item.get("file_unique_id"), sha)
        if not same:
            break
        state["queue"] = [q for q in state.get("queue", []) if q.get("msg_id") != item["msg_id"]]
        send_bot_message(f"♻️ **ডুপ্লিকেট ভিডিও বাদ দেওয়া হয়েছে** (msg `{item['msg_id']}`) — এটা আগেই আপলোড হয়েছে: https://youtu.be/{same}")
        os.remove(video_path)
        item, video_path = None, None
    if not item or not video_path:
        return "none"

    upload_path = video_path
    try:
        # ---- 1) everything that may fail & be retried
        try:
            seo = generate_seo_metadata(state, item, video_path, viral_summary=viral_summary)
            upload_path, logo_status = add_logo(video_path)  # never raises; falls back to the original video
            if (logo_status.startswith("failed") or logo_status == "no_logo") \
                    and state.get("last_logo_err_day") != datetime.now(BST).strftime("%Y-%m-%d"):
                state["last_logo_err_day"] = datetime.now(BST).strftime("%Y-%m-%d")
                why = f"লোগো ফাইল পাওয়া যায়নি: assets/{os.path.basename(LOGO_PATH)}" if logo_status == "no_logo" else logo_status[:150]
                send_bot_message(f"⚠️ লোগো বসানো যায়নি, ভিডিও লোগো ছাড়াই আপলোড হচ্ছে: `{why}`")
            video_id = upload_video(
                state=state,
                video_path=upload_path,
                title=seo["title"],
                description=seo["description"],
                tags=seo["tags"],
                privacy_status="private",
                publish_at_iso=publish_at_iso,
            )
        except Exception as e:
            traceback.print_exc()
            retries, gave_up = move_to_failed(state, item, redact(e))
            if gave_up:
                send_bot_message(f"❌ **আপলোড চূড়ান্তভাবে ব্যর্থ** (msg `{item['msg_id']}`, {retries} বার চেষ্টা):\n`{redact(e)[:300]}`")
            else:
                send_bot_message(
                    f"❌ **আপলোড ব্যর্থ** (চেষ্টা {retries}/{MAX_RETRIES + 1}) — পরের রানে অটো-রিট্রাই হবে:\n`{redact(e)[:300]}`"
                )
            return "fail"

        # ---- 2) the video IS on YouTube now: record it first, never mark it failed after this point
        state["queue"] = [q for q in state.get("queue", []) if q["msg_id"] != item["msg_id"]]
        state.setdefault("uploaded_history", []).append({
            "msg_id": item["msg_id"],
            "file_unique_id": item.get("file_unique_id"),
            "sha256": sha,
            "video_id": video_id,
            "title": seo["title"],
            "is_short": seo["is_short"],
            "status": f"scheduled ({human_time})" if publish_at_iso else "private",
            "publish_at": publish_at_iso,
            "uploaded_at": datetime.now(BST).isoformat(),
        })
        if publish_at_iso:
            state.setdefault("scheduled_slots", {})[video_id] = publish_at_iso
        save_state(state)  # progress is on disk at once: a crash later in the run can never cause a second upload

        yt_url = f"https://youtube.com/shorts/{video_id}" if seo["is_short"] else f"https://youtu.be/{video_id}"
        try:
            mark_channel_message(item["msg_id"], yt_url)
        except Exception as e:
            print(f"Channel mark skipped: {redact(e)}")

        try:
            if publish_at_iso:
                send_bot_message(
                    f"🤖 **Auto-Pilot আপলোড সম্পন্ন!**\n\n"
                    f"🎬 **Title:** {seo['title']}\n"
                    f"🆔 **Video ID:** `{video_id}`\n"
                    f"⏰ **Scheduled (Public হবে):** `{human_time}`\n"
                    f"🔗 **Link:** {yt_url}"
                )
            else:
                send_post_upload_controls(video_id, seo["title"], "private", seo["is_short"])
        except Exception as e:
            print(f"Notify skipped: {redact(e)}")
        return "ok"
    finally:
        for leftover in {video_path, upload_path}:
            if leftover and os.path.exists(leftover):
                os.remove(leftover)
                print(f"Deleted temporary video file: {leftover}")


def handle_upload(state, trigger="schedule"):
    allowed, reason = can_upload(state)
    if not allowed:
        _notify_blocked(state, reason, trigger)
        return

    _requeue_failed_videos(state)

    viral_summary = ""
    try:
        viral_summary, _ = analyze_channel_viral_times(state)  # also refreshes viral_times_bst
    except Exception as e:
        print(f"Viral analysis skipped: {redact(e)[:200]}")

    targets = _upload_targets(state, trigger)
    if not targets:
        print("All upcoming viral slots are already filled - nothing to upload now.")
        return

    uploaded, fails, stop = 0, 0, False
    for target in targets:
        while True:
            if uploaded or fails:
                ok, why = can_upload(state)
                if not ok:
                    send_bot_message(f"⚠️ বাকি স্লট পরের রানে ভরা হবে: {why}")
                    stop = True
                    break
            result = _upload_one(state, trigger, viral_summary, target)
            if result == "ok":
                uploaded += 1
                fails = 0
                break
            if result == "fail":
                # one bad video must not leave the slot empty: the next video tries the SAME slot
                fails += 1
                save_state(state)
                if fails >= MAX_FAILS_IN_A_ROW:
                    stop = True
                    break
                continue
            if result == "none" and uploaded == 0 and trigger == "workflow_dispatch":
                send_bot_message("📭 চ্যানেলে আপলোড করার মতো নতুন ভিডিও পাওয়া যায়নি।")
            stop = True
            break
        if stop:
            break


def handle_plan(state):
    """Scan the channel for newly added videos and rebuild the date plan."""
    try:
        scan_channel(state)
    except Exception as e:
        print(f"Plan scan note: {redact(e)[:200]}")
    plan = _build_plan(state)
    send_bot_message(_plan_digest(plan, f"📅 **শিডিউল প্ল্যান আপডেট হয়েছে** ({plan['updated']} BST)", days=2))


# ---------------------------------------------------------------- reports
def handle_report(state):
    try:
        viral_summary, _ = analyze_channel_viral_times(state)
    except Exception as e:
        viral_summary = f"⚠️ Analytics পাওয়া যায়নি: `{redact(e)[:150]}`"
    u = state.get("usage", {})
    msg = (
        f"📊 **YouTube Automation — ডেইলি ও ভাইরাল রিপোর্ট**\n\n"
        f"⚙️ **Mode:** `{state.get('mode', 'automatic').upper()}` | **Paused:** `{state.get('paused')}`\n"
        f"📤 **আজকের আপলোড:** `{u.get('uploads_today', 0)}` | মাসে: `{u.get('uploads_month', 0)}`\n"
        f"📥 **Pending Queue:** {len(state.get('queue', []))} | ❌ **Failed:** {len(state.get('failed_queue', []))}\n"
        f"🔥 **পরবর্তী Viral Time:** `{_next_viral_label(state)}`\n\n"
        f"📈 **Channel Performance:**\n{viral_summary}\n\n"
        f"{format_usage_summary(state)}"
    )
    send_bot_message(msg)
    if datetime.now(BST).day == 1:
        handle_monthly_report(state)


def handle_monthly_report(state):
    u = state.get("usage", {})
    used = u.get("github_minutes_month", 0)
    gh_rem = round(max(0, LIMITS["github_minutes_monthly"] - used), 1)
    msg = (
        f"📅 **YouTube Automation — মাসিক রিপোর্ট ({u.get('month', '')})**\n\n"
        f"• মোট ভিডিও আপলোড (এই মাসে): `{u.get('uploads_month', 0)}`\n"
        f"• GitHub Minutes খরচ: `{used}/{LIMITS['github_minutes_monthly']}` (অবশিষ্ট: `{gh_rem}` mins)\n"
        f"• AI Cache সংরক্ষিত: `{len(state.get('ai_cache', {}))}` টি ভিডিও\n"
        f"• Pending Queue: `{len(state.get('queue', []))}` | Failed: `{len(state.get('failed_queue', []))}`\n"
        f"• Suggested Budget: `$0/month` (১০০% ফ্রি টিয়ার নিরাপদ)"
    )
    send_bot_message(msg)


# --------------------------------------------------------------- dispatch
VIDEO_ACTIONS = {"publish_public", "keep_private", "schedule_viral", "schedule_manual", "delete_video"}
MAX_DELETES_PER_DAY = 2


def _is_duplicate_copy(state, video_id):
    """True only if this video is a LATER upload of a video that was already uploaded before
    (same Telegram file or identical bytes). The first copy is never a duplicate."""
    hist = state.get("uploaded_history", [])
    idx = next((i for i, h in enumerate(hist) if h.get("video_id") == video_id and h.get("status") != "deleted"), None)
    if idx is None:
        return False
    me = hist[idx]
    for h in hist[:idx]:
        if h.get("status") == "deleted":
            continue
        if me.get("file_unique_id") and h.get("file_unique_id") == me.get("file_unique_id"):
            return True
        if me.get("sha256") and h.get("sha256") == me.get("sha256"):
            return True
    return False


def _guard_video_action(state, action, video_id):
    """Least privilege: only videos THIS system uploaded can be changed. Deleting is blocked for every video
    except an extra (duplicate) copy of a video that is already uploaded. Even if someone gets control of
    the bot or the trigger token, nobody can delete or wipe the channel's videos."""
    if not any(h.get("video_id") == video_id and h.get("status") != "deleted" for h in state.get("uploaded_history", [])):
        send_bot_message(
            f"⛔ ভিডিও `{video_id}` বটের আপলোড-তালিকায় নেই, তাই বট এটা বদলাবে না। "
            f"পুরনো ভিডিওর জন্য YouTube Studio ব্যবহার করুন।"
        )
        return False
    if action == "delete_video":
        if not _is_duplicate_copy(state, video_id):
            send_bot_message(
                "⛔ বট থেকে ভিডিও ডিলিট বন্ধ। শুধু একই ভিডিওর **দ্বিতীয় (ডুপ্লিকেট) কপি** ডিলিট করা যায়; "
                "প্রথম বা অন্য কোনো ভিডিও না। দরকারে YouTube Studio থেকে নিজে মুছুন।"
            )
            return False
        today = datetime.now(BST).strftime("%Y-%m-%d")
        counter = state.get("delete_counter") or {}
        if counter.get("date") != today:
            counter = {"date": today, "n": 0}
        if counter["n"] >= MAX_DELETES_PER_DAY:
            send_bot_message(f"⛔ আজ সর্বোচ্চ {MAX_DELETES_PER_DAY}টা ডুপ্লিকেট ডিলিট হয়ে গেছে। বাকিটা কাল।")
            return False
        counter["n"] += 1
        state["delete_counter"] = counter
    return True


def _run_action(state, action, video_id, schedule_time, mode_val, trigger):
    # workflow inputs can also be typed by hand in the GitHub UI -> never trust them blindly
    if video_id and not VIDEO_ID_RE.match(video_id):
        raise ValueError("ভিডিও ID সঠিক নয় (১১ অক্ষরের YouTube ID দিন)।")
    if action in VIDEO_ACTIONS and video_id and not _guard_video_action(state, action, video_id):
        return
    if action == "upload":
        handle_upload(state, trigger)
    elif action == "plan":
        handle_plan(state)
    elif action == "report":
        handle_report(state)
    elif action == "monthly_report":
        handle_monthly_report(state)
    elif action == "publish_public" and video_id:
        update_video_status(state, video_id, "public")
        state.get("scheduled_slots", {}).pop(video_id, None)
        _set_history(state, video_id, "public")
        send_bot_message(f"🚀 ভিডিও `{video_id}` এখন **PUBLIC** করা হয়েছে!\nhttps://youtu.be/{video_id}")
    elif action == "keep_private" and video_id:
        update_video_status(state, video_id, "private")
        state.get("scheduled_slots", {}).pop(video_id, None)
        _set_history(state, video_id, "private")
        send_bot_message(f"🔒 ভিডিও `{video_id}` **PRIVATE** রাখা হয়েছে।")
    elif action == "schedule_viral" and video_id:
        state.get("scheduled_slots", {}).pop(video_id, None)
        iso, human = _next_free_slot(state, _auto_slots(state))
        update_video_status(state, video_id, "private", publish_at_iso=iso)
        state.setdefault("scheduled_slots", {})[video_id] = iso
        _set_history(state, video_id, f"scheduled ({human})", iso)
        send_bot_message(f"🔥 ভিডিও `{video_id}` সেরা **Viral Time (`{human}`)**-এ শিডিউল করা হয়েছে!")
    elif action == "schedule_manual" and video_id and schedule_time:
        iso, human = _manual_bst_to_utc_iso(schedule_time)
        update_video_status(state, video_id, "private", publish_at_iso=iso)
        state.setdefault("scheduled_slots", {})[video_id] = iso
        _set_history(state, video_id, f"scheduled ({human})", iso)
        send_bot_message(f"📅 ভিডিও `{video_id}` আপনার দেওয়া সময় **`{human}`**-এ শিডিউল করা হয়েছে!")
    elif action == "delete_video" and video_id:
        delete_video(state, video_id)
        state.get("scheduled_slots", {}).pop(video_id, None)
        _set_history(state, video_id, "deleted")
        send_bot_message(f"🗑 ভিডিও `{video_id}` YouTube থেকে ডিলিট করা হয়েছে।")
    elif action == "set_mode" and mode_val in ("automatic", "manual"):
        state["mode"] = mode_val
        send_bot_message(f"⚙️ সিস্টেম মোড পরিবর্তন করে **`{mode_val.upper()}`** করা হয়েছে।")
    elif action == "pause":
        state["paused"] = True
        send_bot_message("⏸ **YouTube Automation** এখন **PAUSED** করা হয়েছে।")
    elif action == "resume":
        state["paused"] = False
        send_bot_message("▶️ **YouTube Automation** আবার **RESUMED** হয়েছে!")
    else:
        print(f"Nothing to do for action={action!r} (missing video_id / value?)")
        send_bot_message(f"⚠️ অ্যাকশন `{action}` চালানো যায়নি (প্রয়োজনীয় তথ্য নেই)।")


def main():
    start_ts = time.time()
    action = os.environ.get("ACTION", "upload").strip() or "upload"
    video_id = os.environ.get("VIDEO_ID", "").strip()
    schedule_time = os.environ.get("SCHEDULE_TIME", "").strip()
    mode_val = os.environ.get("MODE_VAL", "").strip()
    trigger = os.environ.get("TRIGGER_EVENT", "schedule").strip()

    state = load_state()
    exit_code = 0
    try:
        _run_action(state, action, video_id, schedule_time, mode_val, trigger)
        new_found = int(state.pop("new_found_this_run", 0) or 0)  # transient counter, never saved
        if action not in ("report", "monthly_report"):
            try:
                plan = _build_plan(state)
                if new_found and action == "upload":
                    send_bot_message(_plan_digest(plan, f"📥 **চ্যানেলে {new_found} টি নতুন ভিডিও পাওয়া গেছে!**", days=2))
                if action in ("upload", "plan"):
                    _check_low_queue(state)
            except Exception as e:
                print(f"Plan/low-queue skipped: {redact(e)[:200]}")
    except Exception as e:
        traceback.print_exc()
        send_bot_message(f"❌ **অ্যাকশন `{action}` ব্যর্থ:** `{redact(e)[:300]}`")
        exit_code = 1
    finally:
        state.pop("new_found_this_run", None)
        # GitHub bills every job rounded UP to whole minutes (+ ~30s setup).
        billed = max(1, math.ceil((time.time() - start_ts) / 60.0 + 0.5))
        add_usage(state, github_mins=billed)
        try:
            _check_and_notify_thresholds(state)
        except Exception as e:
            print(f"Alert skipped: {redact(e)}")
        save_state(state)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()

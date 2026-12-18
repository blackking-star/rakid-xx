import base64
import hashlib
import json
import hmac
import html
import os
import re
import threading
import time
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, request, jsonify

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024  # Telegram updates are tiny - reject anything bigger

BST = timezone(timedelta(hours=6))

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
try:
    TG_OWNER_ID = int(os.environ.get("TG_OWNER_ID", "0") or 0)
except ValueError:
    TG_OWNER_ID = 0
GH_PAT = os.environ.get("GH_PAT", "")
GH_REPO = os.environ.get("GH_REPO", "nur971/-youtube-automation")
GH_BRANCH = os.environ.get("GH_BRANCH", "main")
# ONE bot controls BOTH channels. Each channel has its own GitHub workflow, state file and inbox folder.
DEFAULT_PUBLIC_URL = "https://youtube-automation-yajv.onrender.com"
CHANNELS = {
    "1": {"workflow": "youtube_automation.yml", "state": "data/state.json", "inbox": "data/inbox",
          "label": os.environ.get("CHANNEL_LABEL_1", "").strip() or "Channel 1"},
    "2": {"workflow": "youtube_automation_2.yml", "state": "data/state_2.json", "inbox": "data/inbox_2",
          "label": os.environ.get("CHANNEL_LABEL_2", "").strip() or "Channel 2"},
}
ACTIVE = {"ch": "1"}  # channel used by typed commands (/usage, /plan ...) - buttons always carry their own channel
CH_CB_RE = re.compile(r"^c([0-9])\|(.*)$", re.S)  # callback_data "c2|cmd:upload" -> channel 2
CH_IN_TEXT_RE = re.compile(r"চ্যানেল:\s*([0-9])")


def _label(ch):
    return CHANNELS[ch]["label"]


def with_ch(kb, ch):
    """Make every button of a keyboard remember its channel (buttons that already carry one are kept)."""
    if not kb or "inline_keyboard" not in kb:
        return kb
    rows = []
    for row in kb["inline_keyboard"]:
        new_row = []
        for btn in row:
            cd = str(btn.get("callback_data", ""))
            if cd and not CH_CB_RE.match(cd) and not cd.startswith("sel:"):
                btn = {**btn, "callback_data": f"c{ch}|{cd}"}
            new_row.append(btn)
        rows.append(new_row)
    return {"inline_keyboard": rows}


LIMITS = {
    "youtube_units_daily": 10000,
    "gemini_requests_daily": 1400,
    "groq_requests_daily": 950,
    "github_minutes_monthly": 2000,
    "max_uploads_daily": 5,
}

# The bot only works when both the token and the owner id are configured.
BOT_READY = bool(TG_BOT_TOKEN) and TG_OWNER_ID > 0

# Telegram sends this header only because we registered it ourselves in setWebhook.
# Optional: set your own WEBHOOK_SECRET (16-256 chars: A-Z a-z 0-9 _ -) in Render.
_custom_secret = os.environ.get("WEBHOOK_SECRET", "").strip()
if re.fullmatch(r"[A-Za-z0-9_-]{16,256}", _custom_secret):
    WEBHOOK_SECRET = _custom_secret
else:
    WEBHOOK_SECRET = hmac.new(TG_BOT_TOKEN.encode(), b"yt-auto-webhook-v2", hashlib.sha256).hexdigest()

_SEEN_UPDATES = deque(maxlen=500)  # Telegram may re-deliver an update -> never act twice
_LAST_DISPATCH = {}               # simple cooldown so a double tap cannot burn GitHub minutes
DISPATCH_COOLDOWN_SEC = 10

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{20,400}$")
SCHEDULE_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
# only these workflow actions can ever be sent to GitHub (nothing user-typed goes through)
ALLOWED_ACTIONS = {
    "upload", "report", "monthly_report", "publish_public", "keep_private", "schedule_viral",
    "schedule_manual", "delete_video", "set_mode", "pause", "resume", "plan",
}

# ---- security state
_HTTP = requests.Session()  # keep-alive connections -> faster replies
_EXECUTOR = ThreadPoolExecutor(max_workers=4)  # webhook answers Telegram at once, real work runs here
_INTRUDER_LAST = {}   # user_id -> last alert time (so a stranger cannot spam the owner)
_BAD_HITS = {}        # ip -> deque of recent wrong-secret timestamps
BAD_HIT_LIMIT = 20    # wrong secrets allowed per window before the IP gets 429
BAD_HIT_WINDOW_SEC = 600
ID_IN_TEXT_RE = re.compile(r"ID:\s*([A-Za-z0-9_-]{11})")

# Fallback only; the normal flow is stateless (force-reply carries the video id).
PENDING_MANUAL = {}


# ----------------------------------------------------------------- helpers
def _redact(text):
    s = str(text)
    for secret in (TG_BOT_TOKEN, GH_PAT, WEBHOOK_SECRET):
        if secret and len(secret) > 6:
            s = s.replace(secret, "***")
    s = re.sub(r"bot\d{6,}:[A-Za-z0-9_-]{20,}", "bot***", s)
    s = re.sub(r"github_pat_[A-Za-z0-9_]{20,}", "***", s)
    s = re.sub(r"gh[pousr]_[A-Za-z0-9]{20,}", "***", s)
    return re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{10,}", "Bearer ***", s)


def md_to_html(text):
    s = html.escape(str(text), quote=False)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s, flags=re.S)
    return re.sub(r"`([^`\n]+)`", r"<code>\1</code>", s)


def tg_api(method, payload):
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/{method}"
    try:
        return _HTTP.post(url, json=payload, timeout=10).json()
    except Exception as e:
        print(f"TG API error ({method}): {_redact(e)}")
        return {}


def send_msg(chat_id, text, reply_markup=None):
    text = str(text)[:3800]
    base = {"chat_id": chat_id, "disable_web_page_preview": True}
    if reply_markup:
        base["reply_markup"] = reply_markup
    res = tg_api("sendMessage", {**base, "text": md_to_html(text), "parse_mode": "HTML"})
    if not res.get("ok"):  # markup rejected -> plain text, never lose a reply
        res = tg_api("sendMessage", {**base, "text": re.sub(r"[*`]", "", text)})
    return res


def edit_msg(chat_id, message_id, text, reply_markup=None):
    text = str(text)[:3800]
    base = {"chat_id": chat_id, "message_id": message_id, "disable_web_page_preview": True}
    if reply_markup:
        base["reply_markup"] = reply_markup
    res = tg_api("editMessageText", {**base, "text": md_to_html(text), "parse_mode": "HTML"})
    if not res.get("ok") and "not modified" not in str(res.get("description", "")):
        send_msg(chat_id, text, reply_markup=reply_markup)
    return res


def alert_intruder(frm, kind):
    """A non-owner touched the bot: do nothing for them, quietly warn the owner (max 1 alert / 10 min / person)."""
    frm = frm or {}
    uid = frm.get("id", 0)
    now = time.time()
    print(f"Blocked non-owner {kind} from id={uid}")
    if now - _INTRUDER_LAST.get(uid, 0) < 600:
        return
    _INTRUDER_LAST[uid] = now
    if len(_INTRUDER_LAST) > 200:
        for k in [k for k, t in _INTRUDER_LAST.items() if now - t > 3600]:
            _INTRUDER_LAST.pop(k, None)
    name = html.escape(f"{frm.get('first_name', '')} {frm.get('last_name', '')}".strip() or "?")
    uname = f"@{frm['username']}" if frm.get("username") else "—"
    send_msg(TG_OWNER_ID, f"🚨 **অচেনা ব্যবহারকারী ব্লক করা হয়েছে**\nধরন: {kind}\nনাম: {name} | {uname} | ID: `{uid}`\nকোনো কমান্ড চালানো হয়নি।")


ADMIN_ONLY_TEXT = (
    "⛔ এই বটটি শুধু অ্যাডমিনের জন্য। অন্য কেউ এটি ব্যবহার করতে পারবেন না।\n"
    "⛔ This bot is for the admin only. Other people cannot use it."
)
_STRANGER_REPLIED = {}  # user_id -> last time we told them (one reply per 30 s, no spam loops)


def reject_stranger(frm, chat_id):
    """Non-owner in a private chat: show only the admin-only notice, no buttons, no commands."""
    uid = (frm or {}).get("id", 0)
    now = time.time()
    if now - _STRANGER_REPLIED.get(uid, 0) >= 30:
        _STRANGER_REPLIED[uid] = now
        if len(_STRANGER_REPLIED) > 300:
            for k in [k for k, t in _STRANGER_REPLIED.items() if now - t > 3600]:
                _STRANGER_REPLIED.pop(k, None)
        tg_api("sendMessage", {"chat_id": chat_id, "text": ADMIN_ONLY_TEXT, "reply_markup": {"remove_keyboard": True}})
    alert_intruder(frm, "মেসেজ")


_WEBHOOK_OK = False
_WEBHOOK_LAST_TRY = 0.0
_WEBHOOK_LOCK = threading.Lock()


def ensure_webhook():
    """Register the webhook (with secret) automatically - no manual setWebhook needed."""
    global _WEBHOOK_OK, _WEBHOOK_LAST_TRY
    if _WEBHOOK_OK or not BOT_READY:
        return
    if not _WEBHOOK_LOCK.acquire(blocking=False):
        return  # another thread is already registering - never make a request wait for it
    try:
        if _WEBHOOK_OK or time.time() - _WEBHOOK_LAST_TRY < 30:
            return
        _WEBHOOK_LAST_TRY = time.time()
        base = os.environ.get("WEBHOOK_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or DEFAULT_PUBLIC_URL
        res = tg_api("setWebhook", {
            "url": f"{base.rstrip('/')}/webhook",
            "secret_token": WEBHOOK_SECRET,
            "allowed_updates": ["message", "callback_query"],
        })
        _WEBHOOK_OK = bool(res.get("ok"))
        print(f"setWebhook -> {_WEBHOOK_OK} {_redact(res)}")
        if _WEBHOOK_OK:
            tg_api("setMyCommands", {"commands": []})  # everybody else: no command list at all
            tg_api("setMyCommands", {"scope": {"type": "chat", "chat_id": TG_OWNER_ID}, "commands": [
                {"command": "menu", "description": "কন্ট্রোল প্যানেল"},
                {"command": "ch1", "description": "চ্যানেল ১ সিলেক্ট"},
                {"command": "ch2", "description": "চ্যানেল ২ সিলেক্ট"},
                {"command": "usage", "description": "Usage ও Limits"},
                {"command": "report", "description": "ডেইলি রিপোর্ট"},
                {"command": "monthly_report", "description": "মাসিক রিপোর্ট"},
                {"command": "ai_status", "description": "AI স্ট্যাটাস"},
                {"command": "viral_time", "description": "সেরা Viral Time"},
                {"command": "upload_now", "description": "এখনই আপলোড"},
                {"command": "plan", "description": "শিডিউল প্ল্যান (কোন ভিডিও কবে)"},
                {"command": "tomorrow", "description": "আগামীকাল কোন ভিডিও যাবে"},
                {"command": "delete_duplicate", "description": "শুধু ডুপ্লিকেট কপি ডিলিট"},
                {"command": "queue", "description": "ভিডিও কিউ"},
                {"command": "history", "description": "আপলোড হিস্টোরি"},
                {"command": "mode", "description": "Auto / Manual মোড"},
                {"command": "pause", "description": "Pause"},
                {"command": "resume", "description": "Resume"},
                {"command": "budget", "description": "বাজেট ও লিমিট"},
                {"command": "publish", "description": "/publish VIDEO_ID"},
            ]})
    finally:
        _WEBHOOK_LOCK.release()


threading.Thread(target=ensure_webhook, daemon=True).start()


def _keep_alive():
    """Render's free plan sleeps after ~15 min idle -> first button press then waits for a cold start."""
    base = os.environ.get("WEBHOOK_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or DEFAULT_PUBLIC_URL
    if not base.startswith("https://"):
        return
    while True:
        time.sleep(240)
        try:
            _HTTP.get(base.rstrip("/") + "/health", timeout=10)
        except Exception:
            pass


threading.Thread(target=_keep_alive, daemon=True).start()


# ------------------------------------------------------------------ GitHub
def _gh_headers(accept="application/vnd.github+json"):
    return {
        "Authorization": f"Bearer {GH_PAT}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
    }


def fetch_state_from_github(ch="1"):
    if not GH_PAT:
        return {}
    url = f"https://api.github.com/repos/{GH_REPO}/contents/{CHANNELS[ch]['state']}?ref={GH_BRANCH}"
    try:
        # raw media type works for files of any size (base64 'content' is empty above 1 MB)
        resp = requests.get(url, headers=_gh_headers("application/vnd.github.raw+json"), timeout=20)
        if resp.status_code == 200:
            return resp.json()
        print(f"GitHub state fetch HTTP {resp.status_code}: {_redact(resp.text[:150])}")
    except Exception as e:
        print(f"GitHub state fetch error: {_redact(e)}")
    return {}


def trigger_github_workflow(action, video_id="", schedule_time="", mode_val="", ch="1"):
    if not GH_PAT:
        print("GH_PAT is not set")
        return False
    # hard allow-list: only known actions and well-formed inputs ever reach GitHub
    video_id, schedule_time, mode_val = str(video_id), str(schedule_time), str(mode_val)
    if (
        action not in ALLOWED_ACTIONS
        or (video_id and not VIDEO_ID_RE.match(video_id))
        or (schedule_time and not SCHEDULE_TIME_RE.match(schedule_time))
        or mode_val not in ("", "automatic", "manual")
    ):
        print(f"Rejected invalid workflow request: {action}")
        return False
    if ch not in CHANNELS:
        return False
    key = (ch, action, str(video_id), str(schedule_time), str(mode_val))
    now = time.time()
    if now - _LAST_DISPATCH.get(key, 0) < DISPATCH_COOLDOWN_SEC:
        print(f"Duplicate request ignored: {action}")
        return True  # the identical request was sent a moment ago
    _LAST_DISPATCH[key] = now
    if len(_LAST_DISPATCH) > 200:
        for k in [k for k, t in _LAST_DISPATCH.items() if now - t > 60]:
            _LAST_DISPATCH.pop(k, None)
    url = f"https://api.github.com/repos/{GH_REPO}/actions/workflows/{CHANNELS[ch]['workflow']}/dispatches"
    payload = {
        "ref": GH_BRANCH,
        "inputs": {
            "action": action,
            "video_id": str(video_id),
            "schedule_time": str(schedule_time),
            "mode_val": str(mode_val),
        },
    }
    try:
        resp = _HTTP.post(url, headers=_gh_headers(), json=payload, timeout=15)
        if resp.status_code != 204:
            print(f"GitHub dispatch HTTP {resp.status_code}: {_redact(resp.text[:200])}")
        return resp.status_code == 204
    except Exception as e:
        print(f"GitHub dispatch error: {_redact(e)}")
        return False


# ---------------------------------------------------------------- keyboards
def main_menu_keyboard(ch="1"):
    switch = [{"text": ("✅ " if k == ch else "🔁 ") + CHANNELS[k]["label"], "callback_data": f"sel:{k}"} for k in CHANNELS]
    kb = _main_menu_rows()
    kb["inline_keyboard"].insert(0, switch)
    return with_ch(kb, ch)


def _main_menu_rows():
    return {
        "inline_keyboard": [
            [
                {"text": "⚡ Upload Now", "callback_data": "cmd:upload"},
                {"text": "📊 Usage & Limits", "callback_data": "cmd:usage"},
            ],
            [
                {"text": "🤖 Auto Mode", "callback_data": "mode:automatic"},
                {"text": "✋ Manual Mode", "callback_data": "mode:manual"},
            ],
            [
                {"text": "📥 Video Queue", "callback_data": "cmd:queue"},
                {"text": "📜 Upload History", "callback_data": "cmd:history"},
            ],
            [
                {"text": "🔥 Viral Time", "callback_data": "cmd:viral"},
                {"text": "📈 Full Report", "callback_data": "cmd:report"},
            ],
            [
                {"text": "🤖 AI Status", "callback_data": "cmd:ai_status"},
                {"text": "📅 Monthly Report", "callback_data": "cmd:monthly"},
            ],
            [
                {"text": "📅 Schedule Plan", "callback_data": "cmd:plan"},
                {"text": "🔄 Refresh Plan", "callback_data": "cmd:plan_refresh"},
            ],
            [
                {"text": "⏸ Pause", "callback_data": "cmd:pause"},
                {"text": "▶️ Resume", "callback_data": "cmd:resume"},
            ],
        ]
    }


# --------------------------------------------------------------- formatters
STATE_ERR = "⚠️ GitHub থেকে state ফাইল পড়া যায়নি। Render-এ `GH_PAT` ও `GH_REPO` ঠিক আছে কিনা দেখুন।"


def _pct(v, limit):
    return round(v / limit * 100, 1) if limit else 0


def format_quick_usage(state):
    if not state:
        return STATE_ERR
    u = state.get("usage", {})
    yt, gem = u.get("youtube_units_today", 0), u.get("gemini_requests_today", 0)
    grq, gh = u.get("groq_requests_today", 0), u.get("github_minutes_month", 0)
    return (
        f"📊 **Limit Guardian Status**\n"
        f"• Mode: `{state.get('mode', 'automatic').upper()}` | Paused: `{state.get('paused', False)}`\n"
        f"• Emergency Stop: `{state.get('emergency_stop', False)}`\n"
        f"• Pending Queue: `{len(state.get('queue', []))}` | Failed: `{len(state.get('failed_queue', []))}`\n"
        f"• YouTube Quota: `{yt}/{LIMITS['youtube_units_daily']}` ({_pct(yt, LIMITS['youtube_units_daily'])}%)\n"
        f"• Gemini API: `{gem}/{LIMITS['gemini_requests_daily']}` ({_pct(gem, LIMITS['gemini_requests_daily'])}%)\n"
        f"• Groq API: `{grq}/{LIMITS['groq_requests_daily']}` ({_pct(grq, LIMITS['groq_requests_daily'])}%)\n"
        f"• GitHub Minutes: `{gh}/{LIMITS['github_minutes_monthly']}` mins ({_pct(gh, LIMITS['github_minutes_monthly'])}%)\n"
        f"• Telegram Errors Today: `{u.get('telegram_errors_today', 0)}`\n"
        f"• Uploads Today: `{u.get('uploads_today', 0)}/{LIMITS['max_uploads_daily']}` | Month: `{u.get('uploads_month', 0)}`"
    )


def format_budget(state):
    base = format_quick_usage(state)
    return base + "\n\n💰 **Budget:** `$0/month` — কোনো Paid API বা Paid Hosting নেই।"


def format_ai_status(state):
    if not state:
        return STATE_ERR
    u = state.get("usage", {})
    return (
        f"🤖 **AI Engine & Cache Status**\n"
        f"• Primary (Visual + SEO): Gemini Free (`{u.get('gemini_requests_today', 0)}/{LIMITS['gemini_requests_daily']}` req today)\n"
        f"• Secondary (Whisper + Fallback): Groq Free (`{u.get('groq_requests_today', 0)}/{LIMITS['groq_requests_daily']}` req today)\n"
        f"• Cached Videos (No Duplicate AI Call): `{len(state.get('ai_cache', {}))}` টি\n"
        f"• Paid API Policy: `Strictly Blocked ($0)`"
    )


def format_queue(state):
    if not state:
        return STATE_ERR
    q = state.get("queue", [])
    if not q:
        return "📥 **Video Queue:** কোনো পেন্ডিং ভিডিও নেই।"
    lines = [f"📥 **Pending Queue ({len(q)} টি ভিডিও):**"]
    for idx, item in enumerate(q[:10], 1):
        cap = (item.get("caption") or "No caption")[:30]
        lines.append(f"{idx}. Msg ID `{item['msg_id']}` — {cap}")
    if len(q) > 10:
        lines.append(f"… আরও {len(q) - 10} টি")
    return "\n".join(lines)


def format_history(state):
    if not state:
        return STATE_ERR
    h = state.get("uploaded_history", [])
    if not h:
        return "📜 **Upload History:** এখনো কোনো ভিডিও আপলোড হয়নি।"
    lines = [f"📜 **সর্বশেষ আপলোড হিস্টোরি (মোট {len(h)} টি):**"]
    for item in reversed(h[-8:]):
        lines.append(f"• `{item.get('video_id')}` — {(item.get('title') or '')[:30]} (`{item.get('status')}`)")
    return "\n".join(lines)


PLAN_DAYS_PER_PAGE = 3
_WEEK = ["সোম", "মঙ্গল", "বুধ", "বৃহস্পতি", "শুক্র", "শনি", "রবি"]


def _clean(s):
    return re.sub(r"[`*]", "", str(s))


def _group_days(items):
    days = {}
    for when, kind, label in items:
        day, hhmm = when.split(" ")
        days.setdefault(day, []).append((hhmm, kind, label))
    return days


def _day_title(day):
    d = datetime.strptime(day, "%Y-%m-%d").date()
    today = datetime.now(BST).date()
    tag = ", আজ" if d == today else ", আগামীকাল" if d == today + timedelta(days=1) else ""
    return f"{day} ({_WEEK[d.weekday()]}{tag})"


def _plan_keyboard(nav=None):
    rows = [[
        {"text": "🗓 আগামীকাল", "callback_data": "cmd:plan_tomorrow"},
        {"text": "📆 দিন-ভিত্তিক সারাংশ", "callback_data": "cmd:plan_days"},
    ]]
    if nav:
        rows.append(nav)
    rows.append([{"text": "🔄 Refresh Plan", "callback_data": "cmd:plan_refresh"}])
    return {"inline_keyboard": rows}


def _plan_empty(plan):
    extra = f"\n📥 কিউতে অপেক্ষায়: {plan.get('pending', 0)} | ✅ শিডিউল: {plan.get('scheduled', 0)}" if plan else ""
    return ("📅 **শিডিউল প্ল্যান**\nএখনো কোনো ভিডিও শিডিউল/প্ল্যান করা নেই।" + extra +
            "\nচ্যানেলে ভিডিও দিয়ে 🔄 Refresh Plan চাপুন।"), _plan_keyboard()


def _plan_head(plan, days):
    n_items = len(plan["items"])
    lines = [
        f"📅 **শিডিউল প্ল্যান** (আপডেট: {plan.get('updated', '?')} BST)",
        f"📊 মোট {n_items} ভিডিও → **{len(days)} দিন** চলবে (শেষ দিন: `{list(days)[-1]}`)",
        f"✅ YouTube-এ শিডিউল: {plan.get('scheduled', 0)} | 🕒 আপলোড বাকি: {plan.get('planned', 0)}",
        f"⚙️ মোড: `{str(plan.get('mode', '')).upper()}` | ভাইরাল সময়/দিন: `{', '.join(plan.get('slots', []))}`",
    ]
    if plan.get("mode") != "automatic":
        lines.append("✋ Manual Mode: অটো-শিডিউল বন্ধ। 🤖 Auto Mode চালু করলে নিচের সময়ে যাবে।")
    return lines


def format_plan(state, page=0):
    """Date-by-date plan: every day with its videos. Returns (text, keyboard)."""
    plan = state.get("plan")
    if not plan or not plan.get("items"):
        return _plan_empty(plan)
    days = _group_days(plan["items"])
    keys = list(days)
    pages = max(1, (len(keys) + PLAN_DAYS_PER_PAGE - 1) // PLAN_DAYS_PER_PAGE)
    page = max(0, min(page, pages - 1))
    lines = _plan_head(plan, days)
    for day in keys[page * PLAN_DAYS_PER_PAGE:(page + 1) * PLAN_DAYS_PER_PAGE]:
        lines.append(f"\n📆 **{_day_title(day)}** — {len(days[day])} টি")
        for hhmm, kind, label in days[day]:
            lines.append(f"{'✅' if kind == 'S' else '🕒'} `{hhmm}` — {_clean(label)}")
    lines.append(f"\nপেজ {page + 1}/{pages} • ✅ YouTube-এ শিডিউল হয়ে আছে • 🕒 ওই সময়ের আগেই আপলোড হয়ে শিডিউল হবে")
    nav = []
    if page > 0:
        nav.append({"text": "⬅️ আগের", "callback_data": f"plan:{page - 1}"})
    if page < pages - 1:
        nav.append({"text": "পরের ➡️", "callback_data": f"plan:{page + 1}"})
    return "\n".join(lines), _plan_keyboard(nav)


def format_plan_days(state):
    """One line per day: how many videos go out and how many are already scheduled."""
    plan = state.get("plan")
    if not plan or not plan.get("items"):
        return _plan_empty(plan)
    days = _group_days(plan["items"])
    lines = _plan_head(plan, days) + ["\n📆 **দিন-ভিত্তিক সারাংশ:**"]
    for day in list(days)[:60]:
        s = sum(1 for _, k, _ in days[day] if k == "S")
        p = len(days[day]) - s
        lines.append(f"• `{day}` ({_WEEK[datetime.strptime(day, '%Y-%m-%d').weekday()]}) — {len(days[day])} টি  ✅{s} 🕒{p}")
    if len(days) > 60:
        lines.append(f"… আরও {len(days) - 60} দিন")
    return "\n".join(lines), _plan_keyboard()


def format_plan_tomorrow(state):
    plan = state.get("plan")
    if not plan or not plan.get("items"):
        return _plan_empty(plan)
    days = _group_days(plan["items"])
    tomorrow = (datetime.now(BST).date() + timedelta(days=1)).strftime("%Y-%m-%d")
    lines = [f"🗓 **আগামীকাল যা যা পাবলিশ হবে** — {_day_title(tomorrow)}"]
    if tomorrow not in days:
        lines.append("আগামীকালের জন্য কোনো ভিডিও নেই। চ্যানেলে ভিডিও দিয়ে 🔄 Refresh Plan চাপুন।")
    else:
        for hhmm, kind, label in days[tomorrow]:
            lines.append(f"{'✅' if kind == 'S' else '🕒'} `{hhmm}` — {_clean(label)}")
        later = [d for d in days if d > tomorrow]
        if later:
            lines.append(f"\n➡️ এরপর: `{later[0]}` থেকে `{later[-1]}` পর্যন্ত আরও {sum(len(days[d]) for d in later)} টি ভিডিও।")
    return "\n".join(lines), _plan_keyboard()


def format_viral(state):
    if not state:
        return STATE_ERR
    vt = ", ".join(state.get("viral_times_bst", ["16:00", "21:00"]))
    slots = ", ".join((state.get("plan") or {}).get("slots") or state.get("viral_times_bst", []))
    return (
        f"🔥 **সেরা Viral Times (BST):** `{vt}`\n"
        f"🕒 অটো মোডে যে সময়গুলোতে ভিডিও Public হবে: `{slots}`"
    )


# ---------------------------------------------------------------- handlers
def _ask_manual_time(chat_id, vid, ch="1"):
    send_msg(
        chat_id,
        f"📅 ভিডিও ID: {vid}\n"
        f"চ্যানেল: {ch} ({_label(ch)})\n"
        f"এই মেসেজে **Reply** করে তারিখ ও সময় লিখুন (বাংলাদেশ সময়):\nউদাহরণ: `2026-12-06 16:00`",
        reply_markup={"force_reply": True, "input_field_placeholder": "2026-12-06 16:00", "selective": True},
    )


def handle_callback(cb):
    user_id = (cb.get("from") or {}).get("id", 0)
    chat = (cb.get("message") or {}).get("chat") or {}
    chat_id = chat.get("id", 0)
    cb_data = str(cb.get("data") or "")

    # owner only, and only inside the owner's own private chat with the bot
    if not BOT_READY:
        return
    if user_id != TG_OWNER_ID or chat_id != TG_OWNER_ID or chat.get("type") != "private":
        tg_api("answerCallbackQuery", {"callback_query_id": cb["id"], "text": "⛔ Unauthorized!", "show_alert": True})
        if user_id != TG_OWNER_ID:
            alert_intruder(cb.get("from"), "বাটন চাপা")
        return
    tg_api("answerCallbackQuery", {"callback_query_id": cb["id"], "text": "⏳ প্রসেস হচ্ছে..."})

    # which channel does this button belong to? (old buttons without a prefix = channel 1)
    m = CH_CB_RE.match(cb_data)
    ch, cb_data = (m.group(1), m.group(2)) if m else ("1", cb_data)
    if ch not in CHANNELS:
        send_msg(chat_id, "⚠️ চ্যানেল চেনা যায়নি।")
        return
    head = f"📺 **{_label(ch)}**\n"

    def say(text, kb=None):
        send_msg(chat_id, head + text, reply_markup=with_ch(kb, ch))

    def dispatch(msg_ok, action, **kw):
        ok = trigger_github_workflow(action, ch=ch, **kw)
        say(msg_ok if ok else "❌ GitHub ট্রিগার ব্যর্থ। (`GH_PAT` পারমিশন/মেয়াদ চেক করুন)")

    prefix, _, arg = cb_data.partition(":")
    if prefix == "sel" and arg in CHANNELS:  # channel switch button
        ACTIVE["ch"] = arg
        send_msg(chat_id, f"🎛 **YouTube Automation Control Panel**\n📺 সক্রিয় চ্যানেল: **{_label(arg)}**\nনিচের বাটনগুলো এই চ্যানেলের জন্য কাজ করবে:",
                 reply_markup=main_menu_keyboard(arg))
        return
    vid = arg if prefix in ("pub", "priv", "sched", "sched_viral", "sched_manual", "del", "delc") else ""
    if vid and not VIDEO_ID_RE.match(vid):
        send_msg(chat_id, "⚠️ ভিডিও ID সঠিক নয়।")
        return

    if prefix == "pub":
        dispatch(f"🚀 ভিডিও `{vid}` Public করার রিকোয়েস্ট পাঠানো হয়েছে!", "publish_public", video_id=vid)
    elif prefix == "priv":
        dispatch(f"🔒 ভিডিও `{vid}` Private রাখার রিকোয়েস্ট পাঠানো হয়েছে!", "keep_private", video_id=vid)
    elif prefix == "sched":
        kb = {"inline_keyboard": [[
            {"text": "🔥 Viral Time (Auto)", "callback_data": f"sched_viral:{vid}"},
            {"text": "📅 Manual Time", "callback_data": f"sched_manual:{vid}"},
        ]]}
        say(f"⏰ ভিডিও `{vid}` কোন সময়ে শিডিউল করতে চান?", kb)
    elif prefix == "sched_viral":
        dispatch(f"🔥 ভিডিও `{vid}` সেরা Viral Time-এ শিডিউল করা হচ্ছে...", "schedule_viral", video_id=vid)
    elif prefix == "sched_manual":
        PENDING_MANUAL[user_id] = (vid, ch)
        _ask_manual_time(chat_id, vid, ch)
    elif prefix == "del":  # deleting is permanent -> ask once more
        kb = {"inline_keyboard": [[
            {"text": "⚠️ হ্যাঁ, ডিলিট করুন", "callback_data": f"delc:{vid}"},
            {"text": "❌ না", "callback_data": "cmd:cancel"},
        ]]}
        say(f"🗑 ভিডিও `{vid}` **স্থায়ীভাবে** ডিলিট করবেন? (শুধু ডুপ্লিকেট কপি ডিলিট হবে)", kb)
    elif prefix == "delc":
        dispatch(f"🗑 ভিডিও `{vid}` ডিলিট করা হচ্ছে।", "delete_video", video_id=vid)
    elif cb_data == "cmd:cancel":
        say("✅ বাতিল করা হয়েছে।")
    elif cb_data == "cmd:upload":
        dispatch("⚡ GitHub Actions চালু করা হয়েছে! চ্যানেল থেকে ভিডিও নিয়ে আপলোড হবে।", "upload")
    elif cb_data == "cmd:usage":
        say(format_quick_usage(fetch_state_from_github(ch)))
    elif cb_data == "cmd:ai_status":
        say(format_ai_status(fetch_state_from_github(ch)))
    elif cb_data == "cmd:queue":
        say(format_queue(fetch_state_from_github(ch)))
    elif cb_data == "cmd:history":
        say(format_history(fetch_state_from_github(ch)))
    elif cb_data == "cmd:viral":
        say(format_viral(fetch_state_from_github(ch)))
    elif cb_data == "cmd:plan":
        text, kb = format_plan(fetch_state_from_github(ch), 0)
        say(text, kb)
    elif prefix == "plan" and arg.isdigit() and len(arg) < 5:
        text, kb = format_plan(fetch_state_from_github(ch), int(arg))
        mid = (cb.get("message") or {}).get("message_id")
        if mid:
            edit_msg(chat_id, mid, head + text, with_ch(kb, ch))
        else:
            say(text, kb)
    elif cb_data == "cmd:plan_days":
        text, kb = format_plan_days(fetch_state_from_github(ch))
        say(text, kb)
    elif cb_data == "cmd:plan_tomorrow":
        text, kb = format_plan_tomorrow(fetch_state_from_github(ch))
        say(text, kb)
    elif cb_data == "cmd:plan_refresh":
        dispatch("🔄 চ্যানেল স্ক্যান করে প্ল্যান আপডেট হচ্ছে... শেষ হলে এখানে জানাব।", "plan")
    elif cb_data == "cmd:report":
        dispatch("📈 ফুল অ্যানালিটিক্স ও ডেইলি রিপোর্ট তৈরি হচ্ছে...", "report")
    elif cb_data == "cmd:monthly":
        dispatch("📅 মাসিক রিপোর্ট তৈরি হচ্ছে...", "monthly_report")
    elif prefix == "mode" and arg in ("automatic", "manual"):
        dispatch(f"⚙️ মোড **`{arg.upper()}`** সেট করা হচ্ছে...", "set_mode", mode_val=arg)
    elif cb_data == "cmd:pause":
        dispatch("⏸ অটোমেশন Pause করা হচ্ছে...", "pause")
    elif cb_data == "cmd:resume":
        dispatch("▶️ অটোমেশন Resume করা হচ্ছে...", "resume")


def _validate_manual_time(text):
    dt = datetime.strptime(text.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=BST)
    return dt > datetime.now(BST) + timedelta(minutes=5)


BOT_MAX_VIDEO_BYTES = 20 * 1024 * 1024  # Telegram Bot API cannot hand out bigger files


def save_video_to_inbox(msg, media, ch="1"):
    """Store the video reference in the repo (one tiny json per video); the worker picks it up."""
    if not GH_PAT:
        return False, "GH_PAT সেট করা নেই।"
    name = f"{int(msg.get('message_id', 0))}"
    payload = {
        "msg_id": int(msg.get("message_id", 0)),
        "file_id": media.get("file_id"),
        "file_unique_id": media.get("file_unique_id"),
        "file_size": media.get("file_size", 0),
        "duration": media.get("duration", 0),
        "width": media.get("width", 0),
        "height": media.get("height", 0),
        "caption": msg.get("caption", "") or "",
    }
    url = f"https://api.github.com/repos/{GH_REPO}/contents/{CHANNELS[ch]['inbox']}/{name}.json"
    body = {
        "message": "chore: new video from bot [skip ci]",
        "content": base64.b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode(),
        "branch": GH_BRANCH,
    }
    try:
        resp = requests.put(url, headers=_gh_headers(), json=body, timeout=25)
    except Exception as e:
        return False, _redact(e)
    if resp.status_code in (200, 201, 422):  # 422 = same video already saved
        return True, ""
    print(f"Inbox save HTTP {resp.status_code}: {_redact(resp.text[:200])}")
    if resp.status_code in (401, 403, 404):
        return False, "GH_PAT-এ Contents: Read and write পারমিশন নেই (বা টোকেন/রিপো ভুল)।"
    return False, f"GitHub HTTP {resp.status_code}"


# Sending videos straight to the bot needs a GH_PAT that may WRITE to the repo - a stolen token with that power
# could change the code and steal every secret. So it is OFF unless you set ALLOW_BOT_VIDEO=1 on Render.
ALLOW_BOT_VIDEO = os.environ.get("ALLOW_BOT_VIDEO", "0").strip() == "1"


def handle_video(chat_id, msg, media):
    if not ALLOW_BOT_VIDEO:
        send_msg(chat_id, "ℹ️ বটে সরাসরি ভিডিও পাঠানোর সুবিধা নিরাপত্তার জন্য বন্ধ আছে। ভিডিও চ্যানেলে দিন, বট নিজে ধরবে।")
        return
    if not FILE_ID_RE.match(str(media.get("file_id", ""))):
        return
    size = int(media.get("file_size", 0) or 0)
    if size > BOT_MAX_VIDEO_BYTES:
        send_msg(chat_id, f"⚠️ ভিডিওটি {round(size / 1048576)} MB। বটের মাধ্যমে সর্বোচ্চ **২০ MB** নেওয়া যায় (Telegram-এর নিয়ম)। ছোট করে (কমপ্রেস করে) আবার পাঠান।")
        return
    ch = ACTIVE["ch"]
    ok, err = save_video_to_inbox(msg, media, ch)
    if not ok:
        send_msg(chat_id, f"❌ ভিডিও সেভ করা যায়নি: {err}")
        return
    started = trigger_github_workflow("upload", ch=ch)
    send_msg(chat_id, f"📺 **{_label(ch)}**\n" + "📥 ভিডিও পেয়েছি! ⚡ আপলোড শুরু হচ্ছে, শেষ হলে এখানে জানাব।" if started
             else "📥 ভিডিও সেভ হয়েছে, কিন্তু GitHub Actions চালু করা যায়নি। `/upload_now` দিন।")


def handle_message(msg):
    user_id = (msg.get("from") or {}).get("id", 0)
    chat = msg.get("chat") or {}
    chat_id = chat.get("id", 0)
    text = (msg.get("text") or "").strip()
    if not BOT_READY:
        return
    if user_id != TG_OWNER_ID or chat_id != TG_OWNER_ID or chat.get("type") != "private":
        if user_id != TG_OWNER_ID and chat.get("type") == "private":
            reject_stranger(msg.get("from"), chat_id)
        return  # everybody except the owner's private chat is ignored

    media = msg.get("video")
    doc = msg.get("document") or {}
    if not media and str(doc.get("mime_type", "")).startswith("video/"):
        media = doc
    if media:
        handle_video(chat_id, msg, media)
        return
    if not text:
        return

    ch = ACTIVE["ch"]
    # Manual schedule answer: stateless (reply to our force-reply message, which names the channel) or in-memory fallback
    if not text.startswith("/"):
        vid = None
        replied = (msg.get("reply_to_message") or {}).get("text", "")
        m = ID_IN_TEXT_RE.search(replied) if "ভিডিও ID" in replied else None
        if m:
            vid = m.group(1)
            mc = CH_IN_TEXT_RE.search(replied)
            ch = mc.group(1) if mc and mc.group(1) in CHANNELS else "1"
        elif user_id in PENDING_MANUAL:
            vid, ch = PENDING_MANUAL[user_id]
        if vid:
            try:
                if not _validate_manual_time(text):
                    send_msg(chat_id, "⚠️ সময়টি অতীতে/খুব কাছে। ভবিষ্যতের সময় লিখুন (কমপক্ষে ৫ মিনিট পর)।")
                    return
            except ValueError:
                send_msg(chat_id, "⚠️ সঠিক ফরম্যাটে লিখুন: `YYYY-MM-DD HH:MM` (যেমন: `2026-12-06 16:00`)")
                return
            PENDING_MANUAL.pop(user_id, None)
            ok = trigger_github_workflow("schedule_manual", video_id=vid, schedule_time=text.strip(), ch=ch)
            send_msg(chat_id, f"📺 **{_label(ch)}**\n📅 `{text.strip()}` (BST)-এ ভিডিও `{vid}` শিডিউল করা হচ্ছে..." if ok else "❌ GitHub ট্রিগার ব্যর্থ।")
        return

    cmd = text.split()[0].lower().split("@")[0]
    if cmd in ("/ch1", "/ch2"):  # quick channel switch for typed commands
        ACTIVE["ch"] = ch = cmd[3]
        send_msg(chat_id, f"📺 সক্রিয় চ্যানেল এখন: **{_label(ch)}**", reply_markup=main_menu_keyboard(ch))
        return
    head = f"📺 **{_label(ch)}**\n"

    def say(t, kb=None):
        send_msg(chat_id, head + t, reply_markup=with_ch(kb, ch))

    def dispatch(ok_msg, action, **kw):
        ok = trigger_github_workflow(action, ch=ch, **kw)
        say(ok_msg if ok else "❌ GitHub ট্রিগার ব্যর্থ। (`GH_PAT` চেক করুন)")

    if cmd in ("/start", "/menu", "/help"):
        send_msg(chat_id, "🎛 **YouTube Automation Control Panel**\n📺 সক্রিয় চ্যানেল: **" + _label(ch) + "**\nচ্যানেল বদলাতে উপরের বাটন (বা `/ch1`, `/ch2`)। নিচের বাটনগুলো সক্রিয় চ্যানেলের জন্য কাজ করবে:",
                 reply_markup=main_menu_keyboard(ch))
    elif cmd in ("/usage", "/limits"):
        say(format_quick_usage(fetch_state_from_github(ch)))
    elif cmd == "/budget":
        say(format_budget(fetch_state_from_github(ch)))
    elif cmd == "/ai_status":
        say(format_ai_status(fetch_state_from_github(ch)))
    elif cmd == "/plan":
        t, kb = format_plan(fetch_state_from_github(ch), 0)
        say(t, kb)
    elif cmd == "/tomorrow":
        t, kb = format_plan_tomorrow(fetch_state_from_github(ch))
        say(t, kb)
    elif cmd == "/queue":
        say(format_queue(fetch_state_from_github(ch)))
    elif cmd == "/history":
        say(format_history(fetch_state_from_github(ch)))
    elif cmd == "/viral_time":
        say(format_viral(fetch_state_from_github(ch)))
    elif cmd == "/upload_now":
        dispatch("⚡ ইনস্ট্যান্ট আপলোড শুরু হয়েছে!", "upload")
    elif cmd == "/report":
        dispatch("📈 ডেইলি ও ভাইরাল রিপোর্ট তৈরি হচ্ছে...", "report")
    elif cmd == "/monthly_report":
        dispatch("📅 মাসিক রিপোর্ট তৈরি হচ্ছে...", "monthly_report")
    elif cmd == "/pause":
        dispatch("⏸ অটোমেশন Pause করা হচ্ছে...", "pause")
    elif cmd == "/resume":
        dispatch("▶️ অটোমেশন Resume করা হচ্ছে...", "resume")
    elif cmd == "/mode":
        kb = {"inline_keyboard": [[
            {"text": "🤖 Automatic Mode", "callback_data": "mode:automatic"},
            {"text": "✋ Manual Mode", "callback_data": "mode:manual"},
        ]]}
        say("কোন মোডে চালাতে চান?", kb)
    elif cmd == "/delete_duplicate":
        parts = text.split()
        if len(parts) == 2 and VIDEO_ID_RE.match(parts[1].strip()):
            vid = parts[1].strip()
            kb = {"inline_keyboard": [[
                {"text": "⚠️ হ্যাঁ, এই ডুপ্লিকেট ডিলিট করুন", "callback_data": f"delc:{vid}"},
                {"text": "❌ না", "callback_data": "cmd:cancel"},
            ]]}
            say(f"🗑 ভিডিও `{vid}` কি একই ভিডিওর **দ্বিতীয় (ডুপ্লিকেট) কপি**? বট শুধু ডুপ্লিকেট কপিই ডিলিট করবে, অন্য ভিডিও না।", kb)
        else:
            say("ব্যবহার: `/delete_duplicate VIDEO_ID` (শুধু ডুপ্লিকেট কপির ১১ অক্ষরের ID)")
    elif cmd == "/publish":
        parts = text.split()
        if len(parts) == 2 and VIDEO_ID_RE.match(parts[1].strip()):
            vid = parts[1].strip()
            dispatch(f"🚀 ভিডিও `{vid}` Public করা হচ্ছে...", "publish_public", video_id=vid)
        else:
            say("ব্যবহার: `/publish VIDEO_ID` (১১ অক্ষরের YouTube ID)")


# ------------------------------------------------------------------ routes
@app.after_request
def _security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
    resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    resp.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=()"
    return resp


@app.route("/", methods=["GET"])
@app.route("/health", methods=["GET"])
def health():
    if not _WEBHOOK_OK:  # self-heals after a restart; runs in the background so /health is always instant
        threading.Thread(target=ensure_webhook, daemon=True).start()
    return jsonify({"status": "ok"}), 200


def _client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    return (fwd.split(",")[0].strip() or request.remote_addr or "?")[:64]


def _too_many_bad_hits(ip):
    now = time.time()
    hits = _BAD_HITS.setdefault(ip, deque())
    while hits and now - hits[0] > BAD_HIT_WINDOW_SEC:
        hits.popleft()
    if len(_BAD_HITS) > 500:
        for k in [k for k, v in _BAD_HITS.items() if not v or now - v[-1] > BAD_HIT_WINDOW_SEC]:
            _BAD_HITS.pop(k, None)
    return len(hits) >= BAD_HIT_LIMIT


def _process_update(data):
    try:
        if "callback_query" in data:
            handle_callback(data["callback_query"])
        elif data.get("message"):
            handle_message(data["message"])
    except Exception as e:  # never let one bad update kill the worker thread
        traceback.print_exc()
        print(f"Webhook handler error: {_redact(e)}")


@app.route("/webhook", methods=["POST"])
def webhook():
    if not BOT_READY:
        return jsonify({"ok": False}), 503  # TG_BOT_TOKEN / TG_OWNER_ID missing on Render
    ip = _client_ip()
    if _too_many_bad_hits(ip):
        return jsonify({"ok": False}), 429
    sent = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(sent.encode(), WEBHOOK_SECRET.encode()):  # constant-time compare
        _BAD_HITS.setdefault(ip, deque()).append(time.time())
        return jsonify({"ok": False}), 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False}), 400
    update_id = data.get("update_id")
    if update_id is not None:
        if update_id in _SEEN_UPDATES:
            return jsonify({"ok": True}), 200
        _SEEN_UPDATES.append(update_id)
    # answer Telegram immediately; the slow part (GitHub calls) runs in the background -> no stuck buttons / re-deliveries
    _EXECUTOR.submit(_process_update, data)
    return jsonify({"ok": True}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))

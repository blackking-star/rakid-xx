import os
import re
import shutil
import html
from datetime import timezone, timedelta

# ---------------------------------------------------------------- Timezones
BST = timezone(timedelta(hours=6))  # Bangladesh Standard Time (UTC+6)
UTC = timezone.utc
try:
    from zoneinfo import ZoneInfo

    PT = ZoneInfo("America/Los_Angeles")  # YouTube & Gemini daily quota reset (midnight Pacific)
except Exception:  # pragma: no cover
    PT = timezone(timedelta(hours=-8))


def _int_env(name, default=0):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


# ------------------------------------------------ Telegram (all from Secrets)
TG_API_ID = _int_env("TG_API_ID")
TG_API_HASH = os.environ.get("TG_API_HASH", "")
TG_SESSION_STRING = os.environ.get("TG_SESSION_STRING", "")
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHANNEL_ID = os.environ.get("TG_CHANNEL_ID", "")
TG_OWNER_ID = _int_env("TG_OWNER_ID")

# ------------------------------------------------------------ AI (free keys)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")

GEMINI_MODELS = [
    m.strip()
    for m in os.environ.get(
        "GEMINI_MODELS",
        "gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash-lite,gemini-3-flash-preview,gemini-2.5-flash",
    ).split(",")
    if m.strip()
]
GROQ_LLM_MODELS = [
    m.strip()
    for m in os.environ.get(
        "GROQ_LLM_MODELS", "openai/gpt-oss-120b,openai/gpt-oss-20b,llama-3.3-70b-versatile"
    ).split(",")
    if m.strip()
]
GROQ_WHISPER_MODEL = os.environ.get("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo")

# ------------------------------------------------------------------ YouTube
YOUTUBE_CLIENT_ID = os.environ.get("YOUTUBE_CLIENT_ID", "")
YOUTUBE_CLIENT_SECRET = os.environ.get("YOUTUBE_CLIENT_SECRET", "")
YOUTUBE_REFRESH_TOKEN = os.environ.get("YOUTUBE_REFRESH_TOKEN", "")

# videos.insert now costs 1 unit (separate bucket, max 100 calls/day) - see
# https://developers.google.com/youtube/v3/determine_quota_cost
YT_UPLOAD_COST = _int_env("YT_UPLOAD_COST", 1)
YT_WRITE_COST = 50  # videos.update / videos.delete
YT_READ_COST = 1    # list calls

# --------------------------------------------------------- GitHub (bot side)
GH_PAT = os.environ.get("GH_PAT", "")
GH_REPO = os.environ.get("GH_REPO", "nur971/-youtube-automation")
GH_BRANCH = os.environ.get("GH_BRANCH", "main")

# ----------------------------------------- Free-tier safe limits (never paid)
LIMITS = {
    "youtube_units_daily": 10000,
    "gemini_requests_daily": 1400,
    "groq_requests_daily": 950,
    "groq_audio_sec_daily": 28000,
    "github_minutes_monthly": 2000,
    "max_uploads_daily": 12,
    "telegram_errors_daily": 20,
}

# Limit Guardian thresholds (%)
THRESHOLDS = {
    "normal": 50,
    "warning": 70,
    "reduce": 85,
    "stop_heavy": 95,
    "emergency": 100,
}

MAX_RETRIES = 3  # failed upload auto-retry count
MIN_DISK_FREE_BUFFER = 500 * 1024 * 1024  # keep 500MB spare on top of file size

CONTENT_LANGUAGE = os.environ.get("CONTENT_LANGUAGE", "English and Bengali")
# Channel 1 keeps these defaults. Channel 2 (its own workflow file) sets STATE_FILE / LOGO_FILE / CHANNEL_LABEL / INBOX_DIR.
STATE_FILE = os.environ.get("STATE_FILE", "").strip() or "data/state.json"
LOGO_FILE = os.environ.get("LOGO_FILE", "").strip() or "logo.png"  # file name inside assets/
CHANNEL_LABEL = os.environ.get("CHANNEL_LABEL", "").strip()        # shown at the top of every bot message (empty = nothing)
CHANNEL_NO = os.environ.get("CHANNEL_NO", "").strip()              # "2" -> bot buttons of this channel carry "c2|" so the ONE bot knows the channel
INBOX_DIR = os.environ.get("INBOX_DIR", "").strip() or "data/inbox"
DEFAULT_SLOTS_BST = ["09:30", "13:30", "16:00", "21:00"]
DEFAULT_VIRAL_BST = ["16:00", "21:00"]

_SECRET_ENV_NAMES = [
    "TG_API_HASH", "TG_SESSION_STRING", "TG_BOT_TOKEN", "GEMINI_API_KEY",
    "GROQ_API_KEY", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN", "GH_PAT",
    "YOUTUBE_CLIENT_ID",
]


_TOKEN_PATTERNS = [
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),                 # Google / Gemini API key
    re.compile(r"gsk_[A-Za-z0-9]{20,}"),                    # Groq API key
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),            # GitHub fine-grained token
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),              # GitHub classic / OAuth tokens
    re.compile(r"ya29\.[A-Za-z0-9_.-]{20,}"),               # Google OAuth access token
    re.compile(r"1//[A-Za-z0-9_-]{20,}"),                   # Google OAuth refresh token
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{10,}"),    # any Authorization header value
]


def redact(text):
    """Remove every secret value from a string before it is printed or sent."""
    s = str(text)
    for name in _SECRET_ENV_NAMES:
        val = os.environ.get(name, "")
        if val and len(val) > 6:
            s = s.replace(val, "***")
    s = re.sub(r"bot\d{6,}:[A-Za-z0-9_-]{20,}", "bot***", s)
    s = re.sub(r"key=[A-Za-z0-9_-]{20,}", "key=***", s)
    # well-known token shapes (in case a secret is not in the env list above)
    for pattern in _TOKEN_PATTERNS:
        s = pattern.sub("***", s)
    return s


def md_to_html(text):
    """Convert the project's light markdown (**bold**, `code`) to Telegram HTML safely."""
    s = html.escape(str(text), quote=False)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s, flags=re.S)
    s = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", s)
    return s


def strip_markup(text):
    return re.sub(r"[*`]", "", str(text))


def temp_disk_free_gb(path="/tmp"):
    try:
        return round(shutil.disk_usage(path).free / (1024 ** 3), 1)
    except Exception:
        return -1

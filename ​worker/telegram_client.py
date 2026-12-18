import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import time

import requests

from worker.config import (
    TG_API_ID,
    TG_API_HASH,
    TG_SESSION_STRING,
    TG_BOT_TOKEN,
    TG_CHANNEL_ID,
    TG_OWNER_ID,
    CHANNEL_LABEL,
    CHANNEL_NO,
    INBOX_DIR,
    MIN_DISK_FREE_BUFFER,
    md_to_html,
    strip_markup,
    redact,
)
from worker.limit_guardian import add_usage
from worker.storage import is_already_uploaded, move_to_failed

DOWNLOAD_DIR = "/tmp/yt_videos"
# INBOX_DIR (config.py): videos sent straight to the bot land here (written by bot/app.py)
BOT_API_MAX_BYTES = 20 * 1024 * 1024  # Telegram Bot API download limit
SESSION_DIR = "/tmp/yt_session"
SESSION_NAME = "yt_worker"
SESSION_PATH = os.path.join(SESSION_DIR, SESSION_NAME + ".session")
SESSION_BACKUP_EVERY_SEC = 24 * 3600
# Where the session file is kept as a document. Default = the same channel (must be PRIVATE, only you inside).
SESSION_BACKUP_CHAT = os.environ.get("TG_SESSION_BACKUP_CHAT", "").strip() or str(TG_CHANNEL_ID).strip()
_session_dirty = False
ALLOWED_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".3gp", ".ts"}


# ------------------------------------------------------------ Bot API (notify)
def send_bot_message(text, reply_markup=None):
    """Send a message to the owner. HTML-safe; falls back to plain text if Telegram rejects the markup."""
    if not TG_BOT_TOKEN or not TG_OWNER_ID:
        return None
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    text = str(text)[:3800]
    if CHANNEL_LABEL:
        text = f"🏷 **{CHANNEL_LABEL}**\n" + text
    base = {"chat_id": TG_OWNER_ID, "disable_web_page_preview": True}
    if reply_markup:
        base["reply_markup"] = reply_markup
    try:
        resp = requests.post(url, json={**base, "text": md_to_html(text), "parse_mode": "HTML"}, timeout=20).json()
        if resp.get("ok"):
            return resp
        resp = requests.post(url, json={**base, "text": strip_markup(text)}, timeout=20).json()
        if not resp.get("ok"):
            print(f"Telegram notify rejected: {redact(resp)}")
        return resp
    except Exception as e:
        print(f"Telegram notify error: {redact(e)}")
        return None


def send_post_upload_controls(video_id, title, privacy_status, is_short):
    yt_url = f"https://youtube.com/shorts/{video_id}" if is_short else f"https://youtu.be/{video_id}"
    text = (
        f"✅ **ভিডিও আপলোড সম্পন্ন!**\n\n"
        f"🎬 **Title:** {title}\n"
        f"🆔 **Video ID:** `{video_id}`\n"
        f"🔒 **Status:** `{privacy_status.upper()}`\n"
        f"🔗 **Link:** {yt_url}\n\n"
        f"নিচের বাটন থেকে স্ট্যাটাস পরিবর্তন করতে পারেন:"
    )
    cp = f"c{CHANNEL_NO}|" if CHANNEL_NO else ""  # channel 1 stays unprefixed (old buttons keep working)
    keyboard = {
        "inline_keyboard": [
            [
                {"text": "🚀 Public", "callback_data": f"{cp}pub:{video_id}"},
                {"text": "🔒 Private", "callback_data": f"{cp}priv:{video_id}"},
            ],
            [
                {"text": "⏰ Schedule", "callback_data": f"{cp}sched:{video_id}"},
            ],
        ]
    }
    return send_bot_message(text, reply_markup=keyboard)


# ------------------------------------------------- Session file <-> Telegram backup
def _bot_call(method, **kw):
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/{method}"
    try:
        return requests.post(url, timeout=60, **kw).json()
    except Exception as e:
        print(f"Bot API {method} error: {redact(e)}")
        return {"ok": False}


def _bot_chat_candidates(raw):
    s = str(raw).strip()
    if not s:
        return []
    if not s.lstrip("-").isdigit():
        return [s]
    if s.startswith("-100"):
        return [s]
    digits = s.lstrip("-")
    return [f"-100{digits}", s]


FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{20,400}$")


def _backup_key():
    """Key for the session backup, derived from two secrets that are NOT stored in Telegram."""
    raw = hashlib.sha256(f"yt-session-backup|{TG_API_HASH}|{TG_BOT_TOKEN}".encode()).digest()
    return base64.urlsafe_b64encode(raw)


def _encrypt_bytes(data):
    from cryptography.fernet import Fernet  # authenticated encryption (AES-128-CBC + HMAC)

    return Fernet(_backup_key()).encrypt(data)


def _decrypt_if_needed(data):
    """Plain sqlite (old backups) is accepted as is; encrypted backups are decrypted. None = unusable."""
    if data[:15] == b"SQLite format 3":
        return data
    try:
        from cryptography.fernet import Fernet

        return Fernet(_backup_key()).decrypt(data)
    except Exception as e:
        print(f"Session backup could not be decrypted ({type(e).__name__}) - ignoring it.")
        return None


def _is_sqlite(path):
    try:
        with open(path, "rb") as f:
            return f.read(15) == b"SQLite format 3"
    except Exception:
        return False


def _restore_session(state):
    """Fresh GitHub runner has no files -> bring the saved session file back from Telegram."""
    if os.path.exists(SESSION_PATH) and _is_sqlite(SESSION_PATH):
        return True
    if not TG_BOT_TOKEN:
        return False
    os.makedirs(SESSION_DIR, mode=0o700, exist_ok=True)
    file_ids = []
    fid = (state.get("session_backup") or {}).get("file_id")
    if fid:
        file_ids.append(fid)
    for chat in _bot_chat_candidates(SESSION_BACKUP_CHAT):  # fallback: the pinned backup message
        info = _bot_call("getChat", json={"chat_id": chat})
        doc = ((info.get("result") or {}).get("pinned_message") or {}).get("document")
        if info.get("ok") and doc and ".session" in (doc.get("file_name") or ""):
            file_ids.append(doc["file_id"])
            break
    for fid in file_ids:
        info = _bot_call("getFile", json={"file_id": fid})
        path = (info.get("result") or {}).get("file_path")
        if not path:
            continue
        try:
            data = requests.get(f"https://api.telegram.org/file/bot{TG_BOT_TOKEN}/{path}", timeout=60).content
            data = _decrypt_if_needed(data)
            if data is None:
                continue
            tmp = SESSION_PATH + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.chmod(tmp, 0o600)
            if _is_sqlite(tmp):
                os.replace(tmp, SESSION_PATH)
                print("Session file restored from Telegram backup.")
                return True
            os.remove(tmp)
        except Exception as e:
            print(f"Session restore error: {redact(e)}")
    print("No saved session file yet - will log in from TG_SESSION_STRING.")
    return False


def _backup_session(state):
    """Upload the session file as a document (and pin it) so it is never lost."""
    global _session_dirty
    if not TG_BOT_TOKEN or not os.path.exists(SESSION_PATH) or not _is_sqlite(SESSION_PATH):
        return
    meta = state.get("session_backup") or {}
    fresh = time.time() - float(meta.get("ts", 0) or 0) < SESSION_BACKUP_EVERY_SEC
    # an old plain-text backup is always replaced by an encrypted one
    if meta.get("file_id") and meta.get("enc") and fresh and not _session_dirty:
        return
    with open(SESSION_PATH, "rb") as f:
        data = f.read()
    try:
        data = _encrypt_bytes(data)
    except Exception as e:  # never upload the session unencrypted
        print(f"Session backup skipped - encryption unavailable ({type(e).__name__}). Add 'cryptography' to requirements.txt.")
        return
    for chat in _bot_chat_candidates(SESSION_BACKUP_CHAT):
        resp = _bot_call(
            "sendDocument",
            data={"chat_id": chat, "disable_notification": "true",
                  "caption": "🔐 Encrypted session backup (auto) - DO NOT DELETE / মুছবেন না"},
            files={"document": (SESSION_NAME + ".session.enc", data)},
        )
        if not resp.get("ok"):
            continue
        res = resp["result"]
        new_meta = {
            "chat": chat,
            "message_id": res["message_id"],
            "file_id": res["document"]["file_id"],
            "enc": True,
            "ts": time.time(),
        }
        _bot_call("pinChatMessage", json={"chat_id": chat, "message_id": res["message_id"], "disable_notification": True})
        if meta.get("message_id") and meta.get("chat"):
            _bot_call("deleteMessage", json={"chat_id": meta["chat"], "message_id": meta["message_id"]})
        state["session_backup"] = new_meta
        _session_dirty = False
        print("Session file backed up to Telegram.")
        return
    print("Session backup failed: bot cannot send documents there (is the bot admin of that chat?).")


# ------------------------------------------------------- Kurigram (MTProto)
async def _start_client():
    """Prefer the saved session FILE (it keeps the peer cache). Fall back to the session string."""
    from pyrogram import Client  # Kurigram installs the `pyrogram` module

    if os.path.exists(SESSION_PATH):
        app = Client(SESSION_NAME, api_id=TG_API_ID, api_hash=TG_API_HASH,
                     workdir=SESSION_DIR, no_updates=True)
        try:
            await app.start()
            return app, "file"
        except Exception as e:  # incl. EOFError when the file has no valid login
            print(f"Saved session file unusable ({redact(e)}) - using session string.")
            try:
                await app.stop()
            except Exception:
                pass
            try:
                os.remove(SESSION_PATH)
            except OSError:
                pass

    app = Client(name=SESSION_NAME + "_mem", api_id=TG_API_ID, api_hash=TG_API_HASH,
                 session_string=TG_SESSION_STRING, in_memory=True, no_updates=True)
    await app.start()
    return app, "string"


async def _stop_client(app, mode):
    """Save the session (login + peers) into SESSION_PATH, then disconnect."""
    global _session_dirty
    try:
        await app.storage.save()
    except Exception:
        pass
    if mode == "string":
        try:
            os.makedirs(SESSION_DIR, mode=0o700, exist_ok=True)
            if os.path.exists(SESSION_PATH):
                os.remove(SESSION_PATH)
            dst = sqlite3.connect(SESSION_PATH)
            app.storage.conn.backup(dst)  # in-memory DB (auth key + peers) -> file
            dst.close()
            os.chmod(SESSION_PATH, 0o600)
            _session_dirty = True
        except Exception as e:
            print(f"Session file export error: {redact(e)}")
    else:
        _session_dirty = _session_dirty  # file mode: Pyrogram already wrote it
    try:
        await app.stop()
    except Exception as e:
        print(f"Client stop note: {redact(e)}")


def _channel_candidates():
    s = str(TG_CHANNEL_ID).strip()
    if not s.lstrip("-").isdigit():
        return [s]
    if s.startswith("-100"):
        return [int(s)]
    digits = s.lstrip("-")
    out = [int(f"-100{digits}")]
    if int(s) not in out:
        out.append(int(s))
    return out


def _is_link(v):
    v = str(v).lower()
    return v.startswith("http") or "t.me/" in v


async def _list_channel_dialogs(app, limit=300):
    out = []
    async for dialog in app.get_dialogs(limit=limit):
        chat = dialog.chat
        kind = str(getattr(chat, "type", "")).lower()
        if chat and ("channel" in kind or "supergroup" in kind or "group" in kind):
            out.append(chat)
    return out


async def _resolve_channel(app):
    """Find the working channel id (handles missing -100 prefix, links, usernames, titles, empty peer cache)."""
    raw = str(TG_CHANNEL_ID).strip()
    cands = _channel_candidates()
    last = None
    for attempt in (1, 2):
        for cand in cands:
            try:
                chat = await app.get_chat(cand)
                return chat.id
            except Exception as e:
                last = e
        if attempt == 1:
            if _is_link(raw):  # private invite link: join with the session account, then retry
                try:
                    chat = await app.join_chat(raw)
                    return chat.id
                except Exception as e:
                    last = e
            # warm the peer cache from the account's chat list; also match by title
            try:
                async for dialog in app.get_dialogs():
                    chat = dialog.chat
                    if not chat:
                        continue
                    if chat.id in cands:
                        break
                    title = (getattr(chat, "title", "") or "").strip().lower()
                    if title and title == raw.lower() and not raw.lstrip("-").isdigit():
                        return chat.id
            except Exception as e:
                print(f"Dialog warm-up note: {redact(e)}")
    raise last


async def _diagnose_channels(app):
    """Tell the owner exactly which account/channels the session can see."""
    lines = []
    try:
        me = await app.get_me()
        who = f"{me.first_name or ''} {me.last_name or ''}".strip() or "?"
        lines.append(f"🔎 **সেশন অ্যাকাউন্ট:** {who}" + (f" (@{me.username})" if me.username else "") + f" — ID `{me.id}`")
    except Exception as e:
        lines.append(f"🔎 সেশন অ্যাকাউন্ট পড়া যায়নি: `{redact(e)[:100]}`")
    lines.append(f"⚙️ **TG_CHANNEL_ID এখন:** `{str(TG_CHANNEL_ID).strip()[:60]}`")
    try:
        chats = await _list_channel_dialogs(app)
    except Exception as e:
        lines.append(f"চ্যাট লিস্ট পড়া যায়নি: `{redact(e)[:100]}`")
        return "\n".join(lines)
    if not chats:
        lines.append("❌ এই অ্যাকাউন্ট কোনো চ্যানেল/গ্রুপেই নেই। এই অ্যাকাউন্টকে চ্যানেলে যোগ করুন, অথবা যে অ্যাকাউন্ট চ্যানেলে আছে তার নতুন TG_SESSION_STRING বানান।")
    else:
        lines.append("📋 **এই অ্যাকাউন্ট যে চ্যানেল/গ্রুপ দেখতে পায় (এখান থেকে সঠিক ID নিন):**")
        for c in chats[:25]:
            lines.append(f"• {(c.title or '?')[:35]} — `{c.id}`")
    return "\n".join(lines)


PEER_HINT = (
    "\n👉 TG_SESSION_STRING যে অ্যাকাউন্টের, সেই অ্যাকাউন্টটিকে চ্যানেলের মেম্বার/অ্যাডমিন হতে হবে "
    "(শুধু বটকে অ্যাডমিন দিলে হবে না) এবং TG_CHANNEL_ID ঠিক (-100…) আছে কিনা দেখুন।"
)


def _media_of(msg):
    if msg is None or getattr(msg, "empty", False):
        return None
    if msg.video:
        return msg.video
    doc = msg.document
    if doc and (doc.mime_type or "").startswith("video/"):
        return doc
    return None


async def _scan_new_messages(app, state, channel_id):
    """Only walks messages newer than last_channel_msg_id -> unlimited queue size, no re-queue of old failures."""
    last_id = int(state.get("last_channel_msg_id", 0) or 0)
    queued = {q["msg_id"] for q in state.get("queue", [])}
    queued |= {f["msg_id"] for f in state.get("failed_queue", [])}
    max_id = last_id
    found = []
    async for msg in app.get_chat_history(channel_id, limit=0):
        if msg.id <= last_id:
            break
        max_id = max(max_id, msg.id)
        media = _media_of(msg)
        if not media or msg.id in queued:
            continue
        if is_already_uploaded(state, msg.id, media.file_unique_id):
            continue
        found.append({
            "msg_id": msg.id,
            "file_unique_id": media.file_unique_id,
            "caption": msg.caption or "",
            "file_size": media.file_size or 0,
            "duration": getattr(media, "duration", 0) or 0,
            "width": getattr(media, "width", 0) or 0,
            "height": getattr(media, "height", 0) or 0,
            "retries": 0,
        })
    known_uid = {q.get("file_unique_id") for q in state.get("queue", []) if q.get("file_unique_id")}
    known_uid |= {f.get("file_unique_id") for f in state.get("failed_queue", []) if f.get("file_unique_id")}
    added = dups = 0
    for item in reversed(found):  # oldest first -> the FIRST post of a video wins, later copies are ignored
        uid = item.get("file_unique_id")
        if uid and uid in known_uid:
            dups += 1
            continue
        if uid:
            known_uid.add(uid)
        state.setdefault("queue", []).append(item)
        added += 1
    state["last_channel_msg_id"] = max_id
    if added:
        state["new_found_this_run"] = int(state.get("new_found_this_run", 0) or 0) + added
        print(f"Queued {added} new video(s) from channel.")
    if dups:
        print(f"Ignored {dups} duplicate copy(ies) of the same video in the channel.")


async def _scan_error_notice(app, state, e):
    state["last_scan_ok"] = False
    print(f"Channel scan error: {redact(e)}")
    add_usage(state, telegram_errors=1)
    hint = ""
    if any(k in str(e) for k in ("PEER_ID_INVALID", "CHANNEL_INVALID", "CHANNEL_PRIVATE", "USER_NOT_PARTICIPANT", "USERNAME_NOT_OCCUPIED", "INVITE")):
        hint = PEER_HINT
        try:
            hint += "\n\n" + await _diagnose_channels(app)
        except Exception as de:
            print(f"Diagnose skipped: {redact(de)}")
    today = time.strftime("%Y-%m-%d")
    if os.environ.get("TRIGGER_EVENT") == "workflow_dispatch" or state.get("last_channel_err_day") != today:
        state["last_channel_err_day"] = today
        send_bot_message(
            f"⚠️ **Telegram চ্যানেল স্ক্যান ব্যর্থ:** `{redact(e)[:200]}`{hint}\n"
            f"💡 ছোট (২০ MB-এর নিচে) ভিডিও সরাসরি বটের চ্যাটেও পাঠাতে পারেন।"
        )


async def _scan_only_async(state):
    app, mode = await _start_client()
    try:
        try:
            channel_id = await _resolve_channel(app)
            await _scan_new_messages(app, state, channel_id)
            state["last_scan_ok"] = True
        except Exception as e:
            await _scan_error_notice(app, state, e)
    finally:
        await _stop_client(app, mode)


def scan_channel(state):
    """Queue newly added channel videos without downloading anything (used for the schedule plan)."""
    _ingest_inbox(state)
    if not TG_SESSION_STRING and not os.path.exists(SESSION_PATH):
        _restore_session(state)
        if not os.path.exists(SESSION_PATH):
            return
    _restore_session(state)
    try:
        asyncio.run(_scan_only_async(state))
    finally:
        try:
            _backup_session(state)
        except Exception as e:
            print(f"Session backup skipped: {redact(e)}")


async def _scan_and_download_async(state, download_dir=DOWNLOAD_DIR):
    os.makedirs(download_dir, mode=0o700, exist_ok=True)
    selected, path = None, None
    app, mode = await _start_client()

    try:
        try:
            channel_id = await _resolve_channel(app)
            await _scan_new_messages(app, state, channel_id)
            state["last_scan_ok"] = True
        except Exception as e:
            await _scan_error_notice(app, state, e)
            return None, None

        attempts = 0
        for item in list(state.get("queue", [])):
            if item.get("source") == "bot":
                continue  # videos sent to the bot are downloaded through the Bot API instead
            if attempts >= 3:
                break
            attempts += 1
            try:
                msg = await app.get_messages(channel_id, item["msg_id"])
            except Exception as e:
                print(f"get_messages error: {redact(e)}")
                add_usage(state, telegram_errors=1)
                break

            media = _media_of(msg)
            if not media:
                print(f"Message {item['msg_id']} deleted or not a video - removed from queue.")
                state["queue"] = [q for q in state["queue"] if q["msg_id"] != item["msg_id"]]
                continue

            item["file_size"] = media.file_size or item.get("file_size", 0)
            free = shutil.disk_usage(download_dir).free
            if free < item["file_size"] + MIN_DISK_FREE_BUFFER:
                move_to_failed(state, item, "Not enough temp disk space")
                add_usage(state, telegram_errors=1)
                send_bot_message(f"⚠️ **ডিস্কে জায়গা নেই** (msg `{item['msg_id']}`) — ভিডিও Failed লিস্টে গেছে।")
                continue

            # the file name comes from Telegram (untrusted) -> only a known video extension is ever used
            raw_ext = os.path.splitext(getattr(media, "file_name", "") or "")[1].lower()
            ext = raw_ext if raw_ext in ALLOWED_EXT else ".mp4"
            target = os.path.join(download_dir, f"vid_{item['msg_id']}{ext}")
            try:
                print(f"Downloading msg {item['msg_id']} ({round(item['file_size'] / 1048576)} MB)...")
                downloaded = await app.download_media(msg, file_name=target)
            except Exception as e:
                print(f"Download error: {redact(e)}")
                add_usage(state, telegram_errors=1)
                move_to_failed(state, item, f"download: {redact(e)}")
                continue

            if downloaded and os.path.exists(str(downloaded)):
                selected, path = item, str(downloaded)
                break
            add_usage(state, telegram_errors=1)
            move_to_failed(state, item, "download returned no file")
    finally:
        await _stop_client(app, mode)

    return selected, path


# ------------------------------------------- Videos sent directly to the bot
def _ingest_inbox(state):
    """bot/app.py drops one small json per received video into data/inbox/ -> move them into the queue."""
    if not os.path.isdir(INBOX_DIR):
        return
    queue = state.setdefault("queue", [])
    known_ids = {q.get("msg_id") for q in queue} | {f.get("msg_id") for f in state.get("failed_queue", [])}
    known_uid = {q.get("file_unique_id") for q in queue if q.get("file_unique_id")}
    for name in sorted(os.listdir(INBOX_DIR)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(INBOX_DIR, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            msg_id = -abs(int(data["msg_id"]))  # negative = bot message (never clashes with channel ids)
            file_id = str(data["file_id"])
            if not FILE_ID_RE.match(file_id):
                raise ValueError("bad file_id")
        except Exception as e:
            print(f"Inbox file {name} unreadable: {redact(e)}")
            continue
        uid = data.get("file_unique_id")
        dup = msg_id in known_ids or (uid and uid in known_uid) or is_already_uploaded(state, msg_id, uid)
        if not dup:
            queue.append({
                "msg_id": msg_id,
                "source": "bot",
                "bot_file_id": file_id,
                "file_unique_id": uid,
                "caption": data.get("caption", ""),
                "file_size": int(data.get("file_size", 0) or 0),
                "duration": int(data.get("duration", 0) or 0),
                "width": int(data.get("width", 0) or 0),
                "height": int(data.get("height", 0) or 0),
                "retries": 0,
            })
            known_ids.add(msg_id)
            if uid:
                known_uid.add(uid)
            print(f"Inbox: queued bot video {name}")
        try:
            os.remove(path)
        except OSError:
            pass


def _download_next_bot_video(state, download_dir=DOWNLOAD_DIR):
    os.makedirs(download_dir, mode=0o700, exist_ok=True)
    tries = 0
    for item in list(state.get("queue", [])):
        if item.get("source") != "bot":
            continue
        if tries >= 3:
            break
        tries += 1
        if not FILE_ID_RE.match(str(item.get("bot_file_id", ""))):
            move_to_failed(state, item, "invalid file id")
            continue
        info = _bot_call("getFile", json={"file_id": item.get("bot_file_id", "")})
        remote = (info.get("result") or {}).get("file_path")
        if not remote:
            reason = str(info.get("description", "unknown error"))
            add_usage(state, telegram_errors=1)
            move_to_failed(state, item, f"getFile: {reason}")
            send_bot_message(f"⚠️ **বট থেকে ভিডিও নামানো যায়নি:** `{redact(reason)[:150]}`\n(Bot API-তে সর্বোচ্চ ২০ MB)")
            continue
        size = int((info.get("result") or {}).get("file_size", 0) or item.get("file_size", 0) or 0)
        if shutil.disk_usage(download_dir).free < size + MIN_DISK_FREE_BUFFER:
            move_to_failed(state, item, "Not enough temp disk space")
            continue
        ext = os.path.splitext(remote)[1].lower()
        ext = ext if ext in ALLOWED_EXT else ".mp4"
        target = os.path.join(download_dir, f"vid_bot_{abs(item['msg_id'])}{ext}")
        try:
            print(f"Downloading bot video {item['msg_id']} ({round(size / 1048576, 1)} MB)...")
            with requests.get(f"https://api.telegram.org/file/bot{TG_BOT_TOKEN}/{remote}", stream=True, timeout=120) as r:
                r.raise_for_status()
                with open(target, "wb") as out:
                    for chunk in r.iter_content(1024 * 1024):
                        out.write(chunk)
            if os.path.getsize(target) > 0:
                return item, target
            raise RuntimeError("empty download")
        except Exception as e:
            print(f"Bot video download error: {redact(e)}")
            add_usage(state, telegram_errors=1)
            move_to_failed(state, item, f"download: {redact(e)}")
    return None, None


def fetch_next_video(state):
    _ingest_inbox(state)
    item, path = _download_next_bot_video(state)
    if item:
        return item, path  # a video sent straight to the bot: no channel / MTProto session needed
    if not TG_SESSION_STRING and not os.path.exists(SESSION_PATH):
        _restore_session(state)
        if not os.path.exists(SESSION_PATH):
            return None, None
    _restore_session(state)
    try:
        return asyncio.run(_scan_and_download_async(state))
    finally:
        try:
            _backup_session(state)
        except Exception as e:
            print(f"Session backup skipped: {redact(e)}")


async def _mark_channel_message_async(msg_id, yt_url):
    app, mode = await _start_client()
    try:
        try:
            channel_id = await _resolve_channel(app)
            reacted = False
            for emoji in ("👍", "🔥", "❤", "🎉"):  # first one the channel allows
                try:
                    await app.send_reaction(chat_id=channel_id, message_id=msg_id, emoji=emoji)
                    reacted = True
                    break
                except Exception as e:
                    print(f"Reaction {emoji} not possible: {redact(e)[:120]}")
            if not reacted:  # reactions switched off in this channel -> fall back to a reply under the video
                await app.send_message(
                    chat_id=channel_id,
                    text=f"✅ Uploaded to YouTube: {yt_url}",
                    reply_to_message_id=msg_id,
                )
        except Exception as e:
            print(f"Channel mark error: {redact(e)}")
    finally:
        await _stop_client(app, mode)


def mark_channel_message(msg_id, yt_url):
    if int(msg_id) < 0:
        return  # came from the bot chat, not from the channel
    try:
        asyncio.run(_mark_channel_message_async(msg_id, yt_url))
    except Exception as e:
        print(f"Channel mark skipped: {redact(e)}")

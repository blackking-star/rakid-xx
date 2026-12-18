import time
from datetime import datetime, timedelta

import httplib2
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from worker.config import (
    YOUTUBE_CLIENT_ID,
    YOUTUBE_CLIENT_SECRET,
    YOUTUBE_REFRESH_TOKEN,
    BST,
    UTC,
    YT_UPLOAD_COST,
    YT_WRITE_COST,
    YT_READ_COST,
    DEFAULT_VIRAL_BST,
    redact,
)
from worker.limit_guardian import add_usage

_CREDS = None
_SERVICES = {}
RETRIABLE_STATUS = {500, 502, 503, 504}


MIN_VIRAL_SAMPLE = 8  # public videos needed before the viral hours may change
MIN_HOUR_SAMPLES = 2  # an hour needs >= 2 videos before it can beat the others on score
MIN_VIDEO_AGE_DAYS = 2.0  # younger videos have not collected enough views to be compared fairly
EXPLORE_HOURS = range(6, 24)  # BST hours that may be tried out

def _get_credentials():
    """Scopes are NOT passed on purpose: a refresh request asking for a scope the token
    was never granted (e.g. analytics) fails with invalid_scope and breaks everything."""
    global _CREDS
    if _CREDS is not None and _CREDS.valid:
        return _CREDS
    creds = Credentials(
        token=None,
        refresh_token=YOUTUBE_REFRESH_TOKEN,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=YOUTUBE_CLIENT_ID,
        client_secret=YOUTUBE_CLIENT_SECRET,
    )
    creds.refresh(Request())
    _CREDS = creds
    return creds


def get_youtube_service():
    if "yt" not in _SERVICES:
        _SERVICES["yt"] = build("youtube", "v3", credentials=_get_credentials(), cache_discovery=False)
    return _SERVICES["yt"]


def get_analytics_service():
    if "an" not in _SERVICES:
        _SERVICES["an"] = build("youtubeAnalytics", "v2", credentials=_get_credentials(), cache_discovery=False)
    return _SERVICES["an"]


# ------------------------------------------------------------- sanitizers
def _clean_text(s):
    return str(s or "").replace("<", "").replace(">", "").strip()


def _clean_title(title):
    t = " ".join(_clean_text(title).split())
    return (t[:100].rstrip()) or "New Video"


def _clean_description(desc):
    d = _clean_text(desc)
    while len(d.encode("utf-8")) > 4900:
        d = d[:-50]
    return d


def _clean_tags(tags):
    out, total, seen = [], 0, set()
    for t in tags or []:
        t = _clean_text(t).lstrip("#")
        if not t or t.lower() in seen:
            continue
        if total + len(t) + 1 > 450:
            break
        seen.add(t.lower())
        out.append(t[:100])
        total += len(t) + 1
        if len(out) >= 15:
            break
    return out


# ------------------------------------------------------------------ upload
def upload_video(state, video_path, title, description, tags, privacy_status="private", publish_at_iso=None):
    youtube = get_youtube_service()
    status_body = {
        "privacyStatus": "private" if publish_at_iso else privacy_status,
        "selfDeclaredMadeForKids": False,
    }
    if publish_at_iso:
        status_body["publishAt"] = publish_at_iso

    body = {
        "snippet": {
            "title": _clean_title(title),
            "description": _clean_description(description),
            "tags": _clean_tags(tags),
            "categoryId": "22",
        },
        "status": status_body,
    }

    # File exactly as given (the logo was already added by video_editor). 32 MB chunks (multiple of 256 KB).
    media = MediaFileUpload(video_path, mimetype="video/*", chunksize=32 * 1024 * 1024, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response, retry = None, 0
    while response is None:
        try:
            progress, response = request.next_chunk()
            retry = 0
            if progress:
                print(f"Upload progress: {int(progress.progress() * 100)}%")
        except HttpError as e:
            if e.resp.status in RETRIABLE_STATUS and retry < 8:
                retry += 1
                wait = min(2 ** retry, 60)
                print(f"YouTube {e.resp.status} - retry {retry} in {wait}s")
                time.sleep(wait)
                continue
            raise
        except (OSError, httplib2.HttpLib2Error) as e:
            if retry < 8:
                retry += 1
                wait = min(2 ** retry, 60)
                print(f"Network error ({redact(e)}) - retry {retry} in {wait}s")
                time.sleep(wait)
                continue
            raise

    if "id" not in response:
        raise RuntimeError(f"Unexpected YouTube response: {redact(response)}")
    add_usage(state, youtube_units=YT_UPLOAD_COST, uploads=1)
    return response["id"]


def update_video_status(state, video_id, privacy_status, publish_at_iso=None):
    """videos.update REPLACES the whole `status` part, so the current values are read first and kept."""
    youtube = get_youtube_service()
    cur = youtube.videos().list(part="status", id=video_id).execute()
    add_usage(state, youtube_units=YT_READ_COST)
    items = cur.get("items", [])
    if not items:
        raise ValueError(f"Video {video_id} not found on this channel")

    old = items[0].get("status", {})
    new_status = {k: old[k] for k in ("embeddable", "license", "publicStatsViewable", "selfDeclaredMadeForKids") if k in old}
    new_status["privacyStatus"] = "private" if publish_at_iso else privacy_status
    if publish_at_iso:
        new_status["publishAt"] = publish_at_iso  # omitted otherwise -> clears any old schedule

    youtube.videos().update(part="status", body={"id": video_id, "status": new_status}).execute()
    add_usage(state, youtube_units=YT_WRITE_COST)
    return True


def delete_video(state, video_id):
    youtube = get_youtube_service()
    youtube.videos().delete(id=video_id).execute()
    add_usage(state, youtube_units=YT_WRITE_COST)
    return True


# --------------------------------------------------------------- analytics
def get_watch_time_analytics(state):
    try:
        analytics = get_analytics_service()
        end_date = datetime.now(BST).strftime("%Y-%m-%d")
        start_date = (datetime.now(BST) - timedelta(days=28)).strftime("%Y-%m-%d")
        resp = analytics.reports().query(
            ids="channel==MINE",
            startDate=start_date,
            endDate=end_date,
            metrics="views,estimatedMinutesWatched,averageViewDuration,subscribersGained",
        ).execute()
        rows = resp.get("rows", [])
        if rows:
            views, mins_watched, avg_dur, subs_gained = rows[0]
            return (
                f"⏱ **Last 28 Days Analytics:**\n"
                f"• Views: `{views}` | Watch Time: `{mins_watched} mins`\n"
                f"• Avg Duration: `{int(avg_dur)}s` | Subs Gained: `+{subs_gained}`"
            )
    except Exception as e:
        print(f"Analytics API note: {redact(e)[:200]}")
    return "⏱ **Analytics:** নতুন চ্যানেল বা পর্যাপ্ত Watch Time ডাটা এখনো জমেনি।"


def _pick_viral_hours(hour_scores, day_number):
    """3 best-scoring hours + 1 daily rotating TEST hour.

    Without the test hour the channel would only ever publish at its 4 current hours, only those hours
    would have data, and the best times could never change. The test hour (an hour with the fewest
    videos, >= 2 h away from the best ones) collects data; if it performs well it moves into the top 3.
    """
    avg = {h: sum(v) / len(v) for h, v in hour_scores.items()}
    solid = sorted((h for h, v in hour_scores.items() if len(v) >= MIN_HOUR_SAMPLES), key=lambda h: avg[h], reverse=True)
    weak = sorted((h for h, v in hour_scores.items() if len(v) < MIN_HOUR_SAMPLES), key=lambda h: avg[h], reverse=True)
    best = (solid + weak)[:3]

    def far_enough(h):
        return all(abs(int(h[:2]) - int(b[:2])) >= 2 for b in best)

    cands = [f"{x:02d}:00" for x in EXPLORE_HOURS]
    cands = [h for h in cands if h not in best and far_enough(h)]
    explore = None
    if cands:
        fewest = min(len(hour_scores.get(h, [])) for h in cands)
        pool = sorted(h for h in cands if len(hour_scores.get(h, [])) == fewest)
        explore = pool[day_number % len(pool)]  # a different hour every day
    hours = best + ([explore] if explore else [])
    for d in DEFAULT_VIRAL_BST:  # pad when there is little data
        if len(hours) < 4 and d not in hours:
            hours.append(d)
    return hours, explore


def analyze_channel_viral_times(state):
    """Returns (summary_text, best_hours_bst). Ranks publish hours by views+likes per day of age."""
    youtube = get_youtube_service()
    ch_resp = youtube.channels().list(part="contentDetails,statistics", mine=True).execute()
    add_usage(state, youtube_units=YT_READ_COST)

    items = ch_resp.get("items", [])
    if not items:
        return "কোনো চ্যানেল ডাটা পাওয়া যায়নি।", state.get("viral_times_bst", DEFAULT_VIRAL_BST)

    uploads_playlist = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    stats = items[0].get("statistics", {})
    head = f"Subscribers: `{stats.get('subscriberCount', 'hidden')}` | Total Views: `{stats.get('viewCount', '0')}`"

    pl_resp = youtube.playlistItems().list(part="contentDetails", playlistId=uploads_playlist, maxResults=50).execute()
    add_usage(state, youtube_units=YT_READ_COST)
    video_ids = [it["contentDetails"]["videoId"] for it in pl_resp.get("items", [])]

    if not video_ids:
        return (
            f"{head}\nচ্যানেলে এখনো কোনো ভিডিও আপলোড হয়নি।\n{get_watch_time_analytics(state)}",
            state.get("viral_times_bst", DEFAULT_VIRAL_BST),
        )

    vids_resp = youtube.videos().list(part="snippet,statistics,status", id=",".join(video_ids)).execute()
    add_usage(state, youtube_units=YT_READ_COST)

    now_utc = datetime.now(UTC)
    hour_scores, top_video, top_views = {}, None, -1
    for v in vids_resp.get("items", []):
        if v.get("status", {}).get("privacyStatus") != "public":
            continue  # private / scheduled videos have no real performance yet
        st = v.get("statistics", {})
        views, likes = int(st.get("viewCount", 0)), int(st.get("likeCount", 0))
        pub_dt = datetime.fromisoformat(v["snippet"]["publishedAt"].replace("Z", "+00:00"))
        age_days = (now_utc - pub_dt).total_seconds() / 86400
        if age_days < MIN_VIDEO_AGE_DAYS:
            continue  # too fresh to judge
        hour_key = pub_dt.astimezone(BST).strftime("%H:00")
        hour_scores.setdefault(hour_key, []).append((views + likes * 5) / age_days)
        if views > top_views:
            top_views, top_video = views, f"{v['snippet']['title'][:40]} ({views} views)"

    if not hour_scores:
        return (
            f"{head}\nএখনো কোনো Public ভিডিও নেই — ডিফল্ট ভাইরাল টাইম ব্যবহার হচ্ছে।\n{get_watch_time_analytics(state)}",
            state.get("viral_times_bst", DEFAULT_VIRAL_BST),
        )

    sample = sum(len(v) for v in hour_scores.values())
    if sample < MIN_VIRAL_SAMPLE:  # too little data -> a few videos would randomly reshuffle the publish times
        keep = state.get("viral_times_bst", DEFAULT_VIRAL_BST)
        return (
            f"{head}\nPublic ভিডিও মাত্র {sample}টি (কমপক্ষে {MIN_VIRAL_SAMPLE}টি লাগে) — "
            f"আগের Viral Time-ই রাখা হলো: `{', '.join(keep)}`\n{get_watch_time_analytics(state)}",
            keep,
        )

    best_hours, explore = _pick_viral_hours(hour_scores, datetime.now(BST).toordinal())
    state["viral_times_bst"] = best_hours

    summary = (
        f"{head}\n"
        f"Top Video: {top_video}\n"
        f"Best Viral Hours (BST): `{', '.join(best_hours)}`\n"
        f"🧪 আজকের টেস্ট ঘণ্টা (নতুন সময় যাচাই): `{explore or '—'}`\n"
        f"{get_watch_time_analytics(state)}"
    )
    return summary, best_hours

"""Puts the channel logo on every video before it is uploaded (ffmpeg, runs on the GitHub runner only).

The logo is placed SMARTLY per video:
  * a few frames are sampled and scanned for text/busy areas (burned-in captions, titles, ...);
  * the logo goes either in the clean TOP zone or in the clean BOTTOM zone - never on top of text;
  * the logo is made as big as the free space allows (and shrinks only when it has to);
  * the logo keeps its own colours; only its depth changes: bright video -> deeper (darker) logo,
    dark video -> lighter (softer) logo. No shadow, no outline, no added colour.
Everything is best-effort: on any problem the logo falls back to a safe default or the original video is used.
"""
import os
import subprocess

from worker.ai_engine import probe_video
from worker.config import redact, LOGO_FILE

# Channel 1: assets/logo.png (default). Channel 2: assets/logo_2.png (LOGO_FILE=logo_2.png in its workflow).
LOGO_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", os.path.basename(LOGO_FILE))

# ---- placement search (all values are fractions of the video width / height) ----
LOGO_WIDTH_CHOICES = (0.40, 0.34, 0.29, 0.25, 0.21, 0.18)  # biggest first (max 40% of the width); first one that fits cleanly wins
LOGO_MIN_TOP = 0.11       # keep clear of YouTube's top icons (search / menu)
LOGO_MAX_BOTTOM = 0.76    # keep clear of YouTube's channel name + caption area at the bottom
LOGO_PAD_X = 0.03         # empty margin kept around the logo, sideways
LOGO_PAD_Y = 0.035        # ... and vertically (clear gap from captions)
LOGO_PREFERRED_Y = 0.68   # when top and bottom are equally clean, stay near the old default spot
DEFAULT_CENTER_Y = 0.68   # used only if the video could not be analysed
CLEAN_DENSITY = 0.035     # share of "text-like" pixels under the logo that still counts as clean

# ---- tone: ONLY the depth of the logo's own colours changes (no shadow, no outline, no new colour) ----
# bright video -> deeper (darker) version of the same logo; dark video -> lighter (softer) version of the same logo
BRIGHT_BG = 0.58          # brightness under the logo (0 = black ... 1 = white) at/above which the logo is made deeper
LIGHT_OPACITY_MIN = 0.78  # softest the logo gets on a very dark video
DEEP_LEVEL_MAX = 0.45     # colour level of the deep logo on a just-bright video (1.0 = original colours)
DEEP_LEVEL_MIN = 0.12     # ... and on a very bright video (never pure black: 0.12)

SAMPLE_FRAMES = 12
GRID_W = 144
EDGE_THRESHOLD = 80       # |dx|+|dy| above this = sharp edge (text), on a 0-255 grey scale
ENCODE_TIMEOUT_SEC = 900


def _sample_frames(video_path, duration, width, height):
    """Returns (frames, grid_w, grid_h); each frame = bytes of grey pixels. Empty list on failure."""
    grid_h = max(8, int(round(GRID_W * height / float(width))))
    fps = (SAMPLE_FRAMES / duration) if duration and duration > 0 else 1.0
    cmd = [
        "ffmpeg", "-v", "error", "-i", video_path,
        "-vf", f"fps={fps:.5f},scale={GRID_W}:{grid_h},format=gray",
        "-frames:v", str(SAMPLE_FRAMES), "-f", "rawvideo", "-",
    ]
    res = subprocess.run(cmd, capture_output=True, timeout=180)
    raw = res.stdout or b""
    size = GRID_W * grid_h
    frames = [raw[i:i + size] for i in range(0, len(raw) - size + 1, size)]
    return frames, GRID_W, grid_h


def _integral(grid, w, h):
    """Summed-area table (h+1 rows x w+1 cols) of a flat list."""
    tbl = [[0] * (w + 1) for _ in range(h + 1)]
    for y in range(h):
        run = 0
        row, prev, cur = grid, tbl[y], tbl[y + 1]
        base = y * w
        for x in range(w):
            run += row[base + x]
            cur[x + 1] = prev[x + 1] + run
    return tbl


def _rect_sum(tbl, x0, y0, x1, y1):
    return tbl[y1][x1] - tbl[y0][x1] - tbl[y1][x0] + tbl[y0][x0]


def _analyse(video_path, duration, width, height, aspect):
    """Pick the logo size/position/tone. Returns dict(width_pct, center_y, bg, spread, density) or None."""
    frames, gw, gh = _sample_frames(video_path, duration, width, height)
    if len(frames) < 2:
        return None

    edge_tbls, lum_tbls = [], []
    for fr in frames:
        edges = [0] * (gw * gh)
        for y in range(1, gh - 1):
            base = y * gw
            for x in range(1, gw - 1):
                i = base + x
                g = abs(fr[i + 1] - fr[i - 1]) + abs(fr[i + gw] - fr[i - gw])
                if g > EDGE_THRESHOLD:
                    edges[i] = 1
        edge_tbls.append(_integral(edges, gw, gh))
        lum_tbls.append(_integral(list(fr), gw, gh))

    best_overall = None
    for wpct in LOGO_WIDTH_CHOICES:
        lw = wpct * width
        lh = lw / aspect                      # logo height in video pixels
        hfrac = lh / height                   # ... as a fraction of the video height
        px0 = int(round((0.5 - wpct / 2 - LOGO_PAD_X) * gw))
        px1 = int(round((0.5 + wpct / 2 + LOGO_PAD_X) * gw))
        px0, px1 = max(0, px0), min(gw, px1)
        best_here = None
        cy = LOGO_MIN_TOP + hfrac / 2 + LOGO_PAD_Y
        while cy + hfrac / 2 + LOGO_PAD_Y <= LOGO_MAX_BOTTOM + 1e-9:
            py0 = max(0, int(round((cy - hfrac / 2 - LOGO_PAD_Y) * gh)))
            py1 = min(gh, int(round((cy + hfrac / 2 + LOGO_PAD_Y) * gh)))
            area = max(1, (px1 - px0) * (py1 - py0))
            # worst frame decides: text may only show up in some frames
            dens = max(_rect_sum(t, px0, py0, px1, py1) / area for t in edge_tbls)
            cost = dens + 0.02 * abs(cy - LOGO_PREFERRED_Y)
            if best_here is None or cost < best_here[0]:
                best_here = (cost, dens, cy)
            cy += 0.01
        if best_here is None:
            continue
        cost, dens, cy = best_here
        # tone: brightness under the logo in every sampled frame
        py0 = max(0, int(round((cy - hfrac / 2) * gh)))
        py1 = min(gh, int(round((cy + hfrac / 2) * gh)))
        ix0 = int(round((0.5 - wpct / 2) * gw))
        ix1 = int(round((0.5 + wpct / 2) * gw))
        area = max(1, (ix1 - ix0) * (py1 - py0))
        lums = sorted(_rect_sum(t, ix0, py0, ix1, py1) / area / 255.0 for t in lum_tbls)
        bg = lums[len(lums) // 2]
        spread = (lums[min(len(lums) - 1, int(len(lums) * 0.9))], lums[int(len(lums) * 0.1)])
        cand = {"width_pct": wpct, "center_y": cy, "bg": bg, "spread": spread, "density": dens}
        if dens <= CLEAN_DENSITY:
            return cand                      # biggest size that fits cleanly
        # remember the least-bad option (favour bigger logos slightly)
        score = dens + 0.15 * (LOGO_WIDTH_CHOICES[0] - wpct)
        if best_overall is None or score < best_overall[0]:
            best_overall = (score, cand)
    return best_overall[1] if best_overall else None


def _logo_filter(logo_w, bg):
    """ffmpeg filter for the logo's depth. Returns (mode, filter, level, opacity).

    The logo keeps its own colours: all channels are scaled by the SAME factor (deeper = darker version of the
    same logo, lighter = more see-through version of the same logo). Nothing else is added.
    """
    base = f"[1:v]format=rgba,scale={logo_w}:-1"
    if bg >= BRIGHT_BG:
        t = min(1.0, (bg - BRIGHT_BG) / (1.0 - BRIGHT_BG))
        level = round(DEEP_LEVEL_MAX - (DEEP_LEVEL_MAX - DEEP_LEVEL_MIN) * t, 3)
        opacity = 1.0
        mode = "deep"
    else:
        level = 1.0
        opacity = round(LIGHT_OPACITY_MIN + (1.0 - LIGHT_OPACITY_MIN) * (bg / BRIGHT_BG), 3)
        mode = "light"
    chain = f"{base},colorchannelmixer=rr={level}:gg={level}:bb={level}:aa={opacity}[lg]"
    return mode, chain, level, opacity


def add_logo(video_path):
    """Returns (path_to_upload, status). Never raises: on any problem the ORIGINAL video is used.

    status: 'ok' | 'disabled' | 'no_logo' | 'failed: <reason>'
    """
    if os.environ.get("ADD_LOGO", "1").strip() == "0":
        return video_path, "disabled"
    if not os.path.exists(LOGO_PATH):
        return video_path, "no_logo"

    out_path = os.path.splitext(video_path)[0] + "_logo.mp4"
    try:
        duration, width, height = probe_video(video_path)
        if width <= 0 or height <= 0:
            return video_path, "failed: video size unknown"

        # logo aspect ratio (width / height) from the PNG header
        aspect = 2.36
        try:
            with open(LOGO_PATH, "rb") as f:
                head = f.read(24)
            lw0, lh0 = int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
            if lw0 > 0 and lh0 > 0:
                aspect = lw0 / lh0
        except Exception:
            pass

        plan = None
        try:
            plan = _analyse(video_path, duration, width, height, aspect)
        except Exception as e:
            print(f"Logo analysis skipped (using default spot): {redact(e)}")
        if plan is None:
            plan = {"width_pct": LOGO_WIDTH_CHOICES[0], "center_y": DEFAULT_CENTER_Y,
                    "bg": 0.2, "spread": (0.3, 0.1), "density": -1}

        logo_w = max(2, int(round(width * plan["width_pct"] / 2)) * 2)  # even number for the encoder
        mode, logo_chain, level, opacity = _logo_filter(logo_w, plan["bg"])
        graph = (
            f"{logo_chain};"
            f"[0:v][lg]overlay=x=(W-w)/2:y=H*{plan['center_y']:.4f}-h/2:format=auto,"
            f"scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p[v]"
        )
        print(f"Logo plan: width={plan['width_pct']:.0%} centre_y={plan['center_y']:.0%} "
              f"bg_brightness={plan['bg']:.2f} tone={mode} level={level} opacity={opacity} text_density={plan['density']:.3f}")
        def _encode(audio_args):
            cmd = [
                "ffmpeg", "-y", "-i", video_path, "-i", LOGO_PATH,
                "-filter_complex", graph,
                "-map", "[v]", "-map", "0:a?",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                *audio_args, "-movflags", "+faststart",
                out_path,
            ]
            return subprocess.run(cmd, capture_output=True, text=True, timeout=ENCODE_TIMEOUT_SEC)

        res = _encode(["-c:a", "copy"])
        if res.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
            res = _encode(["-c:a", "aac", "-b:a", "128k"])  # audio that cannot be copied into mp4 -> re-encode
        if res.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
            tail = (res.stderr or "").strip().splitlines()[-1:] or ["unknown ffmpeg error"]
            raise RuntimeError(tail[0][:200])
        print(f"Logo added: {os.path.getsize(video_path) // 1024} KB -> {os.path.getsize(out_path) // 1024} KB")
        return out_path, "ok"
    except Exception as e:
        print(f"Logo skipped: {redact(e)}")
        if os.path.exists(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass
        return video_path, f"failed: {redact(e)[:150]}"

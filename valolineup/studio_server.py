#!/usr/bin/env python3
"""
Local companion server for ValoLineup Studio.

Features:
- Serves studio.html, index.html, and ./assets/ on http://127.0.0.1:8765
- Downloads source videos via yt-dlp into ./studio_cache/ (or accepts local uploads)
- Streams source & draft videos with HTTP Range support
- Runs Hybrid Lineup Detection:
    1) Free Local Detector (YouTube chapters + description timestamps + ffmpeg/PIL visual sky-aim & scene cuts)
    2) Optional Gemini API Detector (timestamped keyframes + video context -> structured lineup markers)
- Chops video segments via ffmpeg and publishes 1-by-1 files (.json + .mp4) into ./drafts/
- Lets you review, delete, or Approve drafts -> move into ./lineups/
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

try:
    from PIL import Image, ImageChops, ImageStat
except ImportError:
    Image = None  # type: ignore

try:
    import requests
except ImportError:
    requests = None  # type: ignore

ROOT_DIR = Path(__file__).resolve().parent
BIN_DIR = ROOT_DIR / "bin"
CACHE_DIR = ROOT_DIR / "studio_cache"
DRAFTS_DIR = ROOT_DIR / "drafts"
LINEUPS_DIR = ROOT_DIR / "lineups"


def find_yt_dlp() -> str | None:
    local_bin = BIN_DIR / "yt-dlp"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    return shutil.which("yt-dlp")


def get_yt_dlp_version() -> str:
    bin_path = find_yt_dlp()
    if not bin_path:
        return ""
    try:
        res = subprocess.run([bin_path, "--version"], capture_output=True, text=True, timeout=5)
        return res.stdout.strip()
    except Exception:
        return ""

STREAM_CHUNK_SIZE = 64 * 1024
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB local source video
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
TS_LINE_RE = re.compile(r"(?:^|\s)(\d{1,2}:)?(\d{1,2}):(\d{2})(?:\s*[-–—|:]\s*|\s+)(.+)$")

KNOWN_MAPS = [
    "Abyss", "Ascent", "Bind", "Breeze", "Corrode", "Fracture",
    "Haven", "Icebox", "Lotus", "Pearl", "Split", "Summit", "Sunset",
]
KNOWN_AGENTS = ["Sova", "Brim", "Kayo", "Miks"]
LOCK = threading.Lock()
DOWNLOAD_JOBS: dict[str, dict] = {}
PROGRESS_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%.*?at\s+(\S+).*?ETA\s+(\S+)")
PROGRESS_SIMPLE_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")


def ensure_dirs() -> None:
    for d in (CACHE_DIR, DRAFTS_DIR, LINEUPS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return (s[:42] or "lineup")


def fmt_time(sec: float) -> str:
    sec = max(0.0, float(sec))
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def infer_meta_from_text(text: str) -> dict:
    low = (text or "").lower()
    out: dict[str, str] = {}
    for m in KNOWN_MAPS:
        if re.search(rf"\b{re.escape(m.lower())}\b", low):
            out["map"] = m
            break
    if "sova" in low:
        out["agent"] = "Sova"
    elif "brim" in low:
        out["agent"] = "Brim"
    elif "kayo" in low or "kay/o" in low:
        out["agent"] = "Kayo"
    elif "miks" in low:
        out["agent"] = "Miks"

    if "2x shock" in low or "double shock" in low:
        out["ability"] = "2x Shock"
    elif "shock" in low:
        out["ability"] = "Shock"
    elif "recon" in low:
        out["ability"] = "Recon"
    elif "knife" in low or "zero/point" in low:
        out["ability"] = "Knife"
    elif "flash" in low:
        out["ability"] = "Flash"
    elif "m-pulse" in low or "pulse" in low:
        out["ability"] = "M-Pulse"
    elif "molly" in low or "incendiary" in low or "frag" in low:
        out["ability"] = "Molly"

    if "defense" in low or "defend" in low or "retake" in low:
        out["side"] = "Defense"
    elif "attack" in low or "post-plant" in low or "post plant" in low:
        out["side"] = "Attack"
    return out


def probe_duration(video_path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            res = subprocess.run(
                [
                    ffprobe, "-v", "error",
                    "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    str(video_path),
                ],
                capture_output=True, text=True, timeout=15,
            )
            val = float(res.stdout.strip())
            if val > 0:
                return val
        except Exception:
            pass
    return 0.0


def list_sources() -> list[dict]:
    ensure_dirs()
    out = []
    for meta_path in sorted(CACHE_DIR.glob("*.meta.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            vfile = data.get("videoFile")
            if vfile and (CACHE_DIR / vfile).is_file():
                out.append(data)
        except Exception:
            continue
    return out


def load_source_meta(source_id: str) -> dict | None:
    if not SAFE_NAME_RE.match(source_id):
        return None
    meta_path = CACHE_DIR / f"{source_id}.meta.json"
    if not meta_path.is_file():
        return None
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None


def list_drafts() -> list[dict]:
    ensure_dirs()
    items = []
    for jp in sorted(DRAFTS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(jp.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("id"):
                data["_jsonFile"] = jp.name
                items.append(data)
        except Exception:
            continue
    return items


def list_lineups_disk() -> list[dict]:
    ensure_dirs()
    items = []
    for jp in sorted(LINEUPS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(jp.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("id"):
                if data.get("agent") == "Mix":
                    data["agent"] = "Miks"
                data["_jsonFile"] = jp.name
                items.append(data)
        except Exception:
            continue
    items.sort(key=lambda x: str(x.get("createdAt") or ""), reverse=True)
    return items


def rebuild_lineups_manifest() -> int:
    """Write ./lineups/index.js so index.html works directly via file:// without running any server."""
    items = list_lineups_disk()
    clean_items = []
    for it in items:
        copy = {k: v for k, v in it.items() if not k.startswith("_")}
        clean_items.append(copy)
    js = (
        "// Auto-generated from 1-by-1 .json files in ./lineups/ so index.html runs without a terminal.\n"
        "window.VALO_LOCAL_LINEUPS = "
        + json.dumps(clean_items, indent=2, ensure_ascii=False)
        + ";\n"
    )
    (LINEUPS_DIR / "index.js").write_text(js, encoding="utf-8")
    return len(clean_items)


def save_lineup_disk(payload: dict, existing: dict | None = None) -> dict:
    ensure_dirs()
    lid = existing["id"] if existing else (str(payload.get("id") or "").strip() or uuid.uuid4().hex[:12])
    title = str(payload.get("title") or "").strip()
    map_name = str(payload.get("map") or "").strip()
    agent = str(payload.get("agent") or "Sova").strip()
    if agent == "Mix":
        agent = "Miks"
    ability = str(payload.get("ability") or "").strip()
    side = "Defense" if str(payload.get("side") or "").strip() == "Defense" else "Attack"
    notes = str(payload.get("notes") or "").strip()
    tags = [str(t).strip() for t in (payload.get("tags") or []) if str(t).strip()]
    coords = payload.get("coords") if isinstance(payload.get("coords"), dict) else {"stand": None, "bounces": [], "land": None}
    bulk_group = payload.get("bulkGroupId") or None
    no_clump = bool(payload.get("noClump", False))
    archived = bool(payload.get("archived", False))
    video_file = str(payload.get("videoFile") or (existing.get("videoFile") if existing else "") or "").strip()

    if not title or not map_name or not video_file or not SAFE_NAME_RE.match(video_file):
        raise ValueError("Title, map, and valid videoFile are required.")
    video_path = LINEUPS_DIR / video_file
    if not video_path.is_file():
        raise FileNotFoundError(f"Lineup video '{video_file}' not found in lineups/.")

    base = f"{slugify(map_name)}-{slugify(agent)}-{slugify(title)}-{lid}"
    ext = video_path.suffix.lower() if video_path.suffix.lower() in {".mp4", ".webm"} else ".mp4"
    new_json_name = f"{base}.json"
    new_video_name = f"{base}{ext}"

    # Rename video file to keep clean 1-by-1 naming if title/map/agent changed
    if video_file != new_video_name and not (LINEUPS_DIR / new_video_name).exists():
        shutil.move(str(video_path), str(LINEUPS_DIR / new_video_name))
        video_file = new_video_name
        video_path = LINEUPS_DIR / video_file

    now = datetime.now(timezone.utc).isoformat()
    record = {
        "id": lid,
        "title": title,
        "map": map_name,
        "agent": agent,
        "ability": ability,
        "side": side,
        "tags": tags,
        "notes": notes,
        "coords": coords,
        "bulkGroupId": bulk_group,
        "noClump": no_clump,
        "archived": archived,
        "videoFile": video_file,
        "videoSize": video_path.stat().st_size,
        "createdAt": (existing.get("createdAt") if existing else None) or payload.get("createdAt") or now,
        "updatedAt": now,
    }
    (LINEUPS_DIR / new_json_name).write_text(
        json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    old_json = existing.get("_jsonFile") if existing else None
    if old_json and old_json != new_json_name:
        (LINEUPS_DIR / old_json).unlink(missing_ok=True)
    old_vid = existing.get("videoFile") if existing else None
    if old_vid and old_vid != video_file and SAFE_NAME_RE.match(old_vid):
        (LINEUPS_DIR / old_vid).unlink(missing_ok=True)
    record["_jsonFile"] = new_json_name
    rebuild_lineups_manifest()
    return record


def cleanup_source_files(source_id: str) -> None:
    for p in CACHE_DIR.glob(f"{source_id}.*"):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def start_download_job(url: str, max_height: int = 720) -> dict:
    yt_dlp = find_yt_dlp()
    if not yt_dlp:
        raise RuntimeError("yt-dlp is not installed on this machine.")

    ensure_dirs()
    job_id = uuid.uuid4().hex[:10]
    source_id = job_id
    job = {
        "jobId": job_id,
        "status": "starting",  # starting | downloading | merging | done | error | cancelled
        "percent": 0.0,
        "speed": "",
        "eta": "",
        "message": "Fetching video info...",
        "source": None,
        "error": "",
        "_proc": None,
        "_cancelled": False,
    }
    with LOCK:
        DOWNLOAD_JOBS[job_id] = job

    def worker() -> None:
        has_ffmpeg = bool(shutil.which("ffmpeg"))
        h = max(360, min(1080, int(max_height or 720)))
        # Prefer fast H.264 (avc1) over heavy AV1 so downloads & ffmpeg chopping are much faster
        fmt = (
            f"bv*[vcodec^=avc1][height<={h}]+ba[ext=m4a]/bv*[height<={h}][ext=mp4]+ba[ext=m4a]/bv*[height<={h}]+ba/b[height<={h}]/best"
            if has_ffmpeg
            else f"b[height<={h}][ext=mp4]/b[ext=mp4]/best"
        )
        out_template = str(CACHE_DIR / f"{source_id}.%(ext)s")
        base_cmd = [
            yt_dlp,
            "--no-playlist",
            "--newline",
            "--concurrent-fragments", "4",
            "--write-info-json",
            "-f", fmt,
            "-o", out_template,
        ]
        if has_ffmpeg:
            base_cmd.extend(["--merge-output-format", "mp4"])

        attempts = [
            base_cmd + [url],
            base_cmd + ["--extractor-args", "youtube:player_client=android,ios,web_safari", url],
        ]

        last_err = "yt-dlp failed"
        succeeded = False
        for attempt_idx, cmd in enumerate(attempts):
            if job["_cancelled"]:
                break
            if attempt_idx > 0:
                cleanup_source_files(source_id)
                job["message"] = "Retrying with alternate YouTube client..."
                job["percent"] = 0.0

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            job["_proc"] = proc
            tail_lines: list[str] = []

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                tail_lines.append(line)
                if len(tail_lines) > 25:
                    tail_lines.pop(0)

                if "[Merger]" in line or "Merging formats" in line:
                    job["status"] = "merging"
                    job["percent"] = 99.0
                    job["message"] = "Merging video & audio..."
                    continue

                m = PROGRESS_RE.search(line)
                if m:
                    job["status"] = "downloading"
                    job["percent"] = float(m.group(1))
                    job["speed"] = m.group(2)
                    job["eta"] = m.group(3)
                    job["message"] = f"Downloading {m.group(1)}% at {m.group(2)} (ETA {m.group(3)})"
                else:
                    ms = PROGRESS_SIMPLE_RE.search(line)
                    if ms:
                        job["status"] = "downloading"
                        job["percent"] = float(ms.group(1))
                        job["message"] = f"Downloading {ms.group(1)}%..."

            ret = proc.wait()
            job["_proc"] = None
            if job["_cancelled"]:
                cleanup_source_files(source_id)
                job["status"] = "cancelled"
                job["message"] = "Download cancelled."
                return
            if ret == 0:
                succeeded = True
                break
            last_err = "\n".join(tail_lines[-8:]) or "yt-dlp failed"

        if not succeeded:
            cleanup_source_files(source_id)
            job["status"] = "error"
            job["error"] = last_err[-600:]
            job["message"] = "Download failed."
            return

        video_candidates = [
            p for p in CACHE_DIR.glob(f"{source_id}.*")
            if p.suffix.lower() in {".mp4", ".webm", ".mkv"} and not p.name.endswith(".info.json")
        ]
        if not video_candidates:
            job["status"] = "error"
            job["error"] = "Download finished, but no video file was produced."
            return
        video_path = video_candidates[0]

        info = {}
        info_path = CACHE_DIR / f"{source_id}.info.json"
        if info_path.is_file():
            try:
                info = json.loads(info_path.read_text(encoding="utf-8"))
            except Exception:
                info = {}
            info_path.unlink(missing_ok=True)

        duration = float(info.get("duration") or 0) or probe_duration(video_path)
        chapters = []
        for ch in info.get("chapters") or []:
            if isinstance(ch, dict) and ch.get("start_time") is not None:
                chapters.append({
                    "title": str(ch.get("title") or "").strip(),
                    "start": float(ch.get("start_time") or 0),
                    "end": float(ch.get("end_time") or 0),
                })

        meta = {
            "id": source_id,
            "title": str(info.get("title") or video_path.stem).strip(),
            "url": url,
            "duration": duration,
            "chapters": chapters,
            "description": str(info.get("description") or "")[:12000],
            "videoFile": video_path.name,
            "size": video_path.stat().st_size,
            "createdAt": datetime.now(timezone.utc).isoformat(),
        }
        (CACHE_DIR / f"{source_id}.meta.json").write_text(
            json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        job["status"] = "done"
        job["percent"] = 100.0
        job["message"] = "Done!"
        job["source"] = meta

    threading.Thread(target=worker, daemon=True).start()
    return {k: v for k, v in job.items() if not k.startswith("_")}


def cancel_download_job(job_id: str) -> bool:
    with LOCK:
        job = DOWNLOAD_JOBS.get(job_id)
    if not job:
        return False
    job["_cancelled"] = True
    proc = job.get("_proc")
    if proc and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
    cleanup_source_files(job_id)
    job["status"] = "cancelled"
    job["message"] = "Download cancelled."
    return True


def parse_description_timestamps(description: str, duration: float) -> list[dict]:
    found = []
    for line in (description or "").splitlines():
        m = TS_LINE_RE.search(line.strip())
        if not m:
            continue
        h_str, m_str, s_str, label = m.groups()
        hours = int(h_str[:-1]) if h_str else 0
        start = hours * 3600 + int(m_str) * 60 + int(s_str)
        if duration > 0 and start >= duration:
            continue
        clean_label = re.sub(r"\s+", " ", label).strip(" -–—|:")
        if not clean_label or clean_label.lower() in {"intro", "outro", "subscribe"}:
            continue
        found.append({"start": float(start), "label": clean_label})

    found.sort(key=lambda x: x["start"])
    markers = []
    for idx, item in enumerate(found):
        next_start = found[idx + 1]["start"] if idx + 1 < len(found) else (duration or item["start"] + 15.0)
        end = min(next_start, item["start"] + 18.0)
        if end <= item["start"] + 2.0:
            end = item["start"] + 10.0
        inferred = infer_meta_from_text(item["label"])
        markers.append({
            "id": uuid.uuid4().hex[:8],
            "start": round(item["start"], 1),
            "end": round(end, 1),
            "title": item["label"][:80],
            "source": "description",
            "reason": "Timestamp from video description",
            "confidence": 0.85,
            **inferred,
        })
    return markers


def extract_frames_ffmpeg(video_path: Path, tmp_dir: Path, step_sec: float, width: int = 320, max_frames: int = 160) -> list[tuple[float, Path]]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return []
    fps = 1.0 / max(0.5, step_sec)
    pattern = str(tmp_dir / "frame_%05d.jpg")
    cmd = [
        ffmpeg, "-v", "error",
        "-i", str(video_path),
        "-vf", f"fps={fps:.5f},scale={width}:-2",
        "-q:v", "5",
        "-frames:v", str(max_frames),
        pattern,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if res.returncode != 0:
        return []
    frames = sorted(tmp_dir.glob("frame_*.jpg"))
    return [(i * step_sec, f) for i, f in enumerate(frames)]


def detect_visual_candidates(video_path: Path, duration: float) -> tuple[list[dict], bool]:
    if not shutil.which("ffmpeg") or Image is None:
        return [], False

    step = 2.0 if (duration <= 0 or duration <= 300) else max(2.5, duration / 140.0)
    markers: list[dict] = []

    with tempfile.TemporaryDirectory(prefix="valo_frames_") as td:
        frames = extract_frames_ffmpeg(video_path, Path(td), step_sec=step, width=256, max_frames=160)
        if len(frames) < 3:
            return [], True

        prev_img = None
        sky_run_start = None
        sky_peak = 0.0
        diffs = []
        sky_scores = []

        for t, fp in frames:
            with Image.open(fp) as raw:
                im = raw.convert("RGB")
                w, h = im.size
                # Upper 42% sky-aim heuristic: bright/blue-ish low-variance top region when aiming up
                top = im.crop((0, 0, w, int(h * 0.42)))
                stat = ImageStat.Stat(top)
                r_m, g_m, b_m = stat.mean
                std_avg = sum(stat.stddev) / 3.0
                bright = (r_m + g_m + b_m) / 3.0
                blue_bias = b_m - (r_m * 0.5 + g_m * 0.5)
                sky_score = 0.0
                if bright > 115 and std_avg < 62:
                    sky_score = min(1.0, (bright - 105) / 110.0 + max(0.0, blue_bias) / 90.0)
                sky_scores.append((t, sky_score))

                diff_val = 0.0
                if prev_img is not None:
                    diff = ImageChops.difference(im, prev_img)
                    diff_val = sum(ImageStat.Stat(diff).mean) / 3.0
                diffs.append((t, diff_val))
                prev_img = im.copy()

        # 1) Sky-aim windows (typical when aiming into the sky for a lineup)
        for t, sc in sky_scores:
            if sc >= 0.48:
                if sky_run_start is None:
                    sky_run_start = t
                    sky_peak = sc
                else:
                    sky_peak = max(sky_peak, sc)
            else:
                if sky_run_start is not None:
                    start = max(0.0, sky_run_start - 2.0)
                    end = min(duration or (t + 6.0), t + 5.0)
                    if end - start >= 4.0:
                        markers.append({
                            "id": uuid.uuid4().hex[:8],
                            "start": round(start, 1),
                            "end": round(end, 1),
                            "title": f"Potential Lineup ({fmt_time(start)})",
                            "source": "visual",
                            "reason": "Sky-aim camera angle detected",
                            "confidence": round(min(0.92, 0.55 + sky_peak * 0.35), 2),
                        })
                    sky_run_start = None
                    sky_peak = 0.0

        # 2) Strong scene cuts (clip transitions between lineups)
        vals = [d for _, d in diffs if d > 0]
        if vals:
            avg_d = sum(vals) / len(vals)
            thresh = max(28.0, avg_d * 2.1)
            last_cut = -20.0
            for t, d in diffs:
                if d >= thresh and (t - last_cut) >= 8.0:
                    last_cut = t
                    # Skip if already inside a sky-aim marker
                    if any(abs(m["start"] - t) < 6.0 for m in markers):
                        continue
                    end = min(duration or (t + 12.0), t + 12.0)
                    markers.append({
                        "id": uuid.uuid4().hex[:8],
                        "start": round(t, 1),
                        "end": round(end, 1),
                        "title": f"Scene Cut ({fmt_time(t)})",
                        "source": "visual",
                        "reason": "Sharp clip transition detected",
                        "confidence": 0.62,
                    })

    markers.sort(key=lambda m: m["start"])
    return markers[:40], True


def run_local_detection(source_id: str) -> dict:
    meta = load_source_meta(source_id)
    if not meta:
        raise FileNotFoundError("Source video not found.")
    video_path = CACHE_DIR / meta["videoFile"]
    duration = float(meta.get("duration") or 0) or probe_duration(video_path)
    title_inferred = infer_meta_from_text(meta.get("title", ""))

    markers: list[dict] = []

    # 1. YouTube Chapters
    for ch in meta.get("chapters") or []:
        label = (ch.get("title") or "").strip()
        if not label or label.lower() in {"intro", "outro", "subscribe"}:
            continue
        start = float(ch.get("start") or 0)
        end = float(ch.get("end") or 0)
        if end <= start + 1.0:
            end = min(duration or (start + 15.0), start + 15.0)
        inferred = {**title_inferred, **infer_meta_from_text(label)}
        markers.append({
            "id": uuid.uuid4().hex[:8],
            "start": round(start, 1),
            "end": round(end, 1),
            "title": label[:80],
            "source": "chapter",
            "reason": "YouTube chapter marker",
            "confidence": 0.94,
            **inferred,
        })

    # 2. Description timestamps (if no chapters found)
    if not markers and meta.get("description"):
        desc_markers = parse_description_timestamps(meta["description"], duration)
        for dm in desc_markers:
            for k, v in title_inferred.items():
                dm.setdefault(k, v)
        markers.extend(desc_markers)

    # 3. Visual sky-aim & scene-cut detector (when ffmpeg is installed)
    visual_markers, used_visual = detect_visual_candidates(video_path, duration)
    for vm in visual_markers:
        if any(abs(existing["start"] - vm["start"]) < 5.0 for existing in markers):
            continue
        for k, v in title_inferred.items():
            vm.setdefault(k, v)
        markers.append(vm)

    markers.sort(key=lambda m: m["start"])
    note = ""
    if not used_visual:
        note = "ffmpeg is not installed yet — showing chapter/description timestamps only. Install ffmpeg (sudo apt install ffmpeg) to enable visual sky-aim & scene detection."
    return {"markers": markers, "usedVisual": used_visual, "note": note}


def run_gemini_detection(source_id: str, api_key: str, model: str = "gemini-2.5-flash") -> dict:
    if not api_key:
        raise ValueError("Gemini API key is required. Add it in Studio Config.")
    if requests is None:
        raise RuntimeError("Python 'requests' library is not installed.")

    meta = load_source_meta(source_id)
    if not meta:
        raise FileNotFoundError("Source video not found.")
    video_path = CACHE_DIR / meta["videoFile"]
    duration = float(meta.get("duration") or 0) or probe_duration(video_path)

    parts: list[dict] = []
    has_frames = False

    prompt = (
        "You are an expert Valorant coach analyzing a Valorant lineup video to find EVERY potential lineup clip.\n"
        f"Video title: {meta.get('title', '')}\n"
        f"Video duration seconds: {round(duration, 1)}\n"
        f"Known maps: {', '.join(KNOWN_MAPS)}\n"
        f"Known agents: {', '.join(KNOWN_AGENTS)} (use 'Brim' for Brimstone, 'Kayo' for KAY/O)\n"
        "Known abilities: Sova (Recon, Shock, 2x Shock), Brim (Molly), Kayo (Knife, Flash, Molly), Miks (M-Pulse).\n"
    )
    if meta.get("chapters"):
        prompt += f"Chapters: {json.dumps(meta['chapters'][:40])}\n"
    if meta.get("description"):
        prompt += f"Description excerpt:\n{meta['description'][:2500]}\n"

    prompt += (
        "\nReturn ONLY a valid JSON array (no markdown fences, no commentary) of potential lineups.\n"
        "Each element must be an object with:\n"
        '  "start": number (seconds, start of standing spot / setup),\n'
        '  "end": number (seconds, after projectile lands),\n'
        '  "title": string (concise lineup name, e.g. "A Default Post-Plant from A Main"),\n'
        '  "map": string (one of the known maps or ""),\n'
        '  "agent": string ("Sova", "Brim", "Kayo", or "Miks"),\n'
        '  "ability": string (e.g. "Recon", "Shock", "2x Shock", "Molly", "Knife", "Flash", "M-Pulse"),\n'
        '  "side": "Attack" or "Defense",\n'
        '  "notes": string (short HUD/crosshair cue if visible),\n'
        '  "confidence": number (0.0 to 1.0)\n'
    )
    parts.append({"text": prompt})

    if shutil.which("ffmpeg"):
        max_frames = 32
        step = max(2.0, (duration / max_frames) if duration > 0 else 4.0)
        with tempfile.TemporaryDirectory(prefix="valo_gemini_") as td:
            frames = extract_frames_ffmpeg(video_path, Path(td), step_sec=step, width=512, max_frames=max_frames)
            for t, fp in frames:
                has_frames = True
                parts.append({"text": f"Frame at {round(t, 1)}s ({fmt_time(t)}):"})
                b64 = base64.b64encode(fp.read_bytes()).decode("ascii")
                parts.append({"inline_data": {"mime_type": "image/jpeg", "data": b64}})

    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    resp = requests.post(
        endpoint,
        params={"key": api_key},
        json={
            "contents": [{"parts": parts}],
            "generationConfig": {
                "temperature": 0.2,
                "responseMimeType": "application/json",
            },
        },
        timeout=120,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Gemini API error ({resp.status_code}): {resp.text[:400]}")

    body = resp.json()
    text_out = ""
    for cand in body.get("candidates") or []:
        for p in (cand.get("content") or {}).get("parts") or []:
            if "text" in p:
                text_out += p["text"]

    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text_out.strip(), flags=re.IGNORECASE)
    parsed = json.loads(cleaned)
    if not isinstance(parsed, list):
        raise RuntimeError("Gemini did not return a JSON array of markers.")

    markers = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        start = max(0.0, float(item.get("start") or 0))
        end = float(item.get("end") or (start + 12.0))
        if end <= start + 1.0:
            end = start + 10.0
        agent = str(item.get("agent") or "").strip()
        if agent.lower().startswith("brim"):
            agent = "Brim"
        elif "kay" in agent.lower():
            agent = "Kayo"
        elif agent.lower() == "sova":
            agent = "Sova"
        elif agent.lower() == "miks":
            agent = "Miks"
        elif agent not in KNOWN_AGENTS:
            agent = ""

        map_name = str(item.get("map") or "").strip()
        matched_map = next((m for m in KNOWN_MAPS if m.lower() == map_name.lower()), "")

        markers.append({
            "id": uuid.uuid4().hex[:8],
            "start": round(start, 1),
            "end": round(end, 1),
            "title": str(item.get("title") or f"AI Lineup ({fmt_time(start)})")[:80],
            "map": matched_map,
            "agent": agent,
            "ability": str(item.get("ability") or "").strip(),
            "side": "Defense" if str(item.get("side") or "").lower().startswith("def") else "Attack",
            "notes": str(item.get("notes") or "").strip(),
            "source": "gemini",
            "reason": f"Gemini AI ({'frames + metadata' if has_frames else 'metadata only'})",
            "confidence": round(max(0.0, min(1.0, float(item.get("confidence") or 0.8))), 2),
        })

    markers.sort(key=lambda m: m["start"])
    note = "" if has_frames else "Sent video metadata only (install ffmpeg for full visual frame analysis)."
    return {"markers": markers, "usedFrames": has_frames, "note": note}


def chop_and_publish_draft(payload: dict) -> dict:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required to chop videos. Install it with: sudo apt install ffmpeg")

    source_id = str(payload.get("sourceId") or "").strip()
    meta = load_source_meta(source_id)
    if not meta:
        raise FileNotFoundError("Source video not found.")
    src_path = CACHE_DIR / meta["videoFile"]

    start = float(payload.get("start") or 0)
    end = float(payload.get("end") or 0)
    if start < 0 or end <= start + 0.3:
        raise ValueError("Invalid trim range: End time must be greater than Start time.")
    clip_dur = end - start

    title = str(payload.get("title") or "").strip()
    map_name = str(payload.get("map") or "").strip()
    agent = str(payload.get("agent") or "Sova").strip()
    ability = str(payload.get("ability") or "").strip()
    side = "Defense" if str(payload.get("side") or "").strip() == "Defense" else "Attack"
    notes = str(payload.get("notes") or "").strip()
    tags = [str(t).strip() for t in (payload.get("tags") or []) if str(t).strip()]
    coords = payload.get("coords") if isinstance(payload.get("coords"), dict) else {"stand": None, "bounces": [], "land": None}

    if not title:
        raise ValueError("Title is required.")
    if map_name not in KNOWN_MAPS:
        raise ValueError("Please select a valid Valorant map.")

    ensure_dirs()
    lineup_id = uuid.uuid4().hex[:12]
    base = f"{slugify(map_name)}-{slugify(agent)}-{slugify(title)}-{lineup_id}"
    video_name = f"{base}.mp4"
    json_name = f"{base}.json"
    dest_video = DRAFTS_DIR / video_name
    dest_json = DRAFTS_DIR / json_name

    # Fast, frame-accurate H.264/AAC cut
    cmd = [
        ffmpeg, "-y",
        "-ss", f"{start:.3f}",
        "-i", str(src_path),
        "-t", f"{clip_dur:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        str(dest_video),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if res.returncode != 0:
        # Fallback to stream copy if libx264 isn't available in user's ffmpeg build
        fallback_cmd = [
            ffmpeg, "-y",
            "-ss", f"{start:.3f}",
            "-i", str(src_path),
            "-t", f"{clip_dur:.3f}",
            "-c", "copy",
            str(dest_video),
        ]
        res2 = subprocess.run(fallback_cmd, capture_output=True, text=True, timeout=120)
        if res2.returncode != 0:
            raise RuntimeError((res.stderr or res2.stderr or "ffmpeg cut failed")[-400:])

    now = datetime.now(timezone.utc).isoformat()
    record = {
        "id": lineup_id,
        "title": title,
        "map": map_name,
        "agent": agent,
        "ability": ability,
        "side": side,
        "tags": tags,
        "notes": notes,
        "coords": coords,
        "bulkGroupId": None,
        "videoFile": video_name,
        "videoSize": dest_video.stat().st_size,
        "sourceUrl": meta.get("url") or "",
        "trimRange": {"start": round(start, 2), "end": round(end, 2)},
        "createdAt": now,
        "updatedAt": now,
    }
    dest_json.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    record["_jsonFile"] = json_name
    return record


class StudioHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        print(f"[{self.log_date_time_string()}] {self.command} {self.path} -> {fmt % args}")

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range")

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_json(self, data: object, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error_json(self, msg: str, status: HTTPStatus = HTTPStatus.BAD_REQUEST) -> None:
        self.send_json({"error": msg}, status=status)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 10 * 1024 * 1024:
            raise ValueError("Invalid JSON payload size.")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_HEAD(self) -> None:
        self._handle_get(head_only=True)

    def do_GET(self) -> None:
        self._handle_get(head_only=False)

    def _handle_get(self, head_only: bool) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/status":
            self.send_json({
                "ytDlp": bool(find_yt_dlp()),
                "ytDlpVersion": get_yt_dlp_version(),
                "ffmpeg": bool(shutil.which("ffmpeg")),
                "ffprobe": bool(shutil.which("ffprobe")),
                "pil": Image is not None,
                "requests": requests is not None,
                "sources": list_sources(),
                "draftsCount": len(list_drafts()),
                "lineupsCount": len(list(LINEUPS_DIR.glob("*.json"))),
            })
            return

        if path == "/api/lineups":
            self.send_json(list_lineups_disk())
            return

        if path == "/api/drafts":
            self.send_json(list_drafts())
            return

        if path.startswith("/media/lineup/"):
            name = unquote(path[len("/media/lineup/"):])
            self._serve_range_file(LINEUPS_DIR, name, head_only)
            return

        if path.startswith("/api/download/"):
            job_id = unquote(path[len("/api/download/"):]).strip("/")
            with LOCK:
                job = DOWNLOAD_JOBS.get(job_id)
            if not job:
                self.send_error_json("Download job not found.", HTTPStatus.NOT_FOUND)
                return
            self.send_json({k: v for k, v in job.items() if not k.startswith("_")})
            return

        if path.startswith("/media/source/"):
            name = unquote(path[len("/media/source/"):])
            self._serve_range_file(CACHE_DIR, name, head_only)
            return

        if path.startswith("/media/draft/"):
            name = unquote(path[len("/media/draft/"):])
            self._serve_range_file(DRAFTS_DIR, name, head_only)
            return

        # Serve studio.html at / by default, or any static file under ROOT_DIR
        rel = "studio.html" if path in ("/", "") else path.lstrip("/")
        self._serve_static(rel, head_only)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            if path == "/api/lineups/upload":
                self._handle_lineup_video_upload(parsed.query)
                return

            if path == "/api/lineups":
                body = self.read_json()
                with LOCK:
                    rec = save_lineup_disk(body)
                self.send_json(rec, HTTPStatus.CREATED)
                return

            if path == "/api/download":
                body = self.read_json()
                url = str(body.get("url") or "").strip()
                max_height = int(body.get("maxHeight") or 720)
                if not url.startswith(("http://", "https://")):
                    self.send_error_json("Please enter a valid http:// or https:// video URL.")
                    return
                job = start_download_job(url, max_height=max_height)
                self.send_json(job, HTTPStatus.ACCEPTED)
                return

            if path == "/api/upload-source":
                self._handle_source_upload(parsed.query)
                return

            if path == "/api/detect/local":
                body = self.read_json()
                res = run_local_detection(str(body.get("sourceId") or ""))
                self.send_json(res)
                return

            if path == "/api/detect/gemini":
                body = self.read_json()
                res = run_gemini_detection(
                    str(body.get("sourceId") or ""),
                    str(body.get("apiKey") or "").strip(),
                    str(body.get("model") or "gemini-2.5-flash").strip(),
                )
                self.send_json(res)
                return

            if path == "/api/publish-draft":
                body = self.read_json()
                rec = chop_and_publish_draft(body)
                self.send_json(rec, HTTPStatus.CREATED)
                return

            if path.startswith("/api/drafts/") and path.endswith("/approve"):
                draft_id = unquote(path[len("/api/drafts/"):-len("/approve")]).strip("/")
                self._approve_draft(draft_id)
                return

            self.send_error_json("Endpoint not found.", HTTPStatus.NOT_FOUND)
        except FileNotFoundError as e:
            self.send_error_json(str(e), HTTPStatus.NOT_FOUND)
        except ValueError as e:
            self.send_error_json(str(e), HTTPStatus.BAD_REQUEST)
        except Exception as e:
            self.send_error_json(str(e), HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path.startswith("/api/lineups/"):
                lid = unquote(path[len("/api/lineups/"):]).strip("/")
                body = self.read_json()
                with LOCK:
                    existing = next((x for x in list_lineups_disk() if x.get("id") == lid), None)
                    if not existing:
                        self.send_error_json("Lineup not found.", HTTPStatus.NOT_FOUND)
                        return
                    rec = save_lineup_disk(body, existing=existing)
                self.send_json(rec)
                return
            self.send_error_json("Endpoint not found.", HTTPStatus.NOT_FOUND)
        except FileNotFoundError as e:
            self.send_error_json(str(e), HTTPStatus.NOT_FOUND)
        except ValueError as e:
            self.send_error_json(str(e), HTTPStatus.BAD_REQUEST)
        except Exception as e:
            self.send_error_json(str(e), HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path.startswith("/api/lineups/"):
            lid = unquote(path[len("/api/lineups/"):]).strip("/")
            with LOCK:
                target = next((x for x in list_lineups_disk() if x.get("id") == lid), None)
                if not target:
                    self.send_error_json("Lineup not found.", HTTPStatus.NOT_FOUND)
                    return
                jf = target.get("_jsonFile")
                vf = target.get("videoFile")
                if jf:
                    (LINEUPS_DIR / jf).unlink(missing_ok=True)
                if vf and SAFE_NAME_RE.match(vf):
                    (LINEUPS_DIR / vf).unlink(missing_ok=True)
            rebuild_lineups_manifest()
            self.send_json({"deleted": lid})
            return

        if path.startswith("/api/download/"):
            job_id = unquote(path[len("/api/download/"):]).strip("/")
            if not cancel_download_job(job_id):
                self.send_error_json("Download job not found.", HTTPStatus.NOT_FOUND)
                return
            self.send_json({"cancelled": job_id})
            return

        if path.startswith("/api/drafts/"):
            draft_id = unquote(path[len("/api/drafts/"):]).strip("/")
            with LOCK:
                drafts = list_drafts()
                target = next((d for d in drafts if d.get("id") == draft_id), None)
                if not target:
                    self.send_error_json("Draft not found.", HTTPStatus.NOT_FOUND)
                    return
                jf = target.get("_jsonFile")
                vf = target.get("videoFile")
                if jf:
                    (DRAFTS_DIR / jf).unlink(missing_ok=True)
                if vf and SAFE_NAME_RE.match(vf):
                    (DRAFTS_DIR / vf).unlink(missing_ok=True)
            self.send_json({"deleted": draft_id})
            return

        if path.startswith("/api/sources/"):
            source_id = unquote(path[len("/api/sources/"):]).strip("/")
            meta = load_source_meta(source_id)
            if not meta:
                self.send_error_json("Source not found.", HTTPStatus.NOT_FOUND)
                return
            (CACHE_DIR / f"{source_id}.meta.json").unlink(missing_ok=True)
            vf = meta.get("videoFile")
            if vf and SAFE_NAME_RE.match(vf):
                (CACHE_DIR / vf).unlink(missing_ok=True)
            self.send_json({"deleted": source_id})
            return

        self.send_error_json("Endpoint not found.", HTTPStatus.NOT_FOUND)

    def _approve_draft(self, draft_id: str) -> None:
        with LOCK:
            drafts = list_drafts()
            target = next((d for d in drafts if d.get("id") == draft_id), None)
            if not target:
                self.send_error_json("Draft not found.", HTTPStatus.NOT_FOUND)
                return
            ensure_dirs()
            jf = target.get("_jsonFile")
            vf = target.get("videoFile")
            if jf and (DRAFTS_DIR / jf).is_file():
                shutil.move(str(DRAFTS_DIR / jf), str(LINEUPS_DIR / jf))
            if vf and SAFE_NAME_RE.match(vf) and (DRAFTS_DIR / vf).is_file():
                shutil.move(str(DRAFTS_DIR / vf), str(LINEUPS_DIR / vf))
            rebuild_lineups_manifest()
        self.send_json({"approved": draft_id, "movedTo": "lineups/"})

    def _handle_lineup_video_upload(self, query_string: str) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > MAX_UPLOAD_BYTES:
            self.send_error_json("Invalid upload size.", HTTPStatus.BAD_REQUEST)
            return
        params = parse_qs(query_string)
        raw_name = params.get("filename", ["clip.mp4"])[0]
        ext = Path(raw_name).suffix.lower()
        if ext not in {".mp4", ".webm"}:
            ext = ".mp4"
        ensure_dirs()
        vname = f"tmp-{uuid.uuid4().hex[:12]}{ext}"
        dest = LINEUPS_DIR / vname
        remaining = length
        with dest.open("wb") as out:
            while remaining > 0:
                chunk = self.rfile.read(min(STREAM_CHUNK_SIZE, remaining))
                if not chunk:
                    break
                out.write(chunk)
                remaining -= len(chunk)
        self.send_json({"videoFile": vname, "size": dest.stat().st_size}, HTTPStatus.CREATED)

    def _handle_source_upload(self, query_string: str) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > MAX_UPLOAD_BYTES:
            self.send_error_json("Invalid upload size.", HTTPStatus.BAD_REQUEST)
            return
        params = parse_qs(query_string)
        raw_name = params.get("filename", ["clip.mp4"])[0]
        ext = Path(raw_name).suffix.lower()
        if ext not in {".mp4", ".webm", ".mkv"}:
            ext = ".mp4"

        ensure_dirs()
        source_id = uuid.uuid4().hex[:10]
        vname = f"{source_id}{ext}"
        dest = CACHE_DIR / vname
        remaining = length
        with dest.open("wb") as out:
            while remaining > 0:
                chunk = self.rfile.read(min(STREAM_CHUNK_SIZE, remaining))
                if not chunk:
                    break
                out.write(chunk)
                remaining -= len(chunk)

        meta = {
            "id": source_id,
            "title": Path(raw_name).stem,
            "url": "",
            "duration": probe_duration(dest),
            "chapters": [],
            "description": "",
            "videoFile": vname,
            "size": dest.stat().st_size,
            "createdAt": datetime.now(timezone.utc).isoformat(),
        }
        (CACHE_DIR / f"{source_id}.meta.json").write_text(
            json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        self.send_json(meta, HTTPStatus.CREATED)

    def _serve_range_file(self, base_dir: Path, filename: str, head_only: bool) -> None:
        if not filename or not SAFE_NAME_RE.match(filename):
            self.send_error_json("Invalid filename.", HTTPStatus.BAD_REQUEST)
            return
        fp = (base_dir / filename).resolve()
        try:
            fp.relative_to(base_dir.resolve())
        except ValueError:
            self.send_error_json("Forbidden.", HTTPStatus.FORBIDDEN)
            return
        if not fp.is_file():
            self.send_error_json("File not found.", HTTPStatus.NOT_FOUND)
            return

        file_size = fp.stat().st_size
        ctype = mimetypes.guess_type(str(fp))[0] or "video/mp4"
        range_hdr = self.headers.get("Range")
        start, end = 0, file_size - 1
        status = HTTPStatus.OK

        if range_hdr:
            m = RANGE_RE.match(range_hdr.strip())
            if not m:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            s_str, e_str = m.groups()
            if s_str == "" and e_str == "":
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if s_str == "":
                start = max(0, file_size - int(e_str))
            else:
                start = int(s_str)
                end = int(e_str) if e_str else file_size - 1
            if start >= file_size or end < start:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            end = min(end, file_size - 1)
            status = HTTPStatus.PARTIAL_CONTENT

        length = end - start + 1
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.end_headers()
        if head_only:
            return
        try:
            with fp.open("rb") as f:
                f.seek(start)
                rem = length
                while rem > 0:
                    chunk = f.read(min(STREAM_CHUNK_SIZE, rem))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    rem -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _serve_static(self, rel: str, head_only: bool) -> None:
        target = (ROOT_DIR / rel).resolve()
        try:
            target.relative_to(ROOT_DIR.resolve())
        except ValueError:
            self.send_error(HTTPStatus.FORBIDDEN, "Forbidden")
            return
        if not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
            return
        ctype, _ = mimetypes.guess_type(str(target))
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        data = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.end_headers()
        if not head_only:
            self.wfile.write(data)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run ValoLineup Studio local server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8765")))
    args = parser.parse_args()

    ensure_dirs()
    count = rebuild_lineups_manifest()
    server = ThreadingHTTPServer((args.host, args.port), StudioHandler)
    print(f"ValoLineup Studio running at: http://{args.host}:{args.port}/studio.html")
    print(f"ValoLineup Viewer running at: http://{args.host}:{args.port}/index.html")
    print(f"Found {count} lineup(s) in ./lineups/ (manifest updated) and {len(list_drafts())} draft(s) in ./drafts/")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Studio server...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

# ValoLineup Studio — Roadmap

A local HTML + Python Studio companion to [index.html](index.html) for downloading Valorant lineup videos, automatically marking potential lineup positions with Hybrid AI + local detection, chopping clips with `ffmpeg`, and publishing 1-by-1 drafts to `./drafts/` for manual review.

---

## Architecture
- **Frontend:** [studio.html](studio.html) (matching obsidian dark UI, video timeline chopper, draggable In/Out handles, AI marker overlay, top-down map pin picker, and Drafts review tab).
- **Local Helper Server:** [studio_server.py](studio_server.py) (Python 3.12 stdlib + `yt-dlp` + `ffmpeg` + `PIL` + `requests`).
- **Folders:**
  - `studio_cache/` — downloaded/uploaded source videos & metadata.
  - `drafts/` — chopped 1-by-1 lineup drafts (`<map>-<agent>-<title>-<id>.json` + `.mp4`) awaiting review.
  - `lineups/` — approved 1-by-1 lineups ready for [index.html](index.html).

---

## Phases
- [x] **Phase 1 — Source Video Manager:** Download via URL (`yt-dlp`) or upload local recordings into `studio_cache/`, with HTTP `Range` streaming for smooth scrubbing.
- [x] **Phase 2 — Hybrid Lineup Position Detector:**
  - Free local scan: parses YouTube chapters, description timestamps, and visual frame cues (scene cuts + sky-aim detection via `ffmpeg` + Pillow).
  - Optional Gemini AI scan: sends timestamped keyframes + video context to Gemini API (using your API key in Config) to return lineup start/end times, titles, maps, agents, abilities, and notes.
- [x] **Phase 3 — Timeline Chopper & Pin Picker:** Interactive timeline with draggable Start/End handles, `[I]`/`[O]` hotkeys, frame stepping, clickable AI markers, and top-down map Stand/Bounce/Land pin placement.
- [x] **Phase 4 — Drafts Review & Approve:** Chop with `ffmpeg` into `./drafts/` as 1-by-1 files, review drafts in the **Drafts** tab, delete rejects, or 1-click **Approve → `./lineups/`**.

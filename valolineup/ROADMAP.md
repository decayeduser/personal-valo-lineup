# Valorant Personal Lineup Site — Roadmap

A single-file, pure HTML local web app with a basic UI for storing and quickly looking up Valorant lineups using short local video clips — no server required.

---

## Chosen Stack & Architecture
- **Frontend:** Pure HTML (`index.html` with inline CSS & vanilla JavaScript) — just double-click `index.html` to open it in your browser, 100% offline.
- **Local Assets:**
  - `assets/maps/` — high-res `2048×2048` top-down minimaps for all 13 standard Valorant maps.
  - `assets/agents/` — `1024×1024` portraits for `Sova`, `Brim`, `Kayo`, and `Miks`.
  - `assets/abilities/` — official ability icons.
- **Local Storage:**
  - `lineups/` folder (or any custom folder you choose) — stores each lineup as individual 1-by-1 files (`<map>-<agent>-<title>-<id>.json` + paired `.mp4` / `.webm` clip) managed inside **Config**, auto-loading when the browser opens.
  - Browser **IndexedDB** (`valolineup_local_db`) caches lineups & videos for instant playback.

---

## Phase 1: Project Setup & Data Model
**Goal:** Build the standalone HTML shell and IndexedDB storage layer.
- [x] Create self-contained `index.html` (no build tools, no server).
- [x] Set up IndexedDB with separate `lineups` (metadata) and `videos` (binary clip data) stores.
- [x] Define the Lineup data schema:
  - `id`, `title`, `notes`
  - `map` (all 13 standard Valorant maps, defaulting to `Ascent`: Abyss, Ascent, Bind, Breeze, Corrode, Fracture, Haven, Icebox, Lotus, Pearl, Split, Summit, Sunset)
  - `agent` (`Sova`, `Brim`, `Kayo`, `Miks` with official portraits; defaults to `Sova`) & `ability` with ability icons (`Recon`, `Shock`, `2x Shock` for Sova; `Molly` for Brim; `Knife`, `Flash`, `Molly` for Kayo; `M-Pulse` for Miks)
  - `side` (Attack / Defense)
  - `tags` (e.g., Stand, Jump-throw, Run-throw, 1 Bounce, Full Charge)
  - `videoId` & `videoSize`
  - `coords` (Stand, optional Bounce corners array, and Land: `{ stand, bounces: [], land }`)

---

## Phase 2: Lineup Browser & Video Player (Read MVP)
**Goal:** Find and watch a lineup in under 5 seconds.
- [x] Build a clean, minimal dark-mode layout:
  - Top bar with **Config** (Lineups Folder + Edit Ranked Map Pool) and `+ Add Lineup`.
  - Top agent bar (`Sova`, `Brim`, `Kayo`, `Miks` with pictures, starting on `Sova`) + filter bar: **Map** (with **Ranked Pool** checkbox default ON), **Ability** (hidden automatically when an agent has ≤ 1 ability), **Side**, and **Search**.
  - Responsive card grid showing hover-to-preview video thumbnails, title, agent/ability badge, and throw tags.
- [x] Build Lineup Detail modal:
  - Embedded `<video>` player with **loop toggle**, **playback speed (`0.25x` / `0.5x` / `0.75x` / `1x`)** to inspect crosshair placement, and volume/seek controls.
  - Quick notes and tag display.

---

## Phase 3: Lineup Management (Add / Edit / Delete)
**Goal:** Manage your lineup library directly in the browser.
- [x] Build "Add Lineup" form with drag-and-drop / file picker for `.mp4` and `.webm` clips.
- [x] Save video clips and metadata locally in IndexedDB with a total saved storage indicator.
- [x] Support **Edit** (update metadata or swap the video clip) and **Delete** (remove entry and free stored video bytes).
- [x] Add basic form validation.

---

## Phase 4: Interactive 2D Minimap Pins & QoL
**Goal:** Visual map browsing and mid-match quality-of-life upgrades.
- [x] **2D Minimap Mode:**
  - Wide rectangular (`16:10`), draggable & zoomable high-res (`2048×2048`) top-down map viewer stored locally in `assets/maps/`.
  - Side-by-side top-down map view whenever a map is selected (defaults to `Ascent`).
  - Place **Stand**, multiple **Bounce** corners, and **Land** pins (`x, y` percentages) when adding/editing a lineup.
  - Sleek animated dashed polyline flowing from **Stand → Bounces → Land** (no bulky arrowheads); hovering highlights the lineup and clicking any pin opens the video.
  - **Close-Pin Bulking:** Detects nearby Land pins, asks for verification (`"Do you want to bulk?"`), merges only confirmed close pins into 1 pin with a top-right count badge, and opens a picker with **Unbulk** support.
- [ ] **Favorites / Pin to Top** for your most-used lineups.
- [x] **Keyboard Shortcuts:** `/` to focus search, `Space` to play/pause, `Esc` to close modal.
- [ ] **Backup / Export & Import:** Export/import your IndexedDB library to a local backup file so clearing browser data won't lose your clips.

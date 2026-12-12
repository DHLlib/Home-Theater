<p align="center">
  <img src="docs/assets/logo.svg" width="96" alt="Home Theater logo" />
</p>

<h1 align="center">Home Theater</h1>

<p align="center">
  <a href="README.md">简体中文</a> · <a href="README.en.md">English</a>
</p>

<p align="center">
  <strong>A personal video aggregation and discovery system</strong><br />
  Multi-source ingest · deduplication · knowledge graph · explicit source selection
</p>

<p align="center">
  <img alt="version" src="https://img.shields.io/badge/version-0.1.0-4ADE80" />
  <img alt="last commit" src="https://img.shields.io/github/last-commit/DHLlib/Home-Theater?branch=master" />
  <img alt="license" src="https://img.shields.io/github/license/DHLlib/Home-Theater" />
</p>

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white" />
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white" />
  <img alt="React" src="https://img.shields.io/badge/React-18-61DAFB?logo=react&logoColor=black" />
  <img alt="TypeScript" src="https://img.shields.io/badge/TypeScript-5-3178C6?logo=typescript&logoColor=white" />
  <img alt="PostgreSQL" src="https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white" />
  <img alt="Docker" src="https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white" />
</p>

<p align="center">
  <a href="#features">Features</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#commands">Commands</a> ·
  <a href="#tech-stack">Tech stack</a> ·
  <a href="#docs">Docs</a>
</p>

<p align="center">
  <img src="docs/assets/screenshots/home.png" width="860" alt="Home: category shelves" />
</p>

Runs on a local machine or a trusted LAN. No accounts or authentication. The backend is Python; the frontend is React. Playback and downloads always require the user to **pick a source explicitly**.

> Screenshots are taken from a real instance. Titles, sources and scores are examples only.

## Screens

### Explore (knowledge graph)

Search for a title to use it as the seed and open a constellation: each node is a related work, each edge means shared keywords, genres or a collection. The higher the relevance, the closer the node sits to the center.

<p align="center">
  <img src="docs/assets/screenshots/explore.png" width="860" alt="Explore: constellation and full detail card" />
</p>

- 20 related works by default; click any node to re-center;
- the bottom-left card is the full detail card: poster, director/cast, genres, overview, **source-based play / download / favorite**, sources and episodes; collapsible;
- drag nodes to arrange the layout; resizing recomputes the rings.

### Details

Source category (the raw category from the resource site) and system category (the result after aggregation) are shown side by side. Once TMDB enrichment succeeds, genres, keywords, local tags and the Chinese overview are shown as well.

<p align="center">
  <img src="docs/assets/screenshots/detail.png" width="720" alt="Details: tags, overview and sources" />
</p>

### Category settings

Two-level system categories: top-level categories only group things; only leaf categories can mount remote categories. Remote category names are listed per site and mounted manually. A remote category can belong to exactly one leaf category, while the same remote name on different sites can mount to different leaves. Unmounted content stays "Unclassified".

<p align="center">
  <img src="docs/assets/screenshots/category-settings.png" width="860" alt="Category settings: system tree on the left, remote categories on the right" />
</p>

## Features

### Ingestion and aggregation

- Concurrent `ac=list` / `ac=videolist` ingestion, deduplicated by `normalize_title + year`;
- pre-aggregated `aggregated_videos` + `aggregated_sources` tables; home, search and category lists read locally;
- aggregation writes are atomic: full rebuilds and incremental refreshes write videos and sources in one transaction, so an interrupted process cannot leave orphan rows;
- startup self-healing: empty tables are rebuilt, cleanup recovery markers are replayed, orphan sources are patched;
- site health probes with automatic disable/recovery; incremental crawls are page-capped so they do not compete with the UI;
- stale-source audit is read-only and only reports, never deletes blindly.

### Categories

- system categories have two levels; only leaf categories can mount remote categories;
- remote category snapshots come from each site's `ac=list`, unique by `site_id + remote_id`;
- mounts are maintained per site; video-level categories are a sparse projection of source votes — unmounted sources do not vote;
- mount/unmount runs through a background queue; the API returns a job id and the UI polls it;
- legacy auto-mapping, smart matching and template services are retired; mounting is manual.

### TMDB enrichment

- silent background enrichment; results live in `video_meta_external`, misses in `video_enrichment_misses`;
- works are identified by a stable `work_key` (`norm_title + year`), so changing aggregated row ids does not trigger re-enrichment;
- the initial full scan starts automatically and is resumable; newly aggregated works are enqueued automatically;
- stores genres, keywords, collection, a Chinese overview, plus TMDB **person IDs** and localized names for cast/director;
- recaps, trailers and bonus clips are not matched against the original film, so they cannot inherit its TMDB metadata;
- people relevance matches by person ID, so Chinese/English names and translations do not matter; local actor names are only a fallback for works without credits;
- without `TMDB_API_KEY` enrichment disables itself; core features keep working.

Backfill person IDs (credits only, no other fields):

```powershell
cd backend
.\.venv\Scripts\python.exe scripts\backfill_credits.py --limit 20000
```

### Relevance

Explore does not just intersect tags; it computes a weighted cosine:

```
keywords:     idf(term)        (corpus frequency; generic terms are dropped)
genres:       idf(genre) × 2/3
local tags:   idf(tag)
cos = dot(shared features) / (norm(seed) × norm(candidate))
score = min(1, cos + 0.35 × same_collection)
```

- edges need a similarity of at least 0.08;
- an edge also needs one of: same collection, same director, ≥2 shared actors, 1 shared actor + a shared genre/tag, ≥2 rare keywords, 1 rare keyword + a shared genre/tag, 1 rare local tag + a shared genre, or ≥2 rare local tags;
- a shared director adds 0.15; scores are 0–1 and directly control each node's distance from the center.

### Local tag expansion

Resource-site `vod_tag` / `vod_class` values are cleaned into `video_cache.tags`:

- normalize `动作片 → 动作` and drop `HD`, `国语`, `更新至第 N 集`, regions, short-drama noise and similar;
- filter out title fragments and long-tail noise (tags seen fewer than 8 times never enter relevance);
- a GIN index is created at startup; the backfill script only updates existing cache rows:

```powershell
cd backend
.\.venv\Scripts\python.exe scripts\backfill_tags.py --site-id 28
```

The script writes a `.tmp/backfill_tags_<site>.json` cursor after every page, so a rerun resumes where it stopped.

### Playback and downloads

- explicit source selection for play/download; xgplayer supports HLS / MP4 / WebM;
- playback guard: crawlers, cleanup, background probes and downloads step aside while playing;
- shared "on-demand quality analysis / playback guard / light enhancement" switches in settings;
- optional playback acceleration: m3u8 segments are fetched through the local backend with multiple connections and cached, bypassing per-connection throttling;
- progress memory, favorites, resumable downloads; concurrent m3u8 segment downloads with a byte-concatenation fallback when ffmpeg merge fails.

### Operations

- background maintenance jobs go through `maintenance_jobs`: full/incremental crawls, videolist backfill, stale-resource cleanup;
- jobs can be cancelled and resumed; jobs left running during a restart are marked `interrupted`;
- a global operation lock prevents crawls and cleanup from writing aggregation concurrently;
- dark/light themes and a responsive UI; mobile is read-only;
- an event-loop watchdog and slow-request logs help diagnose stalls.

## Tech stack

| Layer | Technology |
|---|---|
| Backend | Python 3.13, FastAPI, SQLAlchemy 2.0 async, asyncpg, httpx |
| Frontend | React 18, TypeScript, Vite, TanStack Query, react-router-dom, framer-motion |
| Knowledge graph | d3-force + Canvas 2D |
| Player | xgplayer v3 + xgplayer-hls.js |
| Database | PostgreSQL 16+ (pg_trgm, arrays, GIN indexes) |
| Deployment | uvicorn / Docker Compose |

## Quick start

Requirements: Python 3.11+, Node.js 18+, PostgreSQL 16+.

### 1. Prepare the database

```sql
CREATE DATABASE home_theater;
CREATE USER home_theater WITH PASSWORD 'your_password';
GRANT ALL PRIVILEGES ON DATABASE home_theater TO home_theater;
```

### 2. Configure the environment

```powershell
cd backend
copy .env.example .env
# edit .env and set DATABASE_URL at minimum
```

Key variables:

| Variable | Description |
|---|---|
| `DATABASE_URL` | PostgreSQL DSN, e.g. `postgresql+asyncpg://user:pass@host:5432/home_theater` |
| `PORT` | Backend port, defaults to 8000 |
| `DEFAULT_DOWNLOAD_ROOT` | Download root directory |
| `TMDB_API_KEY` | TMDB API key; leave empty to disable enrichment |
| `TMDB_ENRICH_RPS` | Enrichment request rate, defaults to 6 |
| `TMDB_SCAN_CONCURRENCY` | Enrichment concurrency, defaults to 6 |
| `MAX_CONCURRENT_DOWNLOADS` | Maximum concurrent downloads |

### 3. Install dependencies

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\pip install -e .

cd ..\frontend
npm install
```

### 4. Run

```powershell
# Windows one-command start (production: build frontend, serve it from the backend)
.\start.cmd

# Dev mode: backend on 8000 + frontend on 5173 with HMR
.\start.cmd -Dev

# Stop
.\stop.cmd
```

`start.cmd` is a wrapper that bypasses the PowerShell execution policy; its arguments match `start.ps1`.

Manual start:

```powershell
# Backend
cd backend
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000

# In another terminal: frontend dev server
cd frontend
npm run dev
```

Docker:

```bash
docker compose up --build -d
```

Open `http://localhost:8000` (production) or `http://localhost:5173` (dev) and add resource sites under "Settings → Sites".

## Commands

| Command | Description |
|---|---|
| `python scripts/verify.py` | Pre-commit quality gate: static checks + frontend tests |
| `python scripts/verify.py --full` | Full acceptance: backend PostgreSQL tests + production build |
| `python scripts/verify.py --install-hook` | Install the local pre-commit gate |
| `backend/.venv/Scripts/python.exe backend/scripts/audit_aggregated.py` | Aggregation consistency + stale-source read-only audit |
| `cd backend; pytest` | Backend tests |
| `cd frontend; npm run typecheck; npm run test` | Frontend type check and tests |
| `cd frontend; npm run build` | Build the frontend |
| `.\start.cmd` / `.\stop.cmd` | Windows start/stop |

Backend tests use a separate database (the `DATABASE_URL` database name plus `_test`; override with `TEST_DB_URL`) and truncate business tables before each case.

## Project layout

```
Home-Theater/
├── backend/
│   ├── app/
│   │   ├── api/            # videos, play, downloads, sites, maintenance…
│   │   ├── services/
│   │   │   ├── ingest/     # crawling, persistence, aggregation writes
│   │   │   ├── catalog/    # aggregated tables, categories, recommendations
│   │   │   ├── enrichment/ # TMDB enrichment (client / matcher / service)
│   │   │   ├── discovery/  # knowledge-graph relevance
│   │   │   ├── playback/   # playback, acceleration, quality analysis, guard
│   │   │   └── operations/ # maintenance jobs, scheduler, health probes
│   │   ├── models.py       # SQLAlchemy ORM
│   │   └── main.py         # app entry, lifespan, startup self-healing
│   ├── scripts/            # enrichment, tag backfill, audit scripts
│   └── test/               # pytest
├── frontend/
│   └── src/
│       ├── pages/          # home, search, details, explore, settings, ops…
│       ├── components/     # cards, details, source picker, graph…
│       └── api/            # HTTP clients
├── docs/                   # setup, design, architecture, lessons learned
├── contracts/              # acceptance criteria
├── scripts/verify.py       # unified quality gate
├── start.ps1 / stop.ps1    # Windows start/stop
└── docker-compose.yml
```

## Data flow

1. The scheduler/maintenance tasks fetch categories and video lists per site into `video_cache`;
2. the aggregator builds `aggregated_videos` + `aggregated_sources` keyed by `(norm_title, year)`;
3. the enrichment worker queries TMDB for new works and writes `video_meta_external`;
4. Explore computes a weighted cosine over keywords/genres/local tags and returns the seed plus related nodes;
5. the frontend renders home/search/details from local aggregated data; playback and downloads go through explicit source selection.

## Known limitations

- resource-site availability, speed and formats are outside this project's control; dead resources are reclaimed by cleanup jobs;
- TMDB coverage for Chinese web movies, regional dramas and obscure older titles is limited; unmatched works have no TMDB tags and rely on local tags only;
- relevance is still a bag-of-words + local-tag model without synonym or semantic understanding; embeddings / pgvector are the planned next step;
- there is no login or authorization; run it on a local machine or trusted LAN only;
- mobile is read-only; category mapping and other configuration are desktop-only.

## License

[MIT License](LICENSE), Copyright © 2026 DHLlib.

## Docs

- [Deployment and PostgreSQL setup](docs/setup.md)
- [Design system](DESIGN.md)
- [Product positioning](PRODUCT.md)
- [Contributing and quality gate](CONTRIBUTING.md)
- [Lessons learned](docs/lessons-learned.md)
- [Architecture and recovery](docs/architecture/)

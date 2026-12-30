# SC2 Replay Analyzer

An automated StarCraft II post-match coaching & career analytics pipeline built with Python, `sc2reader`, `SQLite`, and the Google Gemini API (`google-genai`).

Drop it on your machine, point `.env` at your StarCraft II `Replays\Multiplayer` folder, and run one command after a game to get a crisp, light-mode, race-themed **1920×1080 coaching dashboard** plus long-term career trend tracking.

## Features

- **Race-Fair Real-Time APM & EPM:** Parses raw game events to compute Blizzard/Scelight-accurate real-time APM, Effective Actions Per Minute (EPM), and click-efficiency % equally across Terran, Zerg, and Protoss—counting standalone repeat production commands (e.g., Zerg holding `D`/`Z` on Larvae), preserving rapid-fire targeted macro (`SpawnLarva`, `CreepTumor`, `WarpIn`, `MULE`), ignoring SC2 engine auto-deselects, and fixing `sc2reader`'s LotV 1.4× winner-APM inflation bug.
- **Light-Mode, Race-Themed 1080p Dashboards + Visual Maps:** Automatically styles each player's stat card and coaching panel to match their race (**Terran** cobalt-steel, **Zerg** royal-purple, **Protoss** Khala-gold) with faction emblems, clickable **Liquipedia map links**, and an inline **overhead minimap preview** extracted directly from your local SC2 map cache.
- **Expandable Below-the-Fold SC2 Post-Game Graphs:** Keeps the primary coaching dashboard cleanly fitted to 1080p above the fold, with an expandable drawer underneath displaying interactive hoverable SVG line charts for **Army Value**, **Resource Collection Rate**, **Active Workers**, and **Unspent Resources** (toggleable between **Team Totals** and **Per Player**).
- **Balanced, Consistent Coaching (2v2 & 1v1):**
  - **2v2 / Team Games:** Generates consistent, constructive coaching for both players (**2 concrete strengths** + 2–3 highest-impact timestamped fixes + 3 actionable next-game drills).
  - **1v1 Games:** Pairs your coaching panel with an **Opponent Breakdown & Counter-Strategy** panel.
- **Multi-Model Gemini Fallback Cascade:** Configure an ordered list of Gemini models in `.env` (best model first). If your preferred model hits daily quota (`429`) or high demand (`503`), the script automatically cascades down to the next available model and records the model, token breakdown, latency, and estimated API cost in the report footer.
- **SQLite Match Catalog & Historical Context (`sc2_coaching.db`):**
  - Stores every analyzed match, per-player macro benchmarks (EPM, peak active workers, 4:00 worker count, 1st expansion timing, supply blocks, max unspent banks), and categorized coaching findings.
  - Preloads a compact career profile into Gemini before analyzing each new match so the coach compares today's game against your historical averages and recurring habits.
  - Generates an interactive `index.html` dashboard with Career Cards, Last-10 vs All-Time trend chips, race & map win-rate breakdowns, and a filterable match history table.
- **Local Timezone Support:** Defaults to US Mountain Time (`America/Denver`) and supports any IANA timezone via `.env`.

## Prerequisites

- **Python 3.10+** (tested on Python 3.14)
- A **Google AI Studio / Gemini API key** ([get one here](https://aistudio.google.com/apikey))
- StarCraft II replay files (`.SC2Replay`)

## Setup

### 1. Clone & install dependencies

```powershell
git clone https://github.com/RustedGears18/SC2_Replay_Analyzer.git
cd SC2_Replay_Analyzer
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. Configure `.env`

Copy `.env.example` to `.env` and fill in your personal details:

```powershell
Copy-Item .env.example .env
```

Edit `.env`:

```ini
GEMINI_API_KEY=your_actual_api_key
REPLAY_DIR=C:\Users\YourName\Documents\StarCraft II\Accounts\00000000\1-S2-1-0000000\Replays\Multiplayer
COACHING_ROOT=C:\Users\YourName\Documents\SC2_Coaching
PRIMARY_PLAYER=YourSC2Handle
ALLY_PLAYER=TeammateSC2Handle
ALLY_DISPLAY_NAME=TeammateFirstName
TIMEZONE=America/Denver
GEMINI_MODELS=gemini-4-neon,gemini-4-helium,gemini-4-hydrogen,gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash,gemini-3.5-flash-lite
THINKING_LEVEL=MEDIUM
RENAME_MODE=move
SHORT_REPLAY_ACTION=delete
RETENTION_DAYS=0
```

> **Sharing with a 2v2 teammate:** `.env` is excluded by `.gitignore` so personal API keys, paths, Battle.net IDs, and handles never enter Git. Your teammate simply clones the repo, creates their own `.env`, and swaps `PRIMARY_PLAYER` and `ALLY_PLAYER`.

## Usage

### Analyze the newest un-analyzed match (post-match default)

```powershell
python analyze_matches.py
```

This parses the newest replay in `REPLAY_DIR`, preloads career history from `sc2_coaching.db`, calls the first available model in `GEMINI_MODELS`, writes trimmed JSON + the HTML report, updates `sc2_coaching.db` and `index.html`, archives the replay into `_Analyzed\YYYY-MM\YYYY-MM-DD_HHMM_<Map>.SC2Replay` (still browsable inside SC2's Replays tab while keeping the root folder spotless), deletes `<30s` instant-leave games, and opens the report in your browser.

### Common CLI options

| Command | Description |
|---|---|
| `python analyze_matches.py` | Analyze the 1 newest un-analyzed replay and open it |
| `python analyze_matches.py --count 5` | Analyze the 5 newest un-analyzed replays and open `index.html` |
| `python analyze_matches.py --all` | Batch-analyze all un-analyzed replays (skips `<30s` instant-leave games) |
| `python analyze_matches.py --all --mode 2v2` | Batch-analyze only `2v2` games (`1v1` also supported) |
| `python analyze_matches.py --file "Map_analyzed.SC2Replay"` | Re-analyze a specific replay file |
| `python analyze_matches.py --model gemini-3.5-flash-lite` | Override the model cascade for a single run |
| `python analyze_matches.py --min-seconds 60` | Skip replays shorter than 60 seconds |
| `python analyze_matches.py --no-open` | Generate reports silently without opening the browser |
| `python analyze_matches.py --sync-db` | Rebuild `sc2_coaching.db` and `index.html` from existing JSONs (no API calls) |
| `python analyze_matches.py --recalc-epm` | Recompute race-fair APM/EPM, graph series, and minimap PNGs for all archived replays (no API calls) |
| `python analyze_matches.py --cleanup` | Move existing `_analyzed` replays into `_Analyzed\YYYY-MM\`, remove `<30s` instant-leave games, and apply `RETENTION_DAYS` |

## Output Structure

All generated files live in `COACHING_ROOT` (outside this repository):

```text
SC2_Coaching/
├── index.html          # Career insights dashboard & filterable match history
├── sc2_coaching.db     # SQLite database of matches, player metrics, and coaching findings
├── json/               # Parsed replay data + structured coaching + token/cost metadata
└── reports/            # Standalone 1920x1080 HTML5 post-match coaching reports
```

## Tips for Post-Match & Dual-Monitor Play

- **1-Click Desktop Launcher (`run_analyzer.bat`):**
  1. Right-click `run_analyzer.bat` in the repo folder → **Show more options → Send to → Desktop (create shortcut)**.
  2. Double-click the Desktop shortcut after any match (it automatically uses `.venv\Scripts\python.exe`, runs `analyze_matches.py`, opens the report, and pauses if an error occurs).
  3. *(Optional)* Right-click the Desktop shortcut → **Properties → Shortcut key** to bind a global hotkey (e.g., `Ctrl + Alt + S`), or create a second shortcut with `--all` added to **Target** for batch catch-ups.
- **Second Monitor While Playing SC2 Fullscreen:**
  - Set StarCraft II to **Options → Graphics → Display Mode → Windowed (Fullscreen)** and **Mouse & Keyboard → Confine Mouse Cursor → Smart**.
  - Keep a browser window parked on Monitor 2. New reports open directly on Monitor 2 without minimizing SC2 on Monitor 1.
  - If you prefer **true exclusive Fullscreen**, run with `--no-open` and refresh `index.html` on Monitor 2 between matches so Windows never steals focus from SC2.


## Example Report

![Example 1080p post-match coaching dashboard](example_report.png)

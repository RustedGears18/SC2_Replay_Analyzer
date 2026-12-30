r"""
SC2 Replay Analyzer — Post-Match Coaching Reports & Career Analytics
====================================================================

Environment (.env) Setup:
  Before running this script, copy `.env.example` to `.env` in this folder and
  fill in your personal settings. `.env` is listed in `.gitignore` so your API
  key, local Windows paths, Battle.net account IDs, and player handles are
  never committed to Git.

  Key `.env` variables:
    GEMINI_API_KEY     (required) Your Google AI Studio API key
    REPLAY_DIR         (required) Full path to your SC2 Multiplayer Replays folder
    COACHING_ROOT      (optional) Output folder for JSON, HTML, SQLite DB, and index.html
    PRIMARY_PLAYER     (required) Your exact in-game SC2 handle
    ALLY_PLAYER        (optional) Your regular 2v2 teammate's SC2 handle
    ALLY_DISPLAY_NAME  (optional) Friendly label shown next to ALLY_PLAYER
    TIMEZONE           (optional) IANA timezone (default: America/Denver — US Mountain)
    GEMINI_MODELS      (optional) Comma-separated model cascade, best model first
    THINKING_LEVEL     (optional) LOW, MEDIUM, or HIGH (default: MEDIUM)
    RENAME_MODE        (optional) "move" (_Analyzed\YYYY-MM\, default) or "suffix" (_analyzed in place)
    SHORT_REPLAY_ACTION (optional) What to do with <min-seconds replays: "delete" (default), "move" (_Skipped\), or "keep"
    RETENTION_DAYS     (optional) Auto-delete archived replays older than N days during cleanup (0 = keep forever)
"""

import argparse
import html as html_lib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import webbrowser
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional
from zoneinfo import ZoneInfo

import sc2reader
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

# --- CONSTANTS ---
ANALYZED_SUFFIX = "_analyzed"
DEFAULT_MAX_REPLAYS = 1
DEFAULT_MIN_DURATION_SEC = 30
DEFAULT_TIMEZONE = "America/Denver"
DEFAULT_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
]

# Standard Gemini API pricing (USD per 1M tokens) for cost estimates.
# Models not listed here will simply display "N/A" for estimated cost.
MODEL_PRICING_PER_1M = {
    "gemini-3.8-flash": {"input": 1.50, "output": 7.50, "cached_input": 0.15},
    "gemini-3.7-flash": {"input": 1.50, "output": 7.50, "cached_input": 0.15},
    "gemini-3.6-flash": {"input": 1.50, "output": 7.50, "cached_input": 0.15},
    "gemini-3.5-flash": {"input": 1.50, "output": 9.00, "cached_input": 0.15},
    "gemini-3.5-flash-lite": {"input": 0.30, "output": 2.50, "cached_input": 0.03},
}

SKIP_PREFIXES = ("Beacon", "Mineral", "Vespene", "Reward", "Spray")
SKIP_UNITS = {"Larva", "Broodling", "BroodlingEscort", "MULE", "CreepTumor", "CreepTumorQueen"}
NON_COMBAT_UNITS = {"SCV", "Drone", "Probe", "Overlord", "Overseer", "Observer"}
EXPANSION_BUILDINGS = {"CommandCenter", "OrbitalCommand", "PlanetaryFortress", "Nexus", "Hatchery"}

# Event classifications for true real-time APM and EPM
CMD_EVENT_TYPES = {
    "BasicCommandEvent",
    "TargetPointCommandEvent",
    "TargetUnitCommandEvent",
    "UpdateTargetPointCommandEvent",
    "UpdateTargetUnitCommandEvent",
}
SELECTION_EVENT_TYPES = {"SelectionEvent", "GetControlGroupEvent"}
GROUP_EDIT_EVENT_TYPES = {"SetControlGroupEvent", "AddToControlGroupEvent", "DeleteControlGroupEvent"}
SPAM_REPEAT_ABILITIES = {"RightClick", "Move", "Attack", "Stop", "HoldPosition", "Patrol", "Smart"}
REAL_FPS = 16.0 * 1.4  # Faster game speed in LotV: 22.4 game frames per real second


@dataclass
class AppConfig:
    api_key: str
    replay_dir: Path
    coaching_root: Path
    json_dir: Path
    html_dir: Path
    index_html: Path
    db_path: Path
    archive_dir: Path
    primary_player: str
    ally_player: str
    ally_display_name: str
    tz_name: str
    tz: ZoneInfo
    models: list[str]
    thinking_level: types.ThinkingLevel
    rename_mode: str
    short_replay_action: str
    retention_days: int
    skipped_dir: Path


def load_config(require_api_key: bool = True, require_replay_dir: bool = True) -> AppConfig:
    load_dotenv()

    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if require_api_key and (not api_key or api_key == "your_gemini_api_key_here"):
        raise SystemExit(
            "Missing GEMINI_API_KEY in .env. Copy .env.example to .env and set your Gemini API key."
        )

    replay_dir_raw = (os.getenv("REPLAY_DIR") or "").strip()
    if require_replay_dir and not replay_dir_raw:
        raise SystemExit(
            "Missing REPLAY_DIR in .env. Copy .env.example to .env and set your SC2 Multiplayer Replays path."
        )
    replay_dir = Path(replay_dir_raw) if replay_dir_raw else Path(".")

    coaching_root_raw = (os.getenv("COACHING_ROOT") or "").strip()
    coaching_root = Path(coaching_root_raw) if coaching_root_raw else (Path.home() / "Documents" / "SC2_Coaching")

    primary_player = (os.getenv("PRIMARY_PLAYER") or "").strip()
    if not primary_player:
        raise SystemExit(
            "Missing PRIMARY_PLAYER in .env. Set PRIMARY_PLAYER to your exact in-game SC2 handle."
        )
    ally_player = (os.getenv("ALLY_PLAYER") or "").strip()
    ally_display_name = (os.getenv("ALLY_DISPLAY_NAME") or "").strip()

    tz_name = (os.getenv("TIMEZONE") or DEFAULT_TIMEZONE).strip()
    try:
        tz = ZoneInfo(tz_name)
    except Exception as exc:
        raise SystemExit(
            f"Invalid TIMEZONE '{tz_name}' in .env (ensure tzdata is installed on Windows): {exc}"
        )

    models_raw = (os.getenv("GEMINI_MODELS") or "").strip()
    models = [m.strip() for m in models_raw.split(",") if m.strip()] if models_raw else list(DEFAULT_MODELS)

    level_str = (os.getenv("THINKING_LEVEL") or "MEDIUM").strip().upper()
    level_map = {
        "LOW": types.ThinkingLevel.LOW,
        "MEDIUM": types.ThinkingLevel.MEDIUM,
        "HIGH": types.ThinkingLevel.HIGH,
    }
    thinking_level = level_map.get(level_str, types.ThinkingLevel.MEDIUM)

    rename_mode = (os.getenv("RENAME_MODE") or "move").strip().lower()
    if rename_mode not in {"suffix", "move"}:
        rename_mode = "move"

    short_replay_action = (os.getenv("SHORT_REPLAY_ACTION") or "delete").strip().lower()
    if short_replay_action not in {"delete", "move", "keep"}:
        short_replay_action = "delete"

    try:
        retention_days = max(0, int((os.getenv("RETENTION_DAYS") or "0").strip()))
    except ValueError:
        retention_days = 0

    return AppConfig(
        api_key=api_key,
        replay_dir=replay_dir,
        coaching_root=coaching_root,
        json_dir=coaching_root / "json",
        html_dir=coaching_root / "reports",
        index_html=coaching_root / "index.html",
        db_path=coaching_root / "sc2_coaching.db",
        archive_dir=replay_dir / "_Analyzed",
        primary_player=primary_player,
        ally_player=ally_player,
        ally_display_name=ally_display_name,
        tz_name=tz_name,
        tz=tz,
        models=models,
        thinking_level=thinking_level,
        rename_mode=rename_mode,
        short_replay_action=short_replay_action,
        retention_days=retention_days,
        skipped_dir=replay_dir / "_Skipped",
    )


# --- STRUCTURED COACHING OUTPUT SCHEMA ---
FindingCategory = Literal[
    "strength",
    "macro",
    "supply",
    "workers",
    "upgrades",
    "scouting",
    "composition",
    "epm",
    "micro",
]


class TimestampedPoint(BaseModel):
    timestamp: str = Field(
        description="Real match time as MM:SS (or range like 03:30-05:40), or empty string if general."
    )
    category: FindingCategory = Field(
        description="Use 'strength' for a genuine highlight; otherwise classify the leak/focus area."
    )
    title: str = Field(description="Short bold 2-5 word heading.")
    detail: str = Field(
        description="Clear, concrete 1-2 sentence coaching insight backed by match JSON and career trends if available."
    )


class ActionItem(BaseModel):
    title: str = Field(description="Short memorable 2-4 word drill title.")
    instruction: str = Field(description="Concrete, immediately usable 1-2 sentence next-game drill.")


class CoachingPanel(BaseModel):
    verdict: str = Field(
        description="Balanced, direct 1-2 sentence overall takeaway referencing concrete numbers and any notable trend vs career baseline."
    )
    points: list[TimestampedPoint] = Field(
        description="3 or 4 specific observations: include 1 concrete 'strength' plus 2-3 highest-impact timestamped areas to improve."
    )
    action_items: list[ActionItem] = Field(
        description="Exactly 3 concrete, high-impact drills or adjustments for next game."
    )


class CoachingPayload(BaseModel):
    primary: CoachingPanel = Field(description="Balanced, constructive coaching panel for the primary player.")
    secondary: CoachingPanel = Field(
        description="Balanced, constructive coaching panel for the teammate in team games, or Opponent Breakdown & Counter-Strategy in 1v1."
    )


# --- RACE THEMES & EMBLEMS ---
RACE_SVG = {
    "Terran": (
        '<svg class="race-icon" viewBox="0 0 24 24" fill="none" aria-hidden="true">'
        '<path d="M12 2L4 6v5.5c0 4.8 3.4 9.1 8 10.5 4.6-1.4 8-5.7 8-10.5V6l-8-4z" '
        'stroke="currentColor" stroke-width="2" fill="currentColor" fill-opacity="0.14"/>'
        '<path d="M12 6.5l4 3.5-4 7.5-4-7.5 4-3.5z" fill="currentColor"/>'
        "</svg>"
    ),
    "Zerg": (
        '<svg class="race-icon" viewBox="0 0 24 24" fill="none" aria-hidden="true">'
        '<path d="M12 3C7.2 3 3.5 6.8 3.5 11.5c0 3.7 2.5 6.9 6 7.8 2.8.7 5.8-.5 7.2-3 '
        '1.2-2.1.5-4.9-1.5-6.1-1.6-1-3.8-.5-4.7 1.1-.7 1.2-.2 2.8 1 3.4" '
        'stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/>'
        '<path d="M12 3c3.8 0 7.2 2.3 8.5 5.8" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/>'
        '<circle cx="12.2" cy="13.8" r="1.7" fill="currentColor"/>'
        "</svg>"
    ),
    "Protoss": (
        '<svg class="race-icon" viewBox="0 0 24 24" fill="none" aria-hidden="true">'
        '<polygon points="12,2 20,12 12,22 4,12" stroke="currentColor" stroke-width="2" '
        'fill="currentColor" fill-opacity="0.14"/>'
        '<polygon points="12,6.5 15.8,12 12,17.5 8.2,12" fill="currentColor"/>'
        "</svg>"
    ),
}


def race_theme_class(race: str) -> str:
    r = (race or "").strip().lower()
    if r == "terran":
        return "theme-terran"
    if r == "zerg":
        return "theme-zerg"
    if r == "protoss":
        return "theme-protoss"
    return "theme-neutral"


def race_icon_svg(race: str) -> str:
    return RACE_SVG.get(race, RACE_SVG["Terran"])


def format_mmss(seconds: Optional[int]) -> str:
    if seconds is None:
        return "—"
    mins, secs = divmod(max(0, int(seconds)), 60)
    return f"{mins:02d}:{secs:02d}"


def parse_to_local_dt(raw_dt, tz: ZoneInfo) -> Optional[datetime]:
    """Convert sc2reader datetime or ISO timestamp string into configured local timezone."""
    if raw_dt is None:
        return None
    if isinstance(raw_dt, datetime):
        dt = raw_dt
    else:
        text = str(raw_dt).strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz)


def format_local_dt(raw_dt, tz: ZoneInfo, include_seconds: bool = False) -> str:
    local_dt = parse_to_local_dt(raw_dt, tz)
    if not local_dt:
        return str(raw_dt or "")
    fmt = "%Y-%m-%d %H:%M:%S %Z" if include_seconds else "%Y-%m-%d %H:%M %Z"
    return local_dt.strftime(fmt)


def local_iso_str(raw_dt, tz: ZoneInfo) -> str:
    local_dt = parse_to_local_dt(raw_dt, tz)
    return local_dt.isoformat() if local_dt else str(raw_dt or "")


# --- SQLITE MATCH CATALOG & CAREER INTELLIGENCE ---
def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        PRAGMA foreign_keys = ON;

        CREATE TABLE IF NOT EXISTS matches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            replay_file TEXT UNIQUE NOT NULL,
            match_date_utc TEXT NOT NULL,
            match_date_local TEXT NOT NULL,
            map_name TEXT NOT NULL,
            game_type TEXT NOT NULL,
            length_sec INTEGER NOT NULL,
            length_mmss TEXT NOT NULL,
            primary_result TEXT NOT NULL,
            json_file TEXT NOT NULL,
            html_file TEXT NOT NULL,
            model_used TEXT,
            total_tokens INTEGER DEFAULT 0,
            est_cost_usd REAL DEFAULT 0.0,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS player_match_stats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id INTEGER NOT NULL REFERENCES matches(id) ON DELETE CASCADE,
            player_name TEXT NOT NULL,
            player_key TEXT NOT NULL,
            team_id INTEGER NOT NULL,
            race TEXT NOT NULL,
            result TEXT,
            avg_apm REAL DEFAULT 0.0,
            avg_epm REAL DEFAULT 0.0,
            epm_efficiency_pct INTEGER DEFAULT 0,
            peak_workers INTEGER DEFAULT 0,
            peak_supply_used INTEGER DEFAULT 0,
            peak_supply_made INTEGER DEFAULT 0,
            max_min_unspent INTEGER DEFAULT 0,
            max_gas_unspent INTEGER DEFAULT 0,
            supply_block_samples INTEGER DEFAULT 0,
            workers_at_4m INTEGER,
            min_rate_at_6m INTEGER,
            first_expansion_sec INTEGER,
            first_upgrade_sec INTEGER,
            top_units_json TEXT,
            UNIQUE(match_id, player_key)
        );

        CREATE TABLE IF NOT EXISTS match_findings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id INTEGER NOT NULL REFERENCES matches(id) ON DELETE CASCADE,
            player_key TEXT NOT NULL,
            category TEXT NOT NULL,
            timestamp TEXT,
            title TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_pms_player ON player_match_stats(player_key);
        CREATE INDEX IF NOT EXISTS idx_findings_player ON match_findings(player_key, category);
        CREATE INDEX IF NOT EXISTS idx_matches_date ON matches(match_date_utc DESC);
        """
    )
    conn.commit()
    return conn


def extract_extra_player_metrics(pdata: dict) -> dict:
    """Derive deterministic macro benchmark metrics from snapshots & build timeline."""
    snaps = pdata.get("snapshots") or []
    workers_4m = None
    min_rate_6m = None
    if snaps:
        near_4m = [s for s in snaps if 200 <= s.get("t_sec", 0) <= 280]
        if near_4m:
            best = min(near_4m, key=lambda s: abs(s["t_sec"] - 240))
            workers_4m = int(best.get("workers", 0))
        near_6m = [s for s in snaps if 320 <= s.get("t_sec", 0) <= 400]
        if near_6m:
            best = min(near_6m, key=lambda s: abs(s["t_sec"] - 360))
            min_rate_6m = int(best.get("min_rate", 0))

    first_exp_sec = None
    first_upg_sec = None
    for item in pdata.get("buildings_and_upgrades") or []:
        m = re.match(r"^(\d+)s:(.+)$", str(item))
        if not m:
            continue
        sec = int(m.group(1))
        label = m.group(2)
        if first_upg_sec is None and label.startswith("UPG:"):
            first_upg_sec = sec
        elif first_exp_sec is None and sec >= 15 and label in EXPANSION_BUILDINGS:
            first_exp_sec = sec

    return {
        "workers_at_4m": workers_4m,
        "min_rate_at_6m": min_rate_6m,
        "first_expansion_sec": first_exp_sec,
        "first_upgrade_sec": first_upg_sec,
    }


def canonical_replay_name(name: str) -> str:
    """Strip _analyzed suffix and any leading YYYY-MM-DD_HHMM_ archive prefix."""
    p = Path(name)
    stem = p.stem.removesuffix(ANALYZED_SUFFIX)
    stem = re.sub(r"^\d{4}-\d{2}-\d{2}_\d{4}_", "", stem)
    return f"{stem}{p.suffix}"


def match_unique_key(raw_file: str, raw_date, tz: ZoneInfo) -> str:
    """Unique match key combining UTC match timestamp and replay name so SC2 map-name reuse never collides."""
    canon = canonical_replay_name(raw_file)
    dt_obj = parse_to_local_dt(raw_date, tz)
    if dt_obj:
        stamp = dt_obj.astimezone(timezone.utc).strftime("%Y%m%d_%H%M%S")
        return f"{stamp}_{canon}"
    return canon


def upsert_match_to_db(
    conn: sqlite3.Connection,
    record: dict,
    json_filename: str,
    html_filename: str,
    cfg: AppConfig,
) -> int:
    players = record.get("players") or []
    primary_key = cfg.primary_player.lower()
    ally_key = cfg.ally_player.lower() if cfg.ally_player else ""
    primary_p = next((p for p in players if p.get("name", "").lower() == primary_key), None)
    ally_p = next((p for p in players if ally_key and p.get("name", "").lower() == ally_key), None)

    raw_date = record.get("date") or ""
    replay_file = match_unique_key(record.get("file") or json_filename, raw_date, cfg.tz)
    local_dt_str = format_local_dt(raw_date, cfg.tz, include_seconds=False)
    local_dt_obj = parse_to_local_dt(raw_date, cfg.tz)
    utc_iso = local_dt_obj.astimezone(timezone.utc).isoformat() if local_dt_obj else str(raw_date)

    game_type = record.get("game_type") or ("2v2" if len(players) >= 4 else "1v1")
    length_sec = int(record.get("length_sec", 0) or 0)
    length_mmss = record.get("length_mmss") or format_mmss(length_sec)
    primary_result = (primary_p or {}).get("result") or "Unknown"
    gen = record.get("generation_metadata") or {}
    now_local = datetime.now(cfg.tz).strftime("%Y-%m-%d %H:%M:%S %Z")

    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO matches (
            replay_file, match_date_utc, match_date_local, map_name, game_type,
            length_sec, length_mmss, primary_result, json_file, html_file,
            model_used, total_tokens, est_cost_usd, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(replay_file) DO UPDATE SET
            match_date_utc = excluded.match_date_utc,
            match_date_local = excluded.match_date_local,
            map_name = excluded.map_name,
            game_type = excluded.game_type,
            length_sec = excluded.length_sec,
            length_mmss = excluded.length_mmss,
            primary_result = excluded.primary_result,
            json_file = excluded.json_file,
            html_file = excluded.html_file,
            model_used = excluded.model_used,
            total_tokens = excluded.total_tokens,
            est_cost_usd = excluded.est_cost_usd,
            updated_at = excluded.updated_at
        """,
        (
            replay_file,
            utc_iso,
            local_dt_str,
            record.get("map") or "Unknown Map",
            game_type,
            length_sec,
            length_mmss,
            primary_result,
            json_filename,
            html_filename,
            gen.get("model") or "",
            int(gen.get("total_tokens") or 0),
            float(gen.get("estimated_cost_usd") or 0.0),
            now_local,
        ),
    )
    row = cur.execute("SELECT id FROM matches WHERE replay_file = ?", (replay_file,)).fetchone()
    match_id = int(row["id"])

    cur.execute("DELETE FROM player_match_stats WHERE match_id = ?", (match_id,))
    cur.execute("DELETE FROM match_findings WHERE match_id = ?", (match_id,))

    for p in players:
        extra = extract_extra_player_metrics(p)
        snaps = p.get("snapshots") or []
        peak_wk = p.get("peak_workers")
        if peak_wk is None:
            peak_wk = max((s.get("workers", 0) for s in snaps), default=0)
        peak_su = p.get("peak_supply_used")
        peak_sm = p.get("peak_supply_made")
        if peak_su is None and snaps:
            top_s = max(snaps, key=lambda s: (s.get("supply_used", 0), s.get("supply_made", 0)))
            peak_su = top_s.get("supply_used", 0)
            peak_sm = top_s.get("supply_made", 0)
        cur.execute(
            """
            INSERT INTO player_match_stats (
                match_id, player_name, player_key, team_id, race, result,
                avg_apm, avg_epm, epm_efficiency_pct, peak_workers,
                peak_supply_used, peak_supply_made, max_min_unspent, max_gas_unspent,
                supply_block_samples, workers_at_4m, min_rate_at_6m,
                first_expansion_sec, first_upgrade_sec, top_units_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                match_id,
                p.get("name", "Unknown"),
                p.get("name", "Unknown").lower(),
                int(p.get("team", 0) or 0),
                p.get("race", "Unknown"),
                p.get("result") or "Unknown",
                float(p.get("avg_apm") or 0.0),
                float(p.get("avg_epm") or 0.0),
                int(p.get("epm_efficiency_pct") or 0),
                int(peak_wk or 0),
                int(peak_su or 0),
                int(peak_sm or 0),
                int(p.get("max_min_unspent") or 0),
                int(p.get("max_gas_unspent") or 0),
                int(p.get("supply_block_samples") or 0),
                extra["workers_at_4m"],
                extra["min_rate_at_6m"],
                extra["first_expansion_sec"],
                extra["first_upgrade_sec"],
                json.dumps(p.get("top_units") or []),
            ),
        )

    # Store categorized coaching findings for recurring-habit analysis
    coaching = record.get("coaching") or {}
    # Support both new ("primary") and legacy ("mack") JSON coaching keys
    primary_panel = coaching.get("primary") or coaching.get("mack") or {}
    for pt in primary_panel.get("points") or []:
        cur.execute(
            "INSERT INTO match_findings (match_id, player_key, category, timestamp, title) VALUES (?, ?, ?, ?, ?)",
            (
                match_id,
                primary_key,
                pt.get("category") or "macro",
                pt.get("timestamp") or "",
                pt.get("title") or "",
            ),
        )
    if ally_p:
        sec_panel = coaching.get("secondary") or {}
        for pt in sec_panel.get("points") or []:
            cur.execute(
                "INSERT INTO match_findings (match_id, player_key, category, timestamp, title) VALUES (?, ?, ?, ?, ?)",
                (
                    match_id,
                    ally_key,
                    pt.get("category") or "macro",
                    pt.get("timestamp") or "",
                    pt.get("title") or "",
                ),
            )

    conn.commit()
    return match_id


def sync_existing_jsons_to_db(conn: sqlite3.Connection, cfg: AppConfig) -> int:
    """Import all existing JSON reports (newest file per replay) into SQLite."""
    # Sort oldest-to-newest so if a replay has multiple reports, the newest wins cleanly
    json_files = sorted(cfg.json_dir.glob("*.json"), key=lambda p: p.stat().st_mtime)
    synced = 0
    for jp in json_files:
        hp = cfg.html_dir / f"{jp.stem}.html"
        if not hp.exists():
            continue
        try:
            data = json.loads(jp.read_text(encoding="utf-8"))
        except Exception:
            continue
        upsert_match_to_db(conn, data, jp.name, hp.name, cfg)
        synced += 1
    return synced


def build_player_career_context(
    conn: sqlite3.Connection,
    player_name: str,
    current_map: str,
    current_race: str,
    current_mode: str,
    exclude_key: Optional[str] = None,
) -> Optional[dict]:
    """Query compact historical stats from SQLite to preload into Gemini's coaching prompt."""
    pkey = player_name.lower()
    rows = conn.execute(
        """
        SELECT m.replay_file, m.map_name, m.game_type, m.match_date_utc,
               s.race, s.result, s.avg_apm, s.avg_epm, s.epm_efficiency_pct,
               s.peak_workers, s.max_min_unspent, s.supply_block_samples,
               s.workers_at_4m, s.first_expansion_sec
        FROM player_match_stats s
        JOIN matches m ON m.id = s.match_id
        WHERE s.player_key = ?
        ORDER BY m.match_date_utc DESC
        """,
        (pkey,),
    ).fetchall()

    hist = [r for r in rows if r["replay_file"] != exclude_key]
    if not hist:
        return None

    def avg(vals):
        clean = [v for v in vals if v is not None]
        return round(sum(clean) / len(clean), 1) if clean else None

    def record_str(subset):
        w = sum(1 for r in subset if r["result"] == "Win")
        l = sum(1 for r in subset if r["result"] == "Loss")
        pct = f" ({round(w / (w + l) * 100)}%)" if (w + l) > 0 else ""
        return f"{w}W-{l}L{pct}"

    recent5 = hist[:5]
    same_map = [r for r in hist if r["map_name"] == current_map]
    same_race = [r for r in hist if r["race"] == current_race]
    same_mode = [r for r in hist if r["game_type"] == current_mode]

    # Top recurring non-strength finding titles/categories from past matches
    finding_rows = conn.execute(
        """
        SELECT f.category, COUNT(*) AS cnt
        FROM match_findings f
        JOIN matches m ON m.id = f.match_id
        WHERE f.player_key = ? AND f.category != 'strength'
              AND (? IS NULL OR m.replay_file != ?)
        GROUP BY f.category
        ORDER BY cnt DESC
        LIMIT 3
        """,
        (pkey, exclude_key, exclude_key),
    ).fetchall()

    avg_exp = avg([r["first_expansion_sec"] for r in hist])
    return {
        "player": player_name,
        "historical_games": len(hist),
        "overall_record": record_str(hist),
        f"{current_mode}_record": record_str(same_mode),
        f"{current_race}_record": record_str(same_race),
        "this_map_record": record_str(same_map) if same_map else "First analyzed game on map",
        "career_avg": {
            "apm": avg([r["avg_apm"] for r in hist]),
            "epm": avg([r["avg_epm"] for r in hist]),
            "epm_eff_pct": avg([r["epm_efficiency_pct"] for r in hist]),
            "peak_workers": avg([r["peak_workers"] for r in hist]),
            "workers_at_4m": avg([r["workers_at_4m"] for r in hist]),
            "max_min_unspent": avg([r["max_min_unspent"] for r in hist]),
            "supply_block_samples": avg([r["supply_block_samples"] for r in hist]),
            "first_expansion_mmss": format_mmss(int(round(avg_exp))) if avg_exp is not None else None,
        },
        "last_5_avg": {
            "epm": avg([r["avg_epm"] for r in recent5]),
            "peak_workers": avg([r["peak_workers"] for r in recent5]),
            "max_min_unspent": avg([r["max_min_unspent"] for r in recent5]),
        },
        "top_recurring_focus_areas": [
            f"{r['category']} ({r['cnt']}x)" for r in finding_rows
        ],
    }


# --- REPLAY PARSING (TRUE REAL-TIME APM & EPM) ---
def compute_apm_epm(replay) -> dict[int, dict[str, float]]:
    """Compute true real-time APM and EPM per player, avoiding sc2reader's LotV 1.4x winner bug."""
    leave_real_sec: dict[int, float] = {}
    for e in replay.game_events:
        if type(e).__name__ == "PlayerLeaveEvent" and getattr(e, "player", None):
            pid = e.player.pid
            t_real = e.frame / REAL_FPS
            if pid not in leave_real_sec or t_real < leave_real_sec[pid]:
                leave_real_sec[pid] = t_real

    total_real_sec = max(float(replay.game_length.seconds), 1.0)
    state = {
        p.pid: {
            "apm_cnt": 0,
            "epm_cnt": 0,
            "pending_sel": False,
            "last_cmd_t": -999.0,
            "last_cmd_key": "",
        }
        for p in replay.players
    }

    for e in replay.game_events:
        player = getattr(e, "player", None)
        if not player or player.pid not in state:
            continue
        st = state[player.pid]
        tname = type(e).__name__
        t_real = e.frame / REAL_FPS

        if tname in SELECTION_EVENT_TYPES:
            st["apm_cnt"] += 1
            st["pending_sel"] = True
        elif tname in GROUP_EDIT_EVENT_TYPES:
            st["apm_cnt"] += 1
            if st["pending_sel"]:
                st["epm_cnt"] += 1
                st["pending_sel"] = False
            st["epm_cnt"] += 1
        elif tname in CMD_EVENT_TYPES:
            st["apm_cnt"] += 1
            ability = getattr(e, "ability_name", "") or ""
            is_update = tname.startswith("UpdateTarget")
            is_spam_repeat = (
                (is_update and (t_real - st["last_cmd_t"]) < 1.5)
                or (
                    ability in SPAM_REPEAT_ABILITIES
                    and ability == st["last_cmd_key"]
                    and (t_real - st["last_cmd_t"]) < 1.0
                )
            )
            if not is_spam_repeat:
                if st["pending_sel"]:
                    st["epm_cnt"] += 1
                    st["pending_sel"] = False
                st["epm_cnt"] += 1
                st["last_cmd_t"] = t_real
                if not is_update:
                    st["last_cmd_key"] = ability

    results: dict[int, dict[str, float]] = {}
    for p in replay.players:
        st = state[p.pid]
        played_sec = min(leave_real_sec.get(p.pid, total_real_sec), total_real_sec)
        mins = max(played_sec / 60.0, 1e-6)
        avg_apm = round(st["apm_cnt"] / mins, 1) if played_sec >= 15 else 0.0
        avg_epm = round(st["epm_cnt"] / mins, 1) if played_sec >= 15 else 0.0
        eff = int(round((avg_epm / avg_apm) * 100)) if avg_apm > 0 else 0
        results[p.pid] = {
            "avg_apm": avg_apm,
            "avg_epm": avg_epm,
            "epm_efficiency_pct": eff,
        }
    return results


def parse_replay(path: Path, cfg: AppConfig) -> dict:
    r = sc2reader.load_replay(str(path), load_level=4)
    apm_epm = compute_apm_epm(r)

    players = {
        p.pid: {
            "name": p.name,
            "team": p.team_id,
            "race": p.play_race,
            "result": p.result,
            "avg_apm": apm_epm[p.pid]["avg_apm"],
            "avg_epm": apm_epm[p.pid]["avg_epm"],
            "epm_efficiency_pct": apm_epm[p.pid]["epm_efficiency_pct"],
            "peak_workers": 0,
            "peak_supply": "0/0",
            "peak_supply_used": 0,
            "peak_supply_made": 0,
            "max_min_unspent": 0,
            "max_gas_unspent": 0,
            "supply_block_samples": 0,
            "top_units": [],
            "buildings_and_upgrades": [],
            "unit_counts": {},
            "snapshots": [],
        }
        for p in r.players
    }

    for e in r.events:
        real_sec = int(round(e.second / 1.4))
        if e.name == "UnitInitEvent" and getattr(e, "control_pid", None) in players:
            u = e.unit_type_name
            if not u.startswith(SKIP_PREFIXES) and u not in SKIP_UNITS:
                players[e.control_pid]["buildings_and_upgrades"].append(f"{real_sec}s:{u}")
        elif e.name == "UnitBornEvent" and getattr(e, "control_pid", None) in players:
            u = e.unit_type_name
            if real_sec > 0 and not u.startswith(SKIP_PREFIXES) and u not in SKIP_UNITS:
                counts = players[e.control_pid]["unit_counts"]
                counts[u] = counts.get(u, 0) + 1
        elif e.name == "UpgradeCompleteEvent" and e.pid in players:
            if not e.upgrade_type_name.startswith(SKIP_PREFIXES):
                players[e.pid]["buildings_and_upgrades"].append(f"{real_sec}s:UPG:{e.upgrade_type_name}")
        elif e.name == "PlayerStatsEvent" and e.pid in players and e.second % 60 == 0:
            used = int(e.food_used)
            made = int(e.food_made)
            players[e.pid]["snapshots"].append({
                "t_sec": real_sec,
                "workers": e.workers_active_count,
                "min_unspent": e.minerals_current,
                "gas_unspent": e.vespene_current,
                "min_rate": e.minerals_collection_rate,
                "gas_rate": e.vespene_collection_rate,
                "supply_used": used,
                "supply_made": made,
                "supply": f"{used}/{made}",
            })

    for pdata in players.values():
        snaps = pdata["snapshots"]
        if snaps:
            pdata["peak_workers"] = max(s["workers"] for s in snaps)
            peak_sup_snap = max(snaps, key=lambda s: (s["supply_used"], s["supply_made"]))
            pdata["peak_supply_used"] = peak_sup_snap["supply_used"]
            pdata["peak_supply_made"] = peak_sup_snap["supply_made"]
            pdata["peak_supply"] = f"{peak_sup_snap['supply_used']}/{peak_sup_snap['supply_made']}"
            pdata["max_min_unspent"] = max(s["min_unspent"] for s in snaps)
            pdata["max_gas_unspent"] = max(s["gas_unspent"] for s in snaps)
            pdata["supply_block_samples"] = sum(
                1 for s in snaps if s["t_sec"] >= 30 and s["supply_made"] < 200 and s["supply_used"] >= s["supply_made"]
            )
        combat_units = [
            (u, c) for u, c in pdata["unit_counts"].items() if u not in NON_COMBAT_UNITS
        ]
        combat_units.sort(key=lambda kv: kv[1], reverse=True)
        pdata["top_units"] = [f"{u} x{c}" for u, c in combat_units[:5]]

    length_sec = r.game_length.seconds
    return {
        "file": canonical_replay_name(path.name),
        "map": r.map_name,
        "game_type": r.game_type,
        "length_sec": length_sec,
        "length_mmss": format_mmss(length_sec),
        "date": str(r.date),
        "date_local": format_local_dt(r.date, cfg.tz, include_seconds=False),
        "timezone": cfg.tz_name,
        "players": list(players.values()),
    }


# --- BALANCED PROMPTING & MULTI-MODEL CASCADE ---
def build_coaching_prompt(
    match_data: dict,
    cfg: AppConfig,
    career_context: dict,
) -> str:
    player_names = {p.get("name", "").lower() for p in match_data.get("players", [])}
    has_ally = bool(cfg.ally_player) and cfg.ally_player.lower() in player_names
    ally_label = (
        f"{cfg.ally_player} ({cfg.ally_display_name})"
        if cfg.ally_display_name
        else cfg.ally_player
    )

    common_rules = """
Coaching tone & consistency rules:
- Use the SAME balanced, constructive, data-driven coaching tone for every coached player: direct and honest about the biggest mistakes, while clearly acknowledging what they executed well. No harsh insults and no fluff.
- For each coached player's `points` list (3-4 items): include 1 concrete `strength` point (what worked well) plus 2-3 highest-impact timestamped areas to fix (macro leaks, supply blocks, worker saturation, upgrade/expansion timings, EPM efficiency, scouting, or unit composition).
- Give exactly 3 concrete, immediately actionable next-game drills in `action_items`.

Data accuracy & historical context rules:
- Use `peak_workers` (NOT total workers born in `unit_counts`) for worker saturation.
- Use `avg_apm`, `avg_epm`, and `epm_efficiency_pct` accurately.
- Use `team` IDs to identify allies and opponents.
- Convert `t_sec` and building/upgrade timestamps (already in real seconds) to `MM:SS`.
- When `career_context` is provided, compare this match against the player's historical averages and recurring focus areas (e.g., calling out an EPM jump, better/worse worker saturation, or a persistent macro leak).
- Never invent timings, buildings, or units not present in the JSON.
- If `result` is null/None, do not assume win or loss.
"""

    if has_ally:
        role_block = f"""You are an expert StarCraft II coach analyzing a parsed team replay JSON.

Coached players:
- `primary` panel: "{cfg.primary_player}"
- `secondary` panel: "{ally_label}"

Deliver consistent, balanced, high-signal coaching for BOTH players, including team synergy/composition notes where relevant.
"""
    else:
        role_block = f"""You are an expert StarCraft II coach analyzing a parsed 1v1 replay JSON.

Panels:
- `primary` panel: "{cfg.primary_player}" — balanced, constructive coaching (1 concrete strength + 2-3 highest-impact timestamped fixes + 3 next-game drills).
- `secondary` panel: Opponent Breakdown & Counter-Strategy — analyze the opponent's build order, key tech/upgrade timings, economy curve, and army composition (3-4 timestamped observations) plus 3 concrete counter-strategy adjustments for next time.
"""

    context_block = (
        f"\nCareer Context (historical database summary for coached players):\n{json.dumps(career_context)}\n"
        if career_context
        else ""
    )
    return f"{role_block}\n{common_rules}{context_block}"


def estimate_cost_usd(
    model_id: str,
    prompt_tokens: int,
    candidates_tokens: int,
    thoughts_tokens: int,
    cached_tokens: int = 0,
) -> Optional[float]:
    rates = MODEL_PRICING_PER_1M.get(model_id)
    if not rates:
        return None
    billable_input = max(0, prompt_tokens - cached_tokens)
    cost = (
        (billable_input / 1_000_000) * rates["input"]
        + (cached_tokens / 1_000_000) * rates["cached_input"]
        + ((candidates_tokens + thoughts_tokens) / 1_000_000) * rates["output"]
    )
    return round(cost, 6)


def generate_coaching_data(
    client: genai.Client,
    match_data: dict,
    cfg: AppConfig,
    career_context: dict,
    model_list: list[str],
    exhausted_models: set[str],
) -> tuple[CoachingPayload, dict]:
    prompt = build_coaching_prompt(match_data, cfg, career_context)
    contents = f"{prompt}\n\nMatch JSON:\n{json.dumps(match_data)}"

    active_models = [m for m in model_list if m not in exhausted_models] or list(model_list)
    attempted_models: list[str] = []
    last_exc: Optional[Exception] = None
    response = None
    chosen_model = active_models[0]

    t0 = time.perf_counter()
    for idx, model_id in enumerate(active_models):
        is_last = idx == len(active_models) - 1
        max_attempts = 3 if is_last else 1
        attempted_models.append(model_id)

        for attempt in range(1, max_attempts + 1):
            try:
                print(f"  Requesting coaching from {model_id}...")
                response = client.models.generate_content(
                    model=model_id,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=CoachingPayload,
                        thinking_config=types.ThinkingConfig(thinking_level=cfg.thinking_level),
                    ),
                )
                chosen_model = model_id
                break
            except Exception as exc:
                last_exc = exc
                err_txt = str(exc)
                is_quota_or_missing = any(
                    k in err_txt for k in ("429", "RESOURCE_EXHAUSTED", "404", "NOT_FOUND")
                )
                is_overload = any(k in err_txt for k in ("503", "UNAVAILABLE", "500", "DEADLINE_EXCEEDED"))

                if is_quota_or_missing:
                    print(f"  {model_id} unavailable/quota-exhausted; falling back to next model...")
                    exhausted_models.add(model_id)
                    break
                if is_overload:
                    if not is_last:
                        print(f"  {model_id} experiencing high demand (503); cascading to next model...")
                        break
                    if attempt < max_attempts:
                        wait_s = 3 * (2 ** (attempt - 1))
                        print(f"  {model_id} transient 503 (attempt {attempt}/{max_attempts}); retrying in {wait_s}s...")
                        time.sleep(wait_s)
                        continue
                raise
        if response is not None:
            break

    if response is None:
        raise RuntimeError(f"All configured models failed ({', '.join(attempted_models)}): {last_exc}")

    elapsed_sec = round(time.perf_counter() - t0, 2)
    raw_text = (response.text or "").strip()
    raw_text = re.sub(r"^```json\s*", "", raw_text, flags=re.IGNORECASE)
    raw_text = re.sub(r"\s*```$", "", raw_text)
    coaching = CoachingPayload.model_validate_json(raw_text)

    usage = getattr(response, "usage_metadata", None)
    prompt_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
    candidates_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
    thoughts_tokens = int(getattr(usage, "thoughts_token_count", 0) or 0)
    cached_tokens = int(getattr(usage, "cached_content_token_count", 0) or 0)
    total_tokens = int(
        getattr(usage, "total_token_count", 0) or (prompt_tokens + candidates_tokens + thoughts_tokens)
    )
    est_cost = estimate_cost_usd(chosen_model, prompt_tokens, candidates_tokens, thoughts_tokens, cached_tokens)

    gen_meta = {
        "model": chosen_model,
        "attempted_models": attempted_models,
        "fallback_used": len(attempted_models) > 1,
        "thinking_level": str(cfg.thinking_level.value).lower(),
        "generated_at": datetime.now(cfg.tz).strftime("%Y-%m-%d %H:%M:%S %Z"),
        "timezone": cfg.tz_name,
        "generation_sec": elapsed_sec,
        "prompt_tokens": prompt_tokens,
        "candidates_tokens": candidates_tokens,
        "thoughts_tokens": thoughts_tokens,
        "cached_tokens": cached_tokens,
        "total_tokens": total_tokens,
        "estimated_cost_usd": est_cost,
        "career_context_used": bool(career_context),
        "sc2reader_version": sc2reader.__version__,
        "genai_version": genai.__version__,
    }
    return coaching, gen_meta


# --- HTML RENDERING (LIGHT MODE + RACE-THEMED) ---
def pick_milestone_timestamps(players: list[dict], max_rows: int = 5) -> list[int]:
    all_ts = sorted({s["t_sec"] for p in players for s in p.get("snapshots", []) if s["t_sec"] > 0})
    if len(all_ts) <= max_rows:
        return all_ts
    indices = [round(i * (len(all_ts) - 1) / (max_rows - 1)) for i in range(max_rows)]
    seen = []
    for idx in indices:
        val = all_ts[idx]
        if val not in seen:
            seen.append(val)
    return seen


def order_players(players: list[dict], cfg: AppConfig) -> list[dict]:
    primary_key = cfg.primary_player.lower()
    ally_key = cfg.ally_player.lower() if cfg.ally_player else ""
    primary_p = next((p for p in players if p["name"].lower() == primary_key), None)
    primary_team = primary_p["team"] if primary_p else None

    def sort_key(p: dict):
        name_l = p["name"].lower()
        if name_l == primary_key:
            return (0, 0, p["name"])
        if ally_key and name_l == ally_key:
            return (0, 1, p["name"])
        if primary_team is not None and p["team"] == primary_team:
            return (0, 2, p["name"])
        return (1, p["team"], p["name"])

    return sorted(players, key=sort_key)


def render_coaching_panel_html(
    title: str,
    subtitle_tag: str,
    race: str,
    panel: CoachingPanel,
    action_heading: str,
    top_units: list[str],
    career_hint: Optional[dict] = None,
) -> str:
    theme_cls = race_theme_class(race)
    icon = race_icon_svg(race)
    esc = html_lib.escape

    points_html = []
    for pt in panel.points:
        is_strength = pt.category == "strength"
        card_cls = "point-card is-strength" if is_strength else "point-card"
        ts_badge = f'<span class="ts-pill">{esc(pt.timestamp)}</span>' if pt.timestamp else ""
        cat_label = "STRENGTH" if is_strength else pt.category.upper()
        cat_cls = "cat-pill strength" if is_strength else "cat-pill"
        points_html.append(
            f'<div class="{card_cls}">'
            f'  <div class="point-head">{ts_badge}<span class="{cat_cls}">{esc(cat_label)}</span><span class="point-title">{esc(pt.title)}</span></div>'
            f'  <p class="point-detail">{esc(pt.detail)}</p>'
            f"</div>"
        )

    cols_cls = "actions-grid cols-2" if len(panel.action_items) <= 2 else "actions-grid cols-3"
    actions_html = []
    for idx, act in enumerate(panel.action_items, start=1):
        actions_html.append(
            f'<div class="action-card">'
            f'  <div class="action-title"><span class="action-num">{idx}</span>{esc(act.title)}</div>'
            f'  <p class="action-desc">{esc(act.instruction)}</p>'
            f"</div>"
        )

    ribbon_parts = []
    if top_units:
        unit_chips = "".join(f'<span class="unit-chip">{esc(u)}</span>' for u in top_units)
        ribbon_parts.append(f'<span class="units-label">Army Built:</span>{unit_chips}')
    if career_hint and career_hint.get("historical_games"):
        cavg = career_hint.get("career_avg") or {}
        ribbon_parts.append(
            f'<span class="career-chip">Baseline ({career_hint["historical_games"]}g): '
            f'{cavg.get("epm", "-")} EPM &middot; {cavg.get("peak_workers", "-")} wk</span>'
        )
    units_ribbon = f'<div class="units-ribbon">{"".join(ribbon_parts)}</div>' if ribbon_parts else ""

    return f"""
    <section class="coach-panel {theme_cls}">
      <div class="panel-header">
        <div class="panel-title-wrap">
          <span class="race-badge-icon">{icon}</span>
          <h2>{esc(title)}</h2>
        </div>
        <span class="race-pill">{esc(race)} &middot; {esc(subtitle_tag)}</span>
      </div>
      <div class="panel-body">
        <div class="verdict-box">
          <span class="verdict-tag">Coach Assessment</span>
          <p>{esc(panel.verdict)}</p>
        </div>
        <div class="points-list">
          {"".join(points_html)}
        </div>
        {units_ribbon}
        <div class="actions-section">
          <div class="actions-heading">{esc(action_heading)}</div>
          <div class="{cols_cls}">
            {"".join(actions_html)}
          </div>
        </div>
      </div>
    </section>
    """


def render_html_report(
    match_data: dict,
    coaching: CoachingPayload,
    gen_meta: dict,
    cfg: AppConfig,
    career_context: dict,
) -> str:
    esc = html_lib.escape
    players = order_players(match_data["players"], cfg)
    primary_key = cfg.primary_player.lower()
    ally_key = cfg.ally_player.lower() if cfg.ally_player else ""

    primary_p = next((p for p in players if p["name"].lower() == primary_key), players[0])
    ally_p = next((p for p in players if ally_key and p["name"].lower() == ally_key), None)
    opponent_p = next((p for p in players if p["team"] != primary_p["team"]), players[-1])

    has_ally = ally_p is not None
    game_type = match_data.get("game_type") or ("2v2" if len(players) >= 4 else "1v1")

    primary_result = primary_p.get("result") or "Unknown"
    result_cls = "win" if primary_result == "Win" else ("loss" if primary_result == "Loss" else "unknown")
    result_label = "VICTORY" if primary_result == "Win" else ("DEFEAT" if primary_result == "Loss" else "RESULT UNKNOWN")

    team1_players = [p for p in players if p["team"] == primary_p["team"]]
    team2_players = [p for p in players if p["team"] != primary_p["team"]]
    matchup_text = (
        " + ".join(p["race"] for p in team1_players)
        + " vs "
        + " + ".join(p["race"] for p in team2_players)
    )

    ally_badge_label = cfg.ally_display_name.upper() if cfg.ally_display_name else "ALLY"

    cards_html = []
    for p in players:
        theme_cls = race_theme_class(p["race"])
        icon = race_icon_svg(p["race"])
        name_l = p["name"].lower()
        role_chip = ""
        if name_l == primary_key:
            role_chip = '<span class="role-chip you">YOU</span>'
        elif ally_key and name_l == ally_key:
            role_chip = f'<span class="role-chip ally">{esc(ally_badge_label)}</span>'
        elif p["team"] == primary_p["team"]:
            role_chip = '<span class="role-chip ally">ALLY</span>'

        pres = p.get("result") or "Unknown"
        pres_cls = "win" if pres == "Win" else ("loss" if pres == "Loss" else "unknown")
        eff = p.get("epm_efficiency_pct", 0)
        eff_cls = "eff-good" if eff >= 60 else ("eff-mid" if eff >= 45 else "eff-low")

        cards_html.append(
            f'<div class="player-card {theme_cls}">'
            f'  <div class="pcard-top">'
            f'    <div class="pcard-name-wrap">'
            f'      <span class="race-badge-icon small">{icon}</span>'
            f'      <span class="pcard-name">{esc(p["name"])}</span>'
            f"      {role_chip}"
            f"    </div>"
            f'    <div class="pcard-right">'
            f'      <span class="pcard-race">{esc(p["race"])} &middot; T{p["team"]}</span>'
            f'      <span class="mini-pill {pres_cls}">{esc(pres)}</span>'
            f"    </div>"
            f"  </div>"
            f'  <div class="metrics-grid">'
            f'    <div class="metric"><span class="m-lbl">APM</span><span class="m-val">{p["avg_apm"]:.1f}</span></div>'
            f'    <div class="metric"><span class="m-lbl">EPM <em class="{eff_cls}">({eff}%)</em></span><span class="m-val">{p["avg_epm"]:.1f}</span></div>'
            f'    <div class="metric"><span class="m-lbl">Peak Workers</span><span class="m-val">{p["peak_workers"]}</span></div>'
            f'    <div class="metric"><span class="m-lbl">Peak Supply</span><span class="m-val">{esc(p["peak_supply"])}</span></div>'
            f'    <div class="metric"><span class="m-lbl">Max Bank Min</span><span class="m-val">{p["max_min_unspent"]:,}</span></div>'
            f'    <div class="metric"><span class="m-lbl">Max Bank Gas</span><span class="m-val">{p["max_gas_unspent"]:,}</span></div>'
            f"  </div>"
            f"</div>"
        )

    primary_panel_html = render_coaching_panel_html(
        title=f"{primary_p['name']} — Coaching & Fixes",
        subtitle_tag="Balanced Review",
        race=primary_p["race"],
        panel=coaching.primary,
        action_heading="3 Concrete Drills for Next Game",
        top_units=primary_p.get("top_units", []),
        career_hint=career_context.get(primary_p["name"]),
    )

    if has_ally:
        ally_title_name = (
            f"{ally_p['name']} ({cfg.ally_display_name})"
            if cfg.ally_display_name
            else ally_p["name"]
        )
        secondary_panel_html = render_coaching_panel_html(
            title=f"{ally_title_name} — Coaching & Fixes",
            subtitle_tag="Balanced Review",
            race=ally_p["race"],
            panel=coaching.secondary,
            action_heading="3 Concrete Drills for Next Game",
            top_units=ally_p.get("top_units", []),
            career_hint=career_context.get(ally_p["name"]),
        )
    else:
        secondary_panel_html = render_coaching_panel_html(
            title=f"Opponent Breakdown — {opponent_p['name']}",
            subtitle_tag="Counter-Strategy",
            race=opponent_p["race"],
            panel=coaching.secondary,
            action_heading="3 Counter-Play Adjustments for Next Time",
            top_units=opponent_p.get("top_units", []),
            career_hint=None,
        )

    milestone_ts = pick_milestone_timestamps(players, max_rows=5)
    snap_lookup = {
        p["name"]: {s["t_sec"]: s for s in p.get("snapshots", [])}
        for p in players
    }
    th_cells = "".join(
        f'<th><span class="dot {race_theme_class(p["race"])}"></span>{esc(p["name"])} <span class="th-sub">({esc(p["race"][0])} · T{p["team"]})</span></th>'
        for p in players
    )
    tbody_rows = []
    for ts in milestone_ts:
        tds = [f'<td class="mono ts-col">{format_mmss(ts)}</td>']
        for p in players:
            s = snap_lookup[p["name"]].get(ts)
            if not s:
                tds.append('<td class="muted">&mdash;</td>')
            else:
                blocked = s["supply_made"] < 200 and s["supply_used"] >= s["supply_made"]
                high_bank = s["min_unspent"] >= 1000
                sup_cls = "flag-block" if blocked else ""
                bank_cls = "flag-bank" if high_bank else ""
                tds.append(
                    f"<td>"
                    f'<span class="cell-wk"><strong>{s["workers"]}</strong> wk</span>'
                    f'<span class="sep">&middot;</span>'
                    f'<span class="cell-sup {sup_cls}"><strong>{s["supply_used"]}/{s["supply_made"]}</strong> sup</span>'
                    f'<span class="sep">&middot;</span>'
                    f'<span class="cell-bank {bank_cls}">{s["min_unspent"]:,}m / {s["gas_unspent"]:,}g</span>'
                    f"</td>"
                )
        tbody_rows.append(f"<tr>{''.join(tds)}</tr>")

    cost_str = (
        f"~${gen_meta['estimated_cost_usd']:.4f} est."
        if gen_meta.get("estimated_cost_usd") is not None
        else "N/A"
    )
    thoughts_note = (
        f" ({gen_meta['thoughts_tokens']:,} thinking)" if gen_meta.get("thoughts_tokens", 0) > 0 else ""
    )
    fallback_note = (
        f" [fallback from {gen_meta['attempted_models'][0]}]"
        if gen_meta.get("fallback_used")
        else ""
    )
    date_display = match_data.get("date_local") or format_local_dt(match_data.get("date"), cfg.tz)
    player_grid_cls = "players-grid cols-4" if len(players) >= 4 else f"players-grid cols-{max(len(players), 2)}"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{esc(match_data["map"])} ({esc(game_type)}) — SC2 Coaching Report</title>
<style>
  :root {{
    --canvas: #edf1f7;
    --surface: #ffffff;
    --ink: #0f172a;
    --ink-soft: #334155;
    --muted: #64748b;
    --border: #d7e0ec;
    --shadow: 0 2px 10px rgba(15, 23, 42, 0.06);

    --accent: #334155;
    --accent-dark: #1e293b;
    --accent-soft: #f1f5f9;
    --accent-border: #cbd5e1;
    --header-grad: linear-gradient(135deg, #f1f5f9 0%, #ffffff 100%);
  }}

  .theme-terran {{
    --accent: #1d4ed8;
    --accent-dark: #1e3a8a;
    --accent-soft: #eff6ff;
    --accent-border: #bfdbfe;
    --header-grad: linear-gradient(135deg, #dbeafe 0%, #eff6ff 55%, #f8fafc 100%);
  }}
  .theme-zerg {{
    --accent: #7e22ce;
    --accent-dark: #581c87;
    --accent-soft: #faf5ff;
    --accent-border: #e9d5ff;
    --header-grad: linear-gradient(135deg, #f3e8ff 0%, #faf5ff 55%, #fdf4ff 100%);
  }}
  .theme-protoss {{
    --accent: #b45309;
    --accent-dark: #78350f;
    --accent-soft: #fffbeb;
    --accent-border: #fde68a;
    --header-grad: linear-gradient(135deg, #fef3c7 0%, #fffbeb 55%, #ffffff 100%);
  }}

  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    height: 100%;
    background: radial-gradient(circle at top right, #e2ebf8 0%, var(--canvas) 55%);
    color: var(--ink);
    font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
    -webkit-font-smoothing: antialiased;
  }}

  .dashboard {{
    height: 100vh;
    max-width: 1920px;
    margin: 0 auto;
    padding: 10px 14px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }}

  .top-bar {{
    flex-shrink: 0;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 8px 16px;
    box-shadow: var(--shadow);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
  }}
  .top-left {{ display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }}
  .top-left h1 {{ font-size: 20px; font-weight: 800; color: var(--ink); letter-spacing: -0.2px; }}
  .top-right {{ display: flex; align-items: center; gap: 16px; font-size: 13.5px; color: var(--ink-soft); }}
  .top-right strong {{ color: var(--ink); }}
  .back-link {{
    text-decoration: none;
    color: #1d4ed8;
    font-weight: 600;
    background: #eff6ff;
    border: 1px solid #bfdbfe;
    padding: 4px 10px;
    border-radius: 8px;
    font-size: 12.5px;
  }}
  .back-link:hover {{ background: #dbeafe; }}

  .pill {{
    display: inline-flex;
    align-items: center;
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 700;
    letter-spacing: 0.4px;
  }}
  .pill.win {{ background: #dcfce7; color: #166534; border: 1px solid #86efac; }}
  .pill.loss {{ background: #fee2e2; color: #991b1b; border: 1px solid #fca5a5; }}
  .pill.unknown {{ background: #fef9c3; color: #854d0e; border: 1px solid #fde047; }}
  .pill.mode {{ background: #e2e8f0; color: #1e293b; }}

  .players-grid {{ flex-shrink: 0; display: grid; gap: 10px; }}
  .players-grid.cols-4 {{ grid-template-columns: repeat(4, 1fr); }}
  .players-grid.cols-3 {{ grid-template-columns: repeat(3, 1fr); }}
  .players-grid.cols-2 {{ grid-template-columns: repeat(2, 1fr); }}

  .player-card {{
    background: linear-gradient(180deg, var(--accent-soft) 0%, #ffffff 55%);
    border: 1px solid var(--accent-border);
    border-top: 4px solid var(--accent);
    border-radius: 12px;
    padding: 9px 12px;
    box-shadow: var(--shadow);
  }}
  .pcard-top {{ display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px; gap: 6px; }}
  .pcard-name-wrap {{ display: flex; align-items: center; gap: 6px; min-width: 0; }}
  .pcard-name {{ font-size: 16px; font-weight: 800; color: var(--accent-dark); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .pcard-right {{ display: flex; align-items: center; gap: 6px; flex-shrink: 0; }}
  .pcard-race {{ font-size: 12px; font-weight: 600; color: var(--muted); }}
  .role-chip {{ font-size: 10px; font-weight: 800; padding: 2px 6px; border-radius: 5px; letter-spacing: 0.4px; }}
  .role-chip.you {{ background: var(--accent); color: #ffffff; }}
  .role-chip.ally {{ background: var(--accent-soft); color: var(--accent-dark); border: 1px solid var(--accent-border); }}
  .mini-pill {{ font-size: 11px; font-weight: 700; padding: 2px 7px; border-radius: 999px; }}
  .mini-pill.win {{ background: #dcfce7; color: #166534; }}
  .mini-pill.loss {{ background: #fee2e2; color: #991b1b; }}
  .mini-pill.unknown {{ background: #fef9c3; color: #854d0e; }}

  .race-badge-icon {{
    display: inline-flex; align-items: center; justify-content: center;
    width: 28px; height: 28px; border-radius: 8px;
    background: #ffffff; border: 1px solid var(--accent-border); color: var(--accent); flex-shrink: 0;
  }}
  .race-badge-icon.small {{ width: 22px; height: 22px; border-radius: 6px; }}
  .race-icon {{ width: 17px; height: 17px; }}
  .race-badge-icon.small .race-icon {{ width: 14px; height: 14px; }}

  .metrics-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; }}
  .metric {{
    background: rgba(255, 255, 255, 0.88);
    border: 1px solid #e2e8f0;
    border-radius: 8px;
    padding: 5px 8px;
    display: flex; flex-direction: column; gap: 1px;
  }}
  .m-lbl {{ font-size: 10.5px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.3px; color: var(--muted); }}
  .m-lbl em {{ font-style: normal; font-weight: 800; }}
  .eff-good {{ color: #15803d; }}
  .eff-mid {{ color: #b45309; }}
  .eff-low {{ color: #b91c1c; }}
  .m-val {{ font-size: 15.5px; font-weight: 800; color: var(--ink); font-variant-numeric: tabular-nums; }}

  .coaching-grid {{
    flex: 1 1 auto; min-height: 0;
    display: grid; grid-template-columns: 1fr 1fr; gap: 12px;
  }}
  .coach-panel {{
    background: var(--surface);
    border: 1px solid var(--accent-border);
    border-left: 5px solid var(--accent);
    border-radius: 14px;
    box-shadow: var(--shadow);
    display: flex; flex-direction: column; min-height: 0; overflow: hidden;
  }}
  .panel-header {{
    background: var(--header-grad);
    border-bottom: 1px solid var(--accent-border);
    padding: 10px 16px;
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-shrink: 0;
  }}
  .panel-title-wrap {{ display: flex; align-items: center; gap: 10px; }}
  .panel-header h2 {{ font-size: 17.5px; font-weight: 800; color: var(--accent-dark); }}
  .race-pill {{
    font-size: 12px; font-weight: 700; color: var(--accent-dark);
    background: #ffffff; border: 1px solid var(--accent-border);
    padding: 3px 10px; border-radius: 999px; white-space: nowrap;
  }}

  .panel-body {{
    flex: 1 1 auto; min-height: 0;
    padding: 12px 16px;
    display: flex; flex-direction: column; justify-content: space-between; gap: 10px;
    overflow-y: auto;
  }}

  .verdict-box {{
    background: var(--accent-soft);
    border: 1px solid var(--accent-border);
    border-radius: 10px;
    padding: 10px 13px;
  }}
  .verdict-tag {{
    display: inline-block; font-size: 11px; font-weight: 800;
    text-transform: uppercase; letter-spacing: 0.5px; color: var(--accent); margin-bottom: 3px;
  }}
  .verdict-box p {{ font-size: 15.5px; font-weight: 600; line-height: 1.4; color: var(--ink); }}

  .points-list {{ display: flex; flex-direction: column; gap: 8px; }}
  .point-card {{
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-left: 3px solid var(--accent);
    border-radius: 9px;
    padding: 9px 12px;
  }}
  .point-card.is-strength {{
    background: #f0fdf4;
    border-color: #bbf7d0;
    border-left-color: #16a34a;
  }}
  .point-head {{ display: flex; align-items: center; gap: 7px; margin-bottom: 3px; flex-wrap: wrap; }}
  .ts-pill {{
    font-family: Consolas, monospace; font-size: 12px; font-weight: 700;
    background: var(--accent); color: #ffffff; padding: 2px 7px; border-radius: 5px;
  }}
  .cat-pill {{
    font-size: 10.5px; font-weight: 800; letter-spacing: 0.4px;
    background: #e2e8f0; color: #334155; padding: 2px 6px; border-radius: 5px;
  }}
  .cat-pill.strength {{ background: #dcfce7; color: #166534; border: 1px solid #86efac; }}
  .point-title {{ font-size: 15px; font-weight: 800; color: var(--ink); }}
  .point-detail {{ font-size: 14.5px; line-height: 1.42; color: var(--ink-soft); }}

  .units-ribbon {{ display: flex; align-items: center; flex-wrap: wrap; gap: 6px; font-size: 12.5px; }}
  .units-label {{ font-weight: 700; color: var(--muted); text-transform: uppercase; font-size: 11px; letter-spacing: 0.4px; }}
  .unit-chip {{
    background: var(--accent-soft); color: var(--accent-dark);
    border: 1px solid var(--accent-border); padding: 2px 8px; border-radius: 6px; font-weight: 600;
  }}
  .career-chip {{
    margin-left: auto; background: #f1f5f9; color: #475569;
    border: 1px solid #cbd5e1; padding: 2px 8px; border-radius: 6px; font-weight: 600; font-size: 11.5px;
  }}

  .actions-section {{
    background: linear-gradient(180deg, var(--accent-soft) 0%, #f8fafc 100%);
    border: 1px solid var(--accent-border);
    border-radius: 10px;
    padding: 10px 12px;
  }}
  .actions-heading {{
    font-size: 12px; font-weight: 800; text-transform: uppercase;
    letter-spacing: 0.5px; color: var(--accent-dark); margin-bottom: 7px;
  }}
  .actions-grid {{ display: grid; gap: 8px; }}
  .actions-grid.cols-3 {{ grid-template-columns: repeat(3, 1fr); }}
  .actions-grid.cols-2 {{ grid-template-columns: repeat(2, 1fr); }}
  .action-card {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 8px 10px; }}
  .action-title {{
    display: flex; align-items: center; gap: 6px;
    font-size: 13.5px; font-weight: 800; color: var(--accent-dark); margin-bottom: 3px;
  }}
  .action-num {{
    display: inline-flex; align-items: center; justify-content: center;
    width: 18px; height: 18px; border-radius: 999px;
    background: var(--accent); color: #ffffff; font-size: 11px; font-weight: 800; flex-shrink: 0;
  }}
  .action-desc {{ font-size: 13.2px; line-height: 1.38; color: var(--ink-soft); }}

  .milestone-card {{
    flex-shrink: 0; background: var(--surface);
    border: 1px solid var(--border); border-radius: 12px; box-shadow: var(--shadow); overflow: hidden;
  }}
  .milestone-head {{
    padding: 6px 14px; background: #f8fafc; border-bottom: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between;
  }}
  .milestone-head h3 {{ font-size: 13.5px; font-weight: 800; color: var(--ink); text-transform: uppercase; letter-spacing: 0.4px; }}
  .legend {{ display: flex; gap: 12px; font-size: 11.5px; color: var(--muted); }}
  .milestone-card table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  .milestone-card th {{
    text-align: left; padding: 5px 12px; background: #f1f5f9;
    border-bottom: 1px solid var(--border); font-size: 12px; font-weight: 700; color: var(--ink);
  }}
  .th-sub {{ color: var(--muted); font-weight: 600; }}
  .milestone-card td {{
    padding: 5px 12px; border-bottom: 1px solid #eef2f7;
    color: var(--ink-soft); font-variant-numeric: tabular-nums;
  }}
  .milestone-card tbody tr:last-child td {{ border-bottom: none; }}
  .mono {{ font-family: Consolas, monospace; }}
  .ts-col {{ font-weight: 800; color: var(--ink); width: 78px; }}
  .sep {{ margin: 0 5px; color: #cbd5e1; }}
  .flag-block {{ color: #b91c1c; background: #fee2e2; padding: 1px 5px; border-radius: 4px; }}
  .flag-bank {{ color: #9a3412; background: #ffedd5; padding: 1px 5px; border-radius: 4px; font-weight: 700; }}
  .dot {{
    display: inline-block; width: 9px; height: 9px; border-radius: 999px;
    margin-right: 6px; background: var(--accent); vertical-align: middle;
  }}

  .meta-footer {{
    flex-shrink: 0; background: #f8fafc; border: 1px solid var(--border); border-radius: 10px;
    padding: 6px 14px; display: flex; align-items: center; justify-content: space-between;
    flex-wrap: wrap; gap: 10px; font-size: 12px; color: var(--muted);
  }}
  .meta-group {{ display: flex; align-items: center; flex-wrap: wrap; gap: 14px; }}
  .meta-item strong {{ color: var(--ink-soft); font-weight: 700; }}
</style>
</head>
<body>
  <div class="dashboard">
    <header class="top-bar">
      <div class="top-left">
        <h1>{esc(match_data["map"])}</h1>
        <span class="pill mode">{esc(game_type)}</span>
        <span class="pill {result_cls}">{result_label}</span>
        <span style="color:#475569;font-size:14px;font-weight:600;">{esc(matchup_text)}</span>
      </div>
      <div class="top-right">
        <span>Length: <strong>{esc(match_data["length_mmss"])}</strong></span>
        <span>Match Date: <strong>{esc(date_display)}</strong></span>
        <a class="back-link" href="../index.html">&larr; All Reports</a>
      </div>
    </header>

    <section class="{player_grid_cls}">
      {"".join(cards_html)}
    </section>

    <main class="coaching-grid">
      {primary_panel_html}
      {secondary_panel_html}
    </main>

    <section class="milestone-card">
      <div class="milestone-head">
        <h3>Economy &amp; Supply Milestones</h3>
        <div class="legend">
          <span><span class="flag-block">Supply Blocked</span></span>
          <span><span class="flag-bank">1,000+ Unspent Min</span></span>
        </div>
      </div>
      <table>
        <thead>
          <tr>
            <th>Time</th>
            {th_cells}
          </tr>
        </thead>
        <tbody>
          {"".join(tbody_rows)}
        </tbody>
      </table>
    </section>

    <footer class="meta-footer">
      <div class="meta-group">
        <span class="meta-item"><strong>Model:</strong> {esc(gen_meta["model"])} (thinking: {esc(gen_meta["thinking_level"])}){esc(fallback_note)}</span>
        <span class="meta-item"><strong>Generated:</strong> {esc(gen_meta["generated_at"])} ({gen_meta["generation_sec"]}s)</span>
        <span class="meta-item"><strong>Tokens:</strong> {gen_meta["prompt_tokens"]:,} in &middot; {gen_meta["candidates_tokens"]:,} out{thoughts_note} &middot; <strong>{gen_meta["total_tokens"]:,} total</strong></span>
        <span class="meta-item"><strong>API Cost:</strong> {esc(cost_str)}</span>
      </div>
      <div class="meta-group">
        <span class="meta-item"><strong>Pipeline:</strong> sc2reader {esc(gen_meta["sc2reader_version"])} &rarr; google-genai {esc(gen_meta["genai_version"])}</span>
      </div>
    </footer>
  </div>
</body>
</html>
"""


def archive_destination(path: Path, match_date, cfg: AppConfig) -> Path:
    """Compute collision-free destination under _Analyzed/YYYY-MM/YYYY-MM-DD_HHMM_<Name>.SC2Replay."""
    local_dt = parse_to_local_dt(match_date, cfg.tz) or datetime.fromtimestamp(path.stat().st_mtime, tz=cfg.tz)
    month_dir = cfg.archive_dir / local_dt.strftime("%Y-%m")
    month_dir.mkdir(parents=True, exist_ok=True)

    clean_stem = path.stem.removesuffix(ANALYZED_SUFFIX)
    clean_stem = re.sub(r"^\d{4}-\d{2}-\d{2}_\d{4}_", "", clean_stem)
    # Remove trailing SC2 duplicate counter like " (6)" since timestamp guarantees uniqueness
    clean_stem = re.sub(r"\s*\(\d+\)$", "", clean_stem).strip()
    dated_name = f"{local_dt.strftime('%Y-%m-%d_%H%M')}_{clean_stem}{path.suffix}"
    dest = month_dir / dated_name

    # Extra safety if two matches ever share the exact same minute and map
    counter = 2
    while dest.exists() and dest.resolve() != path.resolve():
        dest = month_dir / f"{local_dt.strftime('%Y-%m-%d_%H%M')}_{clean_stem}_{counter}{path.suffix}"
        counter += 1
    return dest


def mark_replay_analyzed(path: Path, cfg: AppConfig, match_date=None) -> Path:
    if cfg.rename_mode == "move":
        # If already inside _Analyzed, leave in place
        try:
            path.resolve().relative_to(cfg.archive_dir.resolve())
            return path
        except ValueError:
            pass
        dest = archive_destination(path, match_date, cfg)
        shutil.move(str(path), str(dest))
        return dest

    if path.stem.endswith(ANALYZED_SUFFIX):
        return path
    new_name = f"{path.stem}{ANALYZED_SUFFIX}{path.suffix}"
    dest = path.with_name(new_name)
    path.rename(dest)
    return dest


def handle_short_replay(path: Path, cfg: AppConfig) -> str:
    """Apply configured SHORT_REPLAY_ACTION (delete | move | keep) to <min-seconds replays."""
    if cfg.short_replay_action == "delete":
        path.unlink(missing_ok=True)
        return "deleted"
    if cfg.short_replay_action == "move":
        cfg.skipped_dir.mkdir(parents=True, exist_ok=True)
        dest = cfg.skipped_dir / path.name
        counter = 2
        while dest.exists():
            dest = cfg.skipped_dir / f"{path.stem}_{counter}{path.suffix}"
            counter += 1
        shutil.move(str(path), str(dest))
        return f"moved to {dest.relative_to(cfg.replay_dir)}"
    return "kept"


def prune_old_archived_replays(cfg: AppConfig) -> int:
    """Delete archived replays older than RETENTION_DAYS if configured (>0)."""
    if cfg.retention_days <= 0 or not cfg.archive_dir.exists():
        return 0
    cutoff = time.time() - (cfg.retention_days * 86400)
    removed = 0
    for f in cfg.archive_dir.rglob("*.SC2Replay"):
        if f.stat().st_mtime < cutoff:
            f.unlink(missing_ok=True)
            removed += 1
    return removed


def cleanup_replay_folder(cfg: AppConfig, min_seconds: int) -> None:
    """Organize already-analyzed replays into _Analyzed/YYYY-MM/ and handle short instant-leave games."""
    if not cfg.replay_dir.exists():
        raise SystemExit(f"REPLAY_DIR does not exist: {cfg.replay_dir}")

    moved = 0
    short_handled = 0
    remaining_pending = 0

    for replay_path in sorted(cfg.replay_dir.glob("*.SC2Replay"), key=lambda f: f.stat().st_mtime):
        try:
            header = sc2reader.load_replay(str(replay_path), load_level=2)
        except Exception as exc:
            print(f"Skipping unreadable replay {replay_path.name}: {exc}")
            continue

        if replay_path.stem.endswith(ANALYZED_SUFFIX):
            dest = archive_destination(replay_path, header.date, cfg)
            shutil.move(str(replay_path), str(dest))
            moved += 1
        elif header.game_length.seconds < min_seconds:
            action = handle_short_replay(replay_path, cfg)
            print(
                f"Short replay ({format_mmss(header.game_length.seconds)} < {min_seconds}s): "
                f"{replay_path.name} -> {action}"
            )
            short_handled += 1
        else:
            remaining_pending += 1

    pruned = prune_old_archived_replays(cfg)
    print(
        f"Cleanup complete. Archived: {moved} -> {cfg.archive_dir} | "
        f"Short replays ({cfg.short_replay_action}): {short_handled} | "
        f"Pruned (>{cfg.retention_days}d): {pruned} | "
        f"Un-analyzed remaining in root: {remaining_pending}"
    )


# --- INDEX & CAREER INSIGHTS DASHBOARD ---
def build_career_card_html(conn: sqlite3.Connection, player_name: str, display_label: str) -> str:
    esc = html_lib.escape
    pkey = player_name.lower()
    rows = conn.execute(
        """
        SELECT s.race, s.result, s.avg_apm, s.avg_epm, s.epm_efficiency_pct,
               s.peak_workers, s.max_min_unspent, s.supply_block_samples, s.first_expansion_sec
        FROM player_match_stats s
        JOIN matches m ON m.id = s.match_id
        WHERE s.player_key = ?
        ORDER BY m.match_date_utc DESC
        """,
        (pkey,),
    ).fetchall()
    if not rows:
        return ""

    def avg(vals):
        clean = [v for v in vals if v is not None]
        return sum(clean) / len(clean) if clean else 0.0

    n = len(rows)
    wins = sum(1 for r in rows if r["result"] == "Win")
    losses = sum(1 for r in rows if r["result"] == "Loss")
    wr = f"{round(wins / (wins + losses) * 100)}%" if (wins + losses) > 0 else "—"

    avg_apm = avg([r["avg_apm"] for r in rows])
    avg_epm = avg([r["avg_epm"] for r in rows])
    avg_eff = avg([r["epm_efficiency_pct"] for r in rows])
    avg_wk = avg([r["peak_workers"] for r in rows])
    avg_bank = avg([r["max_min_unspent"] for r in rows])
    exp_vals = [r["first_expansion_sec"] for r in rows if r["first_expansion_sec"] is not None]
    avg_exp_str = format_mmss(int(round(sum(exp_vals) / len(exp_vals)))) if exp_vals else "—"

    recent10 = rows[:10]
    d_epm = avg([r["avg_epm"] for r in recent10]) - avg_epm
    d_wk = avg([r["peak_workers"] for r in recent10]) - avg_wk
    d_bank = avg([r["max_min_unspent"] for r in recent10]) - avg_bank

    def trend_chip(label: str, delta: float, higher_is_better: bool = True, decimals: int = 1) -> str:
        sign = "+" if delta >= 0 else ""
        val_str = f"{sign}{delta:.{decimals}f}"
        if abs(delta) < 0.2:
            cls = "trend-flat"
        elif (delta > 0 and higher_is_better) or (delta < 0 and not higher_is_better):
            cls = "trend-up"
        else:
            cls = "trend-down"
        return f'<span class="trend-chip {cls}">{esc(label)} {val_str}</span>'

    # Race breakdown
    race_counts: dict[str, list[int]] = {}
    for r in rows:
        rc = r["race"]
        race_counts.setdefault(rc, [0, 0, 0])
        race_counts[rc][0] += 1
        if r["result"] == "Win":
            race_counts[rc][1] += 1
        elif r["result"] == "Loss":
            race_counts[rc][2] += 1
    top_race = max(race_counts.items(), key=lambda kv: kv[1][0])[0]
    race_chips = "".join(
        f'<span class="race-tag {race_theme_class(rc)}">{esc(rc)}: {w}W-{l}L ({tot}g)</span>'
        for rc, (tot, w, l) in sorted(race_counts.items(), key=lambda kv: kv[1][0], reverse=True)
    )

    return f"""
    <div class="career-card {race_theme_class(top_race)}">
      <div class="career-top">
        <div class="career-title">{race_icon_svg(top_race)}<span>{esc(display_label)}</span></div>
        <span class="career-rec">{wins}W - {losses}L ({wr}) &middot; {n}g</span>
      </div>
      <div class="career-metrics">
        <div><span class="cm-lbl">Avg APM / EPM</span><span class="cm-val">{avg_apm:.1f} / {avg_epm:.1f} <small>({avg_eff:.0f}%)</small></span></div>
        <div><span class="cm-lbl">Avg Peak Workers</span><span class="cm-val">{avg_wk:.1f}</span></div>
        <div><span class="cm-lbl">Avg Max Bank</span><span class="cm-val">{avg_bank:,.0f}m</span></div>
        <div><span class="cm-lbl">Avg 1st Expand</span><span class="cm-val">{avg_exp_str}</span></div>
      </div>
      <div class="career-row">
        <span class="cr-lbl">Last 10 vs Career:</span>
        {trend_chip("EPM", d_epm, True, 1)}
        {trend_chip("Workers", d_wk, True, 1)}
        {trend_chip("Max Bank", d_bank, False, 0)}
      </div>
      <div class="career-row">
        <span class="cr-lbl">By Race:</span>
        {race_chips}
      </div>
    </div>
    """


def build_index_html(conn: sqlite3.Connection, cfg: AppConfig) -> Path:
    esc = html_lib.escape
    primary_key = cfg.primary_player.lower()
    ally_key = cfg.ally_player.lower() if cfg.ally_player else ""
    ally_col_label = (
        f"{cfg.ally_player} ({cfg.ally_display_name})"
        if cfg.ally_display_name
        else (cfg.ally_player or "Teammate")
    )

    matches = conn.execute(
        "SELECT * FROM matches ORDER BY match_date_utc DESC"
    ).fetchall()

    # Load player stats grouped by match_id
    stats_by_match: dict[int, list[sqlite3.Row]] = {}
    for row in conn.execute("SELECT * FROM player_match_stats").fetchall():
        stats_by_match.setdefault(int(row["match_id"]), []).append(row)

    wins_2v2 = sum(1 for m in matches if m["game_type"] == "2v2" and m["primary_result"] == "Win")
    losses_2v2 = sum(1 for m in matches if m["game_type"] == "2v2" and m["primary_result"] == "Loss")
    wins_1v1 = sum(1 for m in matches if m["game_type"] == "1v1" and m["primary_result"] == "Win")
    losses_1v1 = sum(1 for m in matches if m["game_type"] == "1v1" and m["primary_result"] == "Loss")
    total_tokens_all = sum(int(m["total_tokens"] or 0) for m in matches)
    total_cost_all = sum(float(m["est_cost_usd"] or 0.0) for m in matches)

    # Map performance breakdown
    map_rows = conn.execute(
        """
        SELECT map_name,
               COUNT(*) AS games,
               SUM(CASE WHEN primary_result = 'Win' THEN 1 ELSE 0 END) AS wins,
               SUM(CASE WHEN primary_result = 'Loss' THEN 1 ELSE 0 END) AS losses
        FROM matches
        GROUP BY map_name
        ORDER BY games DESC
        LIMIT 8
        """
    ).fetchall()
    map_chips = "".join(
        f'<span class="map-chip"><strong>{esc(r["map_name"])}</strong> '
        f'{r["wins"]}W-{r["losses"]}L '
        f'({round(r["wins"] / max(r["wins"] + r["losses"], 1) * 100)}%)</span>'
        for r in map_rows
    )

    def fmt_player_cell(p: Optional[sqlite3.Row]) -> str:
        if p is None:
            return '<span class="muted">Solo 1v1</span>'
        rcls = race_theme_class(p["race"])
        return (
            f'<span class="race-tag {rcls}">{esc(p["race"])}</span> '
            f'{p["avg_apm"]:.1f} / <strong>{p["avg_epm"]:.1f}</strong> EPM'
        )

    rows_html = []
    for m in matches:
        pstats = stats_by_match.get(int(m["id"]), [])
        p_primary = next((p for p in pstats if p["player_key"] == primary_key), None)
        p_ally = next((p for p in pstats if ally_key and p["player_key"] == ally_key), None)
        opponents = ", ".join(
            f"{p['player_name']} ({p['race'][0]})"
            for p in pstats
            if p["player_key"] not in {primary_key, ally_key}
        )
        res = m["primary_result"] or "Unknown"
        badge_cls = "win" if res == "Win" else ("loss" if res == "Loss" else "unknown")
        tok_str = f"{m['total_tokens']:,}" if m["total_tokens"] else "&mdash;"
        model_short = (m["model_used"] or "—").replace("gemini-", "")

        rows_html.append(
            f'<tr data-mode="{esc(m["game_type"])}">'
            f'<td class="mono">{esc(m["match_date_local"])}</td>'
            f'<td><a class="report-link" href="reports/{esc(m["html_file"])}">{esc(m["map_name"])}</a></td>'
            f'<td><span class="pill mode">{esc(m["game_type"])}</span></td>'
            f'<td><span class="pill {badge_cls}">{esc(res)}</span></td>'
            f'<td class="mono">{esc(m["length_mmss"])}</td>'
            f"<td>{fmt_player_cell(p_primary)}</td>"
            f"<td>{fmt_player_cell(p_ally)}</td>"
            f'<td class="muted">{esc(opponents)}</td>'
            f'<td class="mono muted">{esc(model_short)}</td>'
            f'<td class="mono muted">{tok_str}</td>'
            f"</tr>"
        )

    primary_career = build_career_card_html(conn, cfg.primary_player, cfg.primary_player)
    ally_career = build_career_card_html(conn, cfg.ally_player, ally_col_label) if cfg.ally_player else ""
    career_grid_cls = "career-grid cols-2" if (primary_career and ally_career) else "career-grid cols-1"
    updated_local = datetime.now(cfg.tz).strftime("%Y-%m-%d %H:%M:%S %Z")
    tz_label = datetime.now(cfg.tz).strftime("%Z")

    index_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>SC2 Coaching Reports &amp; Career Insights</title>
<style>
  :root {{
    --bg: #edf1f7;
    --panel: #ffffff;
    --border: #d7e0ec;
    --text: #0f172a;
    --muted: #64748b;
    --accent: #1d4ed8;
  }}
  .theme-terran {{ --accent: #1d4ed8; --accent-dark: #1e3a8a; --accent-soft: #eff6ff; --accent-border: #bfdbfe; }}
  .theme-zerg {{ --accent: #7e22ce; --accent-dark: #581c87; --accent-soft: #faf5ff; --accent-border: #e9d5ff; }}
  .theme-protoss {{ --accent: #b45309; --accent-dark: #78350f; --accent-soft: #fffbeb; --accent-border: #fde68a; }}
  .theme-neutral {{ --accent: #334155; --accent-dark: #1e293b; --accent-soft: #f1f5f9; --accent-border: #cbd5e1; }}

  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 24px 32px;
    background: radial-gradient(circle at top right, #e2ebf8 0%, var(--bg) 55%);
    color: var(--text);
    font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
  }}
  .header {{
    display: flex; justify-content: space-between; align-items: flex-end;
    margin-bottom: 16px; gap: 16px; flex-wrap: wrap;
  }}
  h1 {{ margin: 0; font-size: 26px; font-weight: 800; }}
  .sub {{ color: var(--muted); font-size: 13.5px; margin-top: 4px; }}
  .stats {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
    gap: 10px; margin-bottom: 14px;
  }}
  .card {{
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    padding: 12px 15px; box-shadow: 0 2px 8px rgba(15, 23, 42, 0.05);
  }}
  .card .label {{ color: var(--muted); font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.5px; }}
  .card .val {{ font-size: 21px; font-weight: 800; margin-top: 4px; color: var(--text); }}

  .career-grid {{ display: grid; gap: 12px; margin-bottom: 12px; }}
  .career-grid.cols-2 {{ grid-template-columns: 1fr 1fr; }}
  .career-grid.cols-1 {{ grid-template-columns: 1fr; }}
  .career-card {{
    background: linear-gradient(180deg, var(--accent-soft) 0%, #ffffff 55%);
    border: 1px solid var(--accent-border);
    border-left: 5px solid var(--accent);
    border-radius: 12px; padding: 13px 16px;
    box-shadow: 0 2px 8px rgba(15, 23, 42, 0.05);
  }}
  .career-top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }}
  .career-title {{ display: flex; align-items: center; gap: 8px; font-size: 17px; font-weight: 800; color: var(--accent-dark); }}
  .race-icon {{ width: 20px; height: 20px; color: var(--accent); }}
  .career-rec {{ font-size: 13px; font-weight: 700; color: var(--muted); }}
  .career-metrics {{
    display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin-bottom: 10px;
  }}
  .career-metrics > div {{
    background: rgba(255,255,255,0.9); border: 1px solid #e2e8f0; border-radius: 8px; padding: 6px 9px;
  }}
  .cm-lbl {{ display: block; font-size: 10.5px; font-weight: 700; text-transform: uppercase; color: var(--muted); }}
  .cm-val {{ font-size: 15px; font-weight: 800; color: var(--text); }}
  .cm-val small {{ color: var(--muted); font-weight: 700; }}
  .career-row {{ display: flex; align-items: center; flex-wrap: wrap; gap: 6px; margin-top: 6px; font-size: 12.5px; }}
  .cr-lbl {{ font-size: 11px; font-weight: 700; text-transform: uppercase; color: var(--muted); }}
  .trend-chip {{ padding: 2px 8px; border-radius: 6px; font-weight: 700; font-size: 12px; }}
  .trend-up {{ background: #dcfce7; color: #166534; }}
  .trend-down {{ background: #fee2e2; color: #991b1b; }}
  .trend-flat {{ background: #e2e8f0; color: #475569; }}

  .map-bar {{
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    padding: 10px 14px; margin-bottom: 14px; display: flex; align-items: center;
    flex-wrap: wrap; gap: 8px; font-size: 12.5px;
  }}
  .map-chip {{ background: #f8fafc; border: 1px solid #e2e8f0; padding: 3px 9px; border-radius: 8px; color: #334155; }}

  .filters {{ display: flex; gap: 8px; }}
  .btn {{
    background: var(--panel); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 7px 14px; cursor: pointer; font-size: 13px; font-weight: 600;
  }}
  .btn.active {{ background: var(--accent); color: #ffffff; border-color: var(--accent); }}
  .table-wrap {{
    background: var(--panel); border: 1px solid var(--border); border-radius: 14px;
    overflow: hidden; box-shadow: 0 2px 10px rgba(15, 23, 42, 0.05);
  }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13.5px; }}
  th {{
    text-align: left; padding: 11px 12px; color: var(--muted); font-size: 11.5px; font-weight: 700;
    text-transform: uppercase; letter-spacing: 0.5px; border-bottom: 1px solid var(--border); background: #f8fafc;
  }}
  td {{ padding: 10px 12px; border-bottom: 1px solid #eef2f7; }}
  tr:hover td {{ background: #f8fafc; }}
  .report-link {{ color: var(--accent); text-decoration: none; font-weight: 700; }}
  .report-link:hover {{ text-decoration: underline; }}
  .mono {{ font-family: Consolas, monospace; font-size: 12.5px; }}
  .muted {{ color: var(--muted); }}
  .pill {{ display: inline-block; padding: 3px 9px; border-radius: 999px; font-size: 11.5px; font-weight: 700; }}
  .pill.win {{ background: #dcfce7; color: #166534; border: 1px solid #86efac; }}
  .pill.loss {{ background: #fee2e2; color: #991b1b; border: 1px solid #fca5a5; }}
  .pill.unknown {{ background: #fef9c3; color: #854d0e; border: 1px solid #fde047; }}
  .pill.mode {{ background: #e2e8f0; color: #1e293b; }}
  .race-tag {{ display: inline-block; padding: 2px 7px; border-radius: 6px; font-size: 11.5px; font-weight: 700; margin-right: 4px; }}
  .race-tag.theme-terran {{ background: #dbeafe; color: #1e3a8a; }}
  .race-tag.theme-zerg {{ background: #f3e8ff; color: #581c87; }}
  .race-tag.theme-protoss {{ background: #fef3c7; color: #78350f; }}
  .race-tag.theme-neutral {{ background: #e2e8f0; color: #334155; }}
</style>
</head>
<body>
  <div class="header">
    <div>
      <h1>SC2 Coaching Reports &amp; Career Insights</h1>
      <div class="sub">Updated {esc(updated_local)} &middot; {len(matches)} analyzed match(es) &middot; Database: sc2_coaching.db</div>
    </div>
    <div class="filters">
      <button class="btn active" onclick="filterMode('all', this)">All ({len(matches)})</button>
      <button class="btn" onclick="filterMode('2v2', this)">2v2 ({sum(1 for m in matches if m['game_type'] == '2v2')})</button>
      <button class="btn" onclick="filterMode('1v1', this)">1v1 ({sum(1 for m in matches if m['game_type'] == '1v1')})</button>
    </div>
  </div>
  <div class="stats">
    <div class="card"><div class="label">Total Analyzed</div><div class="val">{len(matches)}</div></div>
    <div class="card"><div class="label">2v2 Record (Known)</div><div class="val">{wins_2v2}W - {losses_2v2}L</div></div>
    <div class="card"><div class="label">1v1 Record (Known)</div><div class="val">{wins_1v1}W - {losses_1v1}L</div></div>
    <div class="card"><div class="label">Tokens / Est. Cost</div><div class="val" style="font-size:18px;">{total_tokens_all:,} <span style="color:#64748b;font-size:13px;">(~${total_cost_all:.4f})</span></div></div>
  </div>

  <div class="{career_grid_cls}">
    {primary_career}
    {ally_career}
  </div>

  <div class="map-bar">
    <span class="cr-lbl">Map Performance:</span>
    {map_chips}
  </div>

  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th>Date ({esc(tz_label)})</th>
          <th>Map (Open Report)</th>
          <th>Mode</th>
          <th>Result</th>
          <th>Length</th>
          <th>{esc(cfg.primary_player)}</th>
          <th>{esc(ally_col_label)}</th>
          <th>Opponents</th>
          <th>Model</th>
          <th>Tokens</th>
        </tr>
      </thead>
      <tbody>
        {"".join(rows_html)}
      </tbody>
    </table>
  </div>
<script>
  function filterMode(mode, btn) {{
    document.querySelectorAll('.btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    document.querySelectorAll('tbody tr').forEach(tr => {{
      tr.style.display = (mode === 'all' || tr.dataset.mode === mode) ? '' : 'none';
    }});
  }}
</script>
</body>
</html>
"""
    cfg.index_html.write_text(index_doc, encoding="utf-8")
    return cfg.index_html


# --- CLI ENTRYPOINT ---
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Parse SC2 replays, catalog career stats in SQLite, and generate Gemini coaching reports."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--count",
        type=int,
        default=DEFAULT_MAX_REPLAYS,
        help=f"Number of un-analyzed replays to process (default: {DEFAULT_MAX_REPLAYS}).",
    )
    group.add_argument(
        "--all",
        action="store_true",
        help="Analyze all un-analyzed replays matching filters.",
    )
    group.add_argument(
        "--file",
        type=str,
        default=None,
        help="Analyze (or re-analyze) a specific replay filename or full path.",
    )
    group.add_argument(
        "--sync-db",
        action="store_true",
        help="Backfill existing JSON reports into sc2_coaching.db and rebuild index.html without calling Gemini.",
    )
    group.add_argument(
        "--cleanup",
        action="store_true",
        help="Move already-analyzed replays into _Analyzed/YYYY-MM/, handle <min-seconds games, and prune old archives if RETENTION_DAYS > 0.",
    )
    parser.add_argument(
        "--mode",
        choices=("all", "2v2", "1v1"),
        default="all",
        help="Filter replays by game mode (default: all).",
    )
    parser.add_argument(
        "--min-seconds",
        type=int,
        default=DEFAULT_MIN_DURATION_SEC,
        help=f"Skip replays shorter than this many seconds (default: {DEFAULT_MIN_DURATION_SEC}).",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="Override GEMINI_MODELS cascade with a specific model ID for this run.",
    )
    parser.add_argument(
        "--no-open",
        action="store_true",
        help="Do not automatically open the report or index in the browser.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    cfg = load_config(
        require_api_key=not (args.sync_db or args.cleanup),
        require_replay_dir=not args.sync_db,
    )

    if args.cleanup:
        cleanup_replay_folder(cfg, min_seconds=args.min_seconds)
        return

    cfg.json_dir.mkdir(parents=True, exist_ok=True)
    cfg.html_dir.mkdir(parents=True, exist_ok=True)
    conn = init_db(cfg.db_path)

    if args.sync_db:
        # Clear legacy keys before full clean resync so match keys stay normalized
        conn.execute("DELETE FROM matches")
        conn.commit()
        synced = sync_existing_jsons_to_db(conn, cfg)
        index_path = build_index_html(conn, cfg)
        conn.close()
        print(f"Synced {synced} JSON report(s) into {cfg.db_path}")
        print(f"Rebuilt index: {index_path}")
        if not args.no_open:
            webbrowser.open(index_path.resolve().as_uri())
        return

    # Fast failover per model so quota/overload errors cascade cleanly
    client = genai.Client(
        api_key=cfg.api_key,
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(attempts=2, initial_delay=1.5, max_delay=5.0)
        ),
    )

    model_list = [args.model.strip()] if args.model else list(cfg.models)
    exhausted_models: set[str] = set()

    if args.file:
        candidate = Path(args.file)
        if not candidate.is_absolute():
            candidate = cfg.replay_dir / args.file
        if not candidate.exists():
            conn.close()
            raise SystemExit(f"Replay file not found: {candidate}")
        pending = [candidate]
        target_count = 1
    else:
        if not cfg.replay_dir.exists():
            conn.close()
            raise SystemExit(f"REPLAY_DIR does not exist: {cfg.replay_dir}")
        pending = [
            p
            for p in sorted(
                cfg.replay_dir.glob("*.SC2Replay"),
                key=lambda f: f.stat().st_mtime,
                reverse=True,
            )
            if not p.stem.endswith(ANALYZED_SUFFIX)
        ]
        if not pending:
            print("No un-analyzed replays found.")
            conn.close()
            return
        target_count = None if args.all else args.count

    analyzed_reports: list[Path] = []
    skipped: list[str] = []
    failed: list[str] = []

    for replay_path in pending:
        if target_count is not None and len(analyzed_reports) >= target_count:
            break

        try:
            header = sc2reader.load_replay(str(replay_path), load_level=2)
        except Exception as exc:
            print(f"Failed to read header for {replay_path.name}: {exc}")
            failed.append(replay_path.name)
            continue

        if not args.file and header.game_length.seconds < args.min_seconds:
            action = handle_short_replay(replay_path, cfg)
            reason = f"{replay_path.name} ({format_mmss(header.game_length.seconds)} < {args.min_seconds}s, {action})"
            print(f"Skipping short replay: {reason}")
            skipped.append(reason)
            continue

        if not args.file and args.mode != "all" and header.game_type != args.mode:
            continue

        try:
            print(f"Parsing {replay_path.name} ({header.game_type}, {format_mmss(header.game_length.seconds)})...")
            match_data = parse_replay(replay_path, cfg)
            current_key = match_unique_key(match_data["file"], match_data["date"], cfg.tz)

            # Preload compact career context from SQLite for coached players
            career_context: dict = {}
            for p in match_data["players"]:
                if p["name"].lower() in {cfg.primary_player.lower(), cfg.ally_player.lower()}:
                    ctx = build_player_career_context(
                        conn,
                        player_name=p["name"],
                        current_map=match_data["map"],
                        current_race=p["race"],
                        current_mode=match_data["game_type"],
                        exclude_key=current_key,
                    )
                    if ctx:
                        career_context[p["name"]] = ctx

            coaching, gen_meta = generate_coaching_data(
                client=client,
                match_data=match_data,
                cfg=cfg,
                career_context=career_context,
                model_list=model_list,
                exhausted_models=exhausted_models,
            )

            stamp = datetime.now(cfg.tz).strftime("%Y%m%d_%H%M%S")
            clean_stem = replay_path.stem.removesuffix(ANALYZED_SUFFIX)
            safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", clean_stem).strip("_")
            base_name = f"{stamp}_{safe_stem}"

            full_record = {
                **match_data,
                "coaching": coaching.model_dump(),
                "generation_metadata": gen_meta,
            }
            json_path = cfg.json_dir / f"{base_name}.json"
            json_path.write_text(json.dumps(full_record, indent=2), encoding="utf-8")

            html_content = render_html_report(match_data, coaching, gen_meta, cfg, career_context)
            html_path = cfg.html_dir / f"{base_name}.html"
            html_path.write_text(html_content, encoding="utf-8")

            upsert_match_to_db(conn, full_record, json_path.name, html_path.name, cfg)
            archived_path = mark_replay_analyzed(replay_path, cfg, match_date=match_data["date"])
            analyzed_reports.append(html_path)

            cost_note = (
                f"~${gen_meta['estimated_cost_usd']:.4f}"
                if gen_meta.get("estimated_cost_usd") is not None
                else "N/A"
            )
            print(
                f"Saved report: {html_path} "
                f"({gen_meta['model']}, {gen_meta['total_tokens']:,} tokens, {cost_note}, {gen_meta['generation_sec']}s)"
            )
            print(f"Marked replay: {archived_path.name}")
        except Exception as exc:
            print(f"Error analyzing {replay_path.name}: {exc}", file=sys.stderr)
            failed.append(replay_path.name)
            if target_count == 1:
                conn.close()
                raise SystemExit(1)

    if analyzed_reports:
        prune_old_archived_replays(cfg)
        index_path = build_index_html(conn, cfg)
        print(f"Updated index: {index_path}")

        if not args.no_open:
            target_to_open = analyzed_reports[0] if len(analyzed_reports) == 1 else index_path
            webbrowser.open(target_to_open.resolve().as_uri())

    conn.close()
    print(
        f"Done. Analyzed: {len(analyzed_reports)} | Skipped: {len(skipped)} | Failed: {len(failed)}"
    )
    if failed:
        print("Failed replays:", ", ".join(failed))


if __name__ == "__main__":
    main()

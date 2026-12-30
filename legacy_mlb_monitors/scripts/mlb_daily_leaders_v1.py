#!/usr/bin/env python3
"""Capture, rank, render, and optionally publish every MLB daily stat leader."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterable

import requests
from PIL import Image, ImageDraw, ImageFont


VERSION = "1.0.0"
API_ROOT = "https://statsapi.mlb.com/api/v1/stats"
USER_AGENT = "ABET-MLB-Daily-Leaders/1.0"
GROUPS = ("hitting", "pitching")
CARD_COLUMNS = 3
CARD_HEIGHT = 116
CANVAS_WIDTH = 1600

KNOWN_STATS = {
    "hitting": {
        "gamesPlayed", "groundOuts", "airOuts", "runs", "doubles", "triples",
        "homeRuns", "strikeOuts", "baseOnBalls", "intentionalWalks", "hits",
        "hitByPitch", "avg", "atBats", "obp", "slg", "ops", "caughtStealing",
        "stolenBases", "stolenBasePercentage", "caughtStealingPercentage",
        "groundIntoDoublePlay", "groundIntoTriplePlay", "numberOfPitches",
        "plateAppearances", "totalBases", "rbi", "leftOnBase", "sacBunts",
        "sacFlies", "babip", "groundOutsToAirouts", "catchersInterference",
        "atBatsPerHomeRun",
    },
    "pitching": {
        "gamesPlayed", "gamesStarted", "groundOuts", "airOuts", "runs", "doubles",
        "triples", "homeRuns", "strikeOuts", "baseOnBalls", "intentionalWalks",
        "hits", "hitByPitch", "avg", "atBats", "obp", "slg", "ops",
        "caughtStealing", "stolenBases", "stolenBasePercentage",
        "caughtStealingPercentage", "groundIntoDoublePlay", "numberOfPitches",
        "era", "inningsPitched", "outsPitched", "wins", "losses", "saves",
        "saveOpportunities", "holds", "blownSaves", "earnedRuns", "whip",
        "battersFaced", "outs", "gamesPitched", "completeGames", "shutouts",
        "balls", "strikes", "strikePercentage", "hitBatsmen", "balks",
        "wildPitches", "totalBases", "groundOutsToAirouts", "rbi", "winPercentage",
        "pitchesPerInning", "gamesFinished", "strikeoutWalkRatio",
        "strikeoutsPer9Inn", "walksPer9Inn", "hitsPer9Inn", "runsScoredPer9",
        "homeRunsPer9", "inheritedRunners", "inheritedRunnersScored",
        "catchersInterference", "sacBunts", "sacFlies",
    },
}

LOWER_IS_BETTER = {
    "pitching": {
        "era", "whip", "avg", "obp", "slg", "ops", "pitchesPerInning",
        "walksPer9Inn", "hitsPer9Inn", "runsScoredPer9", "homeRunsPer9",
    }
}

LABELS = {
    "avg": "Batting Average",
    "obp": "On-Base Percentage",
    "slg": "Slugging Percentage",
    "ops": "OPS",
    "era": "ERA",
    "whip": "WHIP",
    "rbi": "RBI",
    "babip": "BABIP",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _font(size: int, bold: bool = False):
    candidates = [
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"
        if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for candidate in candidates:
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    return ImageFont.load_default()


def display_label(stat_name: str) -> str:
    if stat_name in LABELS:
        return LABELS[stat_name]
    return re.sub(r"(?<!^)(?=[A-Z])", " ", stat_name).replace("Per9 Inn", " / 9").title()


def numeric_value(stat_name: str, value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if stat_name == "inningsPitched" and isinstance(value, str):
        try:
            whole, partial = (value.split(".", 1) + ["0"])[:2]
            outs = int(whole) * 3 + int(partial)
            return float(outs)
        except (TypeError, ValueError):
            return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _eligible(split: dict, group: str, stat_name: str) -> bool:
    stats = split.get("stat", {})
    if group == "hitting":
        return numeric_value("plateAppearances", stats.get("plateAppearances")) not in (None, 0)
    if numeric_value("gamesPitched", stats.get("gamesPitched")) in (None, 0):
        return False
    if stat_name in LOWER_IS_BETTER.get("pitching", set()):
        return (numeric_value("outsPitched", stats.get("outsPitched")) or 0) > 0
    return True


def _stat_order(splits: Iterable[dict]) -> list[str]:
    ordered = []
    seen = set()
    for split in splits:
        for key in split.get("stat", {}):
            if key not in seen:
                seen.add(key)
                ordered.append(key)
    return ordered


def build_group_leaders(group: str, splits: list[dict], leader_limit: int = 3) -> dict:
    """Enumerate every numeric stat and preserve ties at the display cutoff."""
    leaders = []
    unclassified = []
    for stat_name in _stat_order(splits):
        known = stat_name in KNOWN_STATS.get(group, set())
        if not known:
            unclassified.append(stat_name)
        candidates = []
        for split in splits:
            if not _eligible(split, group, stat_name):
                continue
            raw_value = split.get("stat", {}).get(stat_name)
            value = numeric_value(stat_name, raw_value)
            if value is None:
                continue
            player = split.get("player", {})
            team = split.get("team", {})
            candidates.append(
                {
                    "player_id": player.get("id"),
                    "player": player.get("fullName") or "Unknown Player",
                    "team_id": team.get("id"),
                    "team": team.get("abbreviation") or team.get("name") or "UNK",
                    "value": value,
                    "display_value": str(raw_value),
                }
            )
        if not candidates:
            leaders.append(
                {
                    "stat": stat_name,
                    "label": display_label(stat_name),
                    "direction": "max",
                    "policy": "explicit" if known else "dynamic_default_max",
                    "status": "no_numeric_values",
                    "eligible_players": 0,
                    "cutoff_value": None,
                    "leaders": [],
                }
            )
            continue

        direction = "min" if stat_name in LOWER_IS_BETTER.get(group, set()) else "max"
        candidates.sort(key=lambda row: row["value"], reverse=direction == "max")
        cutoff_index = min(leader_limit, len(candidates)) - 1
        cutoff = candidates[cutoff_index]["value"]
        selected = [
            row for row in candidates
            if row["value"] >= cutoff if direction == "max"
        ] if direction == "max" else [row for row in candidates if row["value"] <= cutoff]
        leaders.append(
            {
                "stat": stat_name,
                "label": display_label(stat_name),
                "direction": direction,
                "policy": "explicit" if known else "dynamic_default_max",
                "status": "available",
                "eligible_players": len(candidates),
                "cutoff_value": cutoff,
                "leaders": selected,
            }
        )

    return {
        "group": group,
        "splits": len(splits),
        "stat_count": len(leaders),
        "available_stat_count": sum(row["status"] == "available" for row in leaders),
        "unclassified_stats": sorted(set(unclassified)),
        "stats": leaders,
    }


def fetch_group(group: str, date_str: str, session=requests) -> tuple[dict, dict]:
    params = {
        "stats": "byDateRange",
        "group": group,
        "startDate": date_str,
        "endDate": date_str,
        "sportIds": 1,
        "hydrate": "person,team",
        "limit": 1000,
    }
    started = datetime.now(timezone.utc)
    response = session.get(API_ROOT, params=params, headers={"User-Agent": USER_AGENT}, timeout=45)
    latency_ms = round((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    response.raise_for_status()
    payload = response.json()
    raw_bytes = response.content
    receipt = {
        "group": group,
        "url": response.url,
        "http_status": response.status_code,
        "content_type": response.headers.get("content-type", ""),
        "latency_ms": latency_ms,
        "raw_bytes": len(raw_bytes),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "json_parse_ok": True,
    }
    return payload, receipt


def _splits(payload: dict) -> list[dict]:
    output = []
    for stat_group in payload.get("stats", []):
        output.extend(stat_group.get("splits", []))
    return output


def render_group_graphic(group_manifest: dict, date_str: str, output: Path) -> Path:
    stats = group_manifest["stats"]
    rows = max(1, (len(stats) + CARD_COLUMNS - 1) // CARD_COLUMNS)
    height = 250 + rows * CARD_HEIGHT + 70
    canvas = Image.new("RGB", (CANVAS_WIDTH, height), "#020617")
    draw = ImageDraw.Draw(canvas)
    title_font = _font(48, bold=True)
    subtitle_font = _font(22)
    card_title_font = _font(19, bold=True)
    value_font = _font(28, bold=True)
    leader_font = _font(16)
    muted_font = _font(14)

    def ellipsize(text: str, max_width: int) -> str:
        if draw.textbbox((0, 0), text, font=leader_font)[2] <= max_width:
            return text
        shortened = text
        while shortened and draw.textbbox((0, 0), shortened + "…", font=leader_font)[2] > max_width:
            shortened = shortened[:-1]
        return shortened.rstrip() + "…"

    group_label = "HITTING" if group_manifest["group"] == "hitting" else "PITCHING"
    draw.text((54, 42), f"MLB DAILY {group_label} LEADERS", font=title_font, fill="#F8FAFC")
    draw.text(
        (56, 108),
        f"{date_str}  |  every numeric MLB Stats API field  |  ties preserved",
        font=subtitle_font, fill="#94A3B8",
    )
    draw.text(
        (56, 151),
        f"{group_manifest['splits']} player lines  •  {group_manifest['stat_count']} stats",
        font=subtitle_font, fill="#38BDF8",
    )

    if not stats:
        draw.text(
            (CANVAS_WIDTH // 2, 285),
            "NO NUMERIC MLB STATS RETURNED FOR THIS DATE",
            font=_font(30, bold=True), fill="#94A3B8", anchor="mm",
        )

    card_width = (CANVAS_WIDTH - 108 - (CARD_COLUMNS - 1) * 20) // CARD_COLUMNS
    for index, stat in enumerate(stats):
        row, column = divmod(index, CARD_COLUMNS)
        x = 54 + column * (card_width + 20)
        y = 215 + row * CARD_HEIGHT
        draw.rounded_rectangle(
            (x, y, x + card_width, y + CARD_HEIGHT - 12),
            radius=16, fill="#0F172A", outline="#1E3A5F", width=2,
        )
        direction = "LOW" if stat["direction"] == "min" else "HIGH"
        draw.text((x + 18, y + 13), stat["label"][:34], font=card_title_font, fill="#E2E8F0")
        draw.text((x + card_width - 18, y + 16), direction, font=muted_font,
                  fill="#FBBF24", anchor="ra")
        leaders = stat["leaders"]
        display_value = leaders[0]["display_value"] if leaders else "N/A"
        draw.text((x + 18, y + 45), display_value, font=value_font, fill="#22D3EE")
        shown = leaders[:2]
        leader_text = "  •  ".join(f"{row['player']} ({row['team']})" for row in shown)
        extra = len(leaders) - len(shown)
        if not leaders:
            leader_text = "No numeric value returned"
        draw.text((x + 110, y + 56), ellipsize(leader_text, card_width - 145),
                  font=leader_font, fill="#CBD5E1")
        draw.text((x + 18, y + 84), f"eligible: {stat['eligible_players']}",
                  font=muted_font, fill="#64748B")
        if extra > 0:
            draw.text((x + card_width - 18, y + 84), f"+{extra} tied",
                      font=muted_font, fill="#94A3B8", anchor="ra")

    footer_y = height - 48
    draw.text((54, footer_y), f"ABET • manifest contract v{VERSION}",
              font=muted_font, fill="#64748B")
    draw.text((CANVAS_WIDTH - 54, footer_y), f"Generated {_utc_now()}",
              font=muted_font, fill="#64748B", anchor="ra")
    output.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output, format="PNG", optimize=True)
    return output


def post_graphics(manifest: dict, graphics: list[Path], webhook: str) -> bool:
    if not webhook:
        return False
    # discord.com dies on the TLS handshake inside the HF Space; the legacy
    # alias works. Normalise here so the fix survives a secret rotation.
    webhook = webhook.replace("https://discord.com/", "https://discordapp.com/", 1)
    webhook = webhook.replace("https://www.discord.com/", "https://discordapp.com/", 1)
    content = (
        f"**MLB Daily Leaders — {manifest['date']}**\n"
        f"Hitting: {manifest['groups']['hitting']['stat_count']} stats • "
        f"Pitching: {manifest['groups']['pitching']['stat_count']} stats\n"
        "HIGH/LOW shows the ranking direction; ties are preserved in the manifest."
    )
    handles = [path.open("rb") for path in graphics]
    try:
        files = {
            f"file{index}": (path.name, handle, "image/png")
            for index, (path, handle) in enumerate(zip(graphics, handles))
        }
        response = requests.post(
            webhook, data={"content": content}, files=files, timeout=45,
            headers={"User-Agent": USER_AGENT},
        )
        return response.status_code in (200, 204)
    finally:
        for handle in handles:
            handle.close()


def run_daily(date_str: str, output_root: Path, post: bool = False) -> dict:
    date.fromisoformat(date_str)
    run_dir = output_root / date_str
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "contract_version": VERSION,
        "generated_at": _utc_now(),
        "date": date_str,
        "status": "pass",
        "source_receipts": {},
        "groups": {},
        "graphics": [],
        "post_attempted": bool(post),
        "post_ok": False,
    }
    graphics = []
    for group in GROUPS:
        payload, source_receipt = fetch_group(group, date_str)
        raw_path = run_dir / f"raw_{group}.json"
        raw_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        source_receipt["artifact"] = raw_path.name
        source_receipt["artifact_sha256"] = hashlib.sha256(raw_path.read_bytes()).hexdigest()
        group_manifest = build_group_leaders(group, _splits(payload))
        manifest["source_receipts"][group] = source_receipt
        manifest["groups"][group] = group_manifest
        graphic = render_group_graphic(
            group_manifest, date_str, run_dir / f"mlb_daily_{group}_leaders.png"
        )
        graphics.append(graphic)
        manifest["graphics"].append(graphic.name)

    if not any(group["stat_count"] for group in manifest["groups"].values()):
        manifest["status"] = "no_data"
    manifest_path = run_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    if post:
        webhook = os.environ.get("DISCORD_WEBHOOK_MLB_DAILY_LEADERS") or os.environ.get(
            "DISCORD_WEBHOOK_MLB_SCHEDULE", ""
        )
        manifest["post_ok"] = post_graphics(manifest, graphics, webhook)
        unclassified = sorted({
            stat for group in manifest["groups"].values()
            for stat in group["unclassified_stats"]
        })
        if unclassified:
            try:
                from event_logger import send_discord_system_alert

                send_discord_system_alert(
                    "New MLB daily stat fields discovered",
                    "The daily-leaders manifest preserved fields that are not yet in the explicit policy registry.",
                    color=0xF59E0B,
                    fields=[{"name": "Fields", "value": "\n".join(unclassified)[:1000]}],
                    footer=f"Daily leaders contract v{VERSION} • {date_str}",
                )
            except Exception:
                pass
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", default=date.today().isoformat())
    parser.add_argument(
        "--output-root",
        default=str(Path(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
                    / "data" / "runtime" / "mlb" / "daily_leaders"),
    )
    parser.add_argument("--post", action="store_true", help="Post only after artifacts are written")
    args = parser.parse_args()
    manifest = run_daily(args.date, Path(args.output_root), post=args.post)
    print(json.dumps({
        "status": manifest["status"], "date": manifest["date"],
        "hitting_stats": manifest["groups"]["hitting"]["stat_count"],
        "pitching_stats": manifest["groups"]["pitching"]["stat_count"],
        "post_ok": manifest["post_ok"],
    }))
    return 0 if manifest["status"] in ("pass", "no_data") else 1


if __name__ == "__main__":
    raise SystemExit(main())

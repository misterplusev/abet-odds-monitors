#!/usr/bin/env python3
"""
discord_post_logger.py — Captures all Discord posts + images to disk.

Every monitor calls log_post() after a successful Discord webhook post.
For graphic/chart posts, call save_image() to persist the PNG.
The launcher serves these via /api/posts and /api/images for dashboard widgets.

Storage:
  data/logs/discord_posts.jsonl  (one JSON object per line)
  data/images/{source}/           (saved PNGs, max 30 per source)

Retention: auto-trims to last 500 posts, 30 images per source
"""

import json
import os
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, List

# ── Paths ────────────────────────────────────────────────────────────────────

BASE_DIR = Path(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
POSTS_FILE = BASE_DIR / "data" / "logs" / "discord_posts.jsonl"
IMAGES_DIR = BASE_DIR / "data" / "images"
MAX_POSTS = 500  # Keep last N posts to prevent file growth
# Keep last N images per source directory (odds generates ~50/cycle).
# 2026-11-18: raised 150 -> 200. The NFL leader sweep publishes 164 team + 178 player
# posters, so a 150 cap silently dropped 14 team and 28 player charts from /api/images
# even on a fully successful run. 200 covers the largest scope with headroom; only NFL
# sources ever reach it, so the disk cost stays bounded (~0.55 GB at ~1.6 MB/poster).
MAX_IMAGES_PER_SOURCE = 200

_lock = threading.Lock()


def save_image(source: str, src_path: str, label: str = "") -> Optional[str]:
    """
    Copy an image to persistent storage. Returns the relative URL path
    that can be used with /api/images/{path}, or None on failure.

    Args:
        source:   Monitor name (e.g. "schedule", "lineups", "pitchers", "umpires", "odds")
        src_path: Absolute path to the source PNG file
        label:    Optional label for the filename (e.g. "NYY_vs_BOS")

    Returns:
        Relative image path like "schedule/20260317_143022_schedule.png"
    """
    try:
        src = Path(src_path)
        if not src.exists():
            return None

        img_dir = IMAGES_DIR / source
        img_dir.mkdir(parents=True, exist_ok=True)

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_label = label.replace(" ", "_").replace("/", "_")[:40] if label else source
        dest_name = f"{ts}_{safe_label}{src.suffix}"
        dest = img_dir / dest_name

        shutil.copy2(str(src), str(dest))

        # Cleanup: keep only last MAX_IMAGES_PER_SOURCE images
        _trim_images(img_dir)

        # Return relative path for URL construction
        return f"{source}/{dest_name}"
    except Exception as e:
        print(f"[POST_LOG] Image save error: {e}", flush=True)
        return None


def _trim_images(img_dir: Path):
    """Keep only the most recent MAX_IMAGES_PER_SOURCE images in a directory."""
    try:
        files = sorted(img_dir.glob("*.png"), key=lambda f: f.stat().st_mtime)
        if len(files) > MAX_IMAGES_PER_SOURCE:
            for f in files[:-MAX_IMAGES_PER_SOURCE]:
                f.unlink(missing_ok=True)
    except Exception:
        pass


def list_images(source: Optional[str] = None, limit: int = 50) -> List[dict]:
    """
    List saved images, newest first.

    Returns list of {path, source, filename, size, timestamp}
    """
    results = []
    try:
        if source:
            dirs = [IMAGES_DIR / source]
        else:
            dirs = [d for d in IMAGES_DIR.iterdir() if d.is_dir()] if IMAGES_DIR.exists() else []

        all_files = []
        for d in dirs:
            if not d.exists():
                continue
            src_name = d.name
            for f in d.glob("*.png"):
                all_files.append((f, src_name))

        # Sort by modification time, newest first
        all_files.sort(key=lambda x: x[0].stat().st_mtime, reverse=True)

        for f, src_name in all_files[:limit]:
            results.append({
                "path": f"{src_name}/{f.name}",
                "source": src_name,
                "filename": f.name,
                "size": f.stat().st_size,
                "timestamp": datetime.fromtimestamp(
                    f.stat().st_mtime, tz=timezone.utc
                ).isoformat(),
            })
    except Exception as e:
        print(f"[POST_LOG] list_images error: {e}", flush=True)
    return results


def log_post(
    source: str,
    channel: str,
    post_type: str = "text_embed",
    title: Optional[str] = None,
    description: Optional[str] = None,
    color: Optional[int] = None,
    fields: Optional[list] = None,
    footer: Optional[str] = None,
    content: Optional[str] = None,
    has_image: bool = False,
    image_name: Optional[str] = None,
    image_url: Optional[str] = None,
) -> bool:
    """
    Log a Discord post to the JSONL file.

    Args:
        source:      Monitor name (e.g. "schedule_monitor", "lineup_monitor")
        channel:     Discord channel (e.g. "#mlb-schedule", "#starting-lineups")
        post_type:   "text_embed", "graphic", "chart", "alert"
        title:       Embed title
        description: Embed description text
        color:       Embed color as integer (e.g. 0x1E90FF)
        fields:      Embed fields list [{name, value, inline}, ...]
        footer:      Embed footer text
        content:     Non-embed content text (message above image/embed)
        has_image:   Whether an image was attached
        image_name:  Filename of attached image
        image_url:   Relative path to saved image (from save_image())
    """
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "channel": channel,
        "post_type": post_type,
    }

    # Only include non-None fields to keep entries compact
    if title:
        entry["title"] = title
    if description:
        entry["description"] = description
    if color is not None:
        entry["color"] = color
    if fields:
        entry["fields"] = fields
    if footer:
        entry["footer"] = footer
    if content:
        entry["content"] = content
    if has_image:
        entry["has_image"] = True
    if image_name:
        entry["image_name"] = image_name
    if image_url:
        entry["image_url"] = image_url

    try:
        with _lock:
            POSTS_FILE.parent.mkdir(parents=True, exist_ok=True)

            # Append the new entry
            with open(POSTS_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")

            # Periodic trim: check file size, trim if too large
            _maybe_trim()

        return True
    except Exception as e:
        print(f"[POST_LOG] Error: {e}", flush=True)
        return False


def _maybe_trim():
    """Trim file to last MAX_POSTS entries if it's gotten too large."""
    try:
        if not POSTS_FILE.exists():
            return
        # Only trim if file > 200KB (roughly 400+ posts)
        if POSTS_FILE.stat().st_size < 200_000:
            return

        lines = POSTS_FILE.read_text(encoding="utf-8").strip().split("\n")
        if len(lines) > MAX_POSTS:
            trimmed = lines[-MAX_POSTS:]
            POSTS_FILE.write_text("\n".join(trimmed) + "\n", encoding="utf-8")
    except Exception:
        pass  # Never crash the monitor for a trim failure


def read_posts(
    limit: int = 50,
    source: Optional[str] = None,
    channel: Optional[str] = None,
    post_type: Optional[str] = None,
) -> List[dict]:
    """
    Read recent posts from the JSONL file (newest first).

    Args:
        limit:     Max posts to return
        source:    Filter by source (e.g. "schedule_monitor")
        channel:   Filter by channel (e.g. "#starting-lineups")
        post_type: Filter by type (e.g. "graphic", "text_embed")
    """
    if not POSTS_FILE.exists():
        return []

    try:
        lines = POSTS_FILE.read_text(encoding="utf-8").strip().split("\n")
        posts = []
        # Read from end (newest) to start
        for line in reversed(lines):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue

            # Apply filters
            if source and entry.get("source") != source:
                continue
            if channel and entry.get("channel") != channel:
                continue
            if post_type and entry.get("post_type") != post_type:
                continue

            posts.append(entry)
            if len(posts) >= limit:
                break

        return posts
    except Exception as e:
        print(f"[POST_LOG] Read error: {e}", flush=True)
        return []

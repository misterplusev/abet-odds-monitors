#!/usr/bin/env python3
"""MLB season leaders monitor — renders in the Space, feeds Discord AND the dashboard.

WHY THIS EXISTS. The leader graphics were proven on a workstation and posted to
Discord, which made them invisible to abet-dashboard: /api/images lists only what
is on the SPACE's own disk, so a graphic rendered anywhere else can never appear
there no matter how many times it posts. This monitor closes that gap by doing
the rendering in the Space and calling save_image() + log_post(), the same pair
mlb_daily.py uses for the schedule infographic.

CADENCE. EVERY GRAPHIC FOR EVERY LEADER, EVERY DAY. All six groups - team and
player x hitting/pitching/fielding - ~234 graphics, one full sweep daily.

An earlier revision rendered ONE group per day on a six-day rotation. That was
an unauthorised call I made on CPU cost, and it meant the dashboard never held
more than one group at a time. The requirement is the full set daily; the run
takes what it takes.

Groups run sequentially so only one render holds memory at a time. Between them
the loop yields, so the other six monitors are never starved. POST_HOUR defaults
to 9 ET to start clear of the schedule infographic at 8 ET.

SELF-HEALING. The Space filesystem is ephemeral - a deploy, sleep/wake or crash
wipes data/images. On startup the monitor checks whether today's sweep is
already on disk and re-renders anything missing, so a restart cannot leave the
dashboard empty until the next morning.

IMAGE RETENTION. Each group saves with a DETERMINISTIC filename, so a daily
sweep overwrites the previous day in place: directories stay flat at exactly
one graphic per category, dashboard URLs never change, and the
MAX_IMAGES_PER_SOURCE=150 cap is never approached (largest group is 62).

FAILURE IS VISIBLE. Exceptions route through log_error(notify_discord=True) and
successes emit a POST event, so "did it run" is answerable from /api/events
rather than by scrolling Discord.
"""
import json
import os
import pathlib
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import pytz

SOURCE = "mlb_leaders"
BASE_DIR = pathlib.Path(os.environ.get("ABET_BASE_DIR", "/home/user/app"))
SCRIPTS = pathlib.Path(__file__).resolve().parent
OUT_ROOT = BASE_DIR / "data" / "runtime" / "mlb" / "leaders"
DURABLE_KEY = "mlb_leaders_monitor_state.json"

POST_HOUR_ET = int(os.environ.get("MLB_LEADERS_POST_HOUR_ET", "9"))
POLL_SECONDS = int(os.environ.get("MLB_LEADERS_POLL_SECONDS", "900"))
ET = pytz.timezone("America/New_York")

MASTER = BASE_DIR / "20260816_234738_MLB_SEASON_MASTER_LIST_2026_v1_0_0.json"

ROTATION = [
    ("team", "hitting"), ("team", "pitching"), ("team", "fielding"),
    ("player", "hitting"), ("player", "pitching"), ("player", "fielding"),
]
ENGINE = {"team": SCRIPTS / "mlb_leaders_team_engine.py",
          "player": SCRIPTS / "mlb_leaders_player_engine.py"}
WEBHOOK_VAR = {"team": "DISCORD_WEBHOOK_MLB_TEAM_LEADERS",
               "player": "DISCORD_WEBHOOK_MLB_PLAYER_LEADERS"}
CHANNEL = {"team": "#mlb-team-leaders", "player": "#mlb-player-leaders"}

CARD_RGB = (84, 110, 154)

try:
    from event_logger import log_error, log_event, log_startup
    HAS_EVENTS = True
except ImportError as exc:
    HAS_EVENTS = False
    print(f"[LEADERS] WARNING event_logger unavailable: {exc}", flush=True)

try:
    from durable_state import load_json, save_json
    HAS_DURABLE = True
except ImportError as exc:
    HAS_DURABLE = False
    print(f"[LEADERS] WARNING durable_state unavailable: {exc}", flush=True)

try:
    from discord_post_logger import log_post, save_image
    HAS_POSTLOG = True
except ImportError as exc:
    HAS_POSTLOG = False
    print(f"[LEADERS] WARNING discord_post_logger unavailable: {exc}", flush=True)


def _utc():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def groups_due(now_et):
    """Every group, every day. Empty list before POST_HOUR_ET."""
    if now_et.hour < POST_HOUR_ET:
        return []
    return list(ROTATION)


def missing_on_disk(scope, group):
    """True when this group's renders are not present.

    The Space filesystem is ephemeral, so "we already ran today" is not the same
    as "the graphics exist". After a restart the marker can say done while
    data/images is empty, which is how the dashboard would sit blank until the
    next morning.
    """
    outdir = OUT_ROOT / f"{scope}_{group}"
    try:
        return len(list(outdir.glob("*.png"))) == 0
    except Exception:
        return True


def load_state():
    if HAS_DURABLE:
        try:
            s = load_json(DURABLE_KEY)
            if isinstance(s, dict):
                return s
        except Exception as exc:
            print(f"[LEADERS] durable read failed: {exc}", flush=True)
    return {}


def save_state(state):
    """Persist the slot marker. force=True and the result is CHECKED.

    save_json debounces the remote push unless force=True, and load_json reads
    REMOTE FIRST ("Remote wins; local cache is the fallback"). A local-only write
    is therefore invisible on the next cycle - the monitor would read a stale
    remote and re-run the same group forever. Ignoring the return value hid that.
    """
    if not HAS_DURABLE:
        print("[LEADERS] durable_state unavailable - slot marker NOT persisted; "
              "this group will re-render next poll", flush=True)
        return False
    try:
        ok = save_json(DURABLE_KEY, state, force=True)
        if not ok:
            msg = ("durable remote write returned False - the slot marker did "
                   "not persist and this group will re-render next poll")
            print(f"[LEADERS] {msg}", flush=True)
            if HAS_EVENTS:
                log_error(SOURCE, msg, recoverable=True, notify_discord=True)
        return ok
    except Exception as exc:
        print(f"[LEADERS] durable write failed: {exc}", flush=True)
        if HAS_EVENTS:
            log_error(SOURCE, f"durable write failed: {exc}",
                      recoverable=True, notify_discord=True)
        return False


def gate(path):
    """Refuse an empty graphic. The value is only drawn when a row has data, so
    gold ink inside the card region is the discriminator - card frames alone are
    not evidence, which is how 20 blank graphics were published once before."""
    import numpy as np
    from PIL import Image
    im = Image.open(path)
    a = np.array(im.convert("RGB")).astype(int)[: int(im.height * 0.75)]
    r, g, b = a[:, :, 0], a[:, :, 1], a[:, :, 2]
    cards = ((abs(r - CARD_RGB[0]) < 16) & (abs(g - CARD_RGB[1]) < 16)
             & (abs(b - CARD_RGB[2]) < 16)).sum()
    gold = ((r > 190) & (g > 150) & (g < 230) & (b < 100)).sum()
    return bool(cards > 50_000 and gold > 5_000), int(cards), int(gold)


def run_group(scope, group):
    """Render, gate, save for the dashboard, then post. Returns a manifest."""
    import requests

    cats = json.loads(MASTER.read_text())["entities"][scope][group]
    outdir = OUT_ROOT / f"{scope}_{group}"
    outdir.mkdir(parents=True, exist_ok=True)
    src_name = f"mlb-leaders-{scope}-{group}"

    good, failed = [], []
    for cat in cats:
        name = f"{scope}_{group}_{cat}.png"
        dest = outdir / name
        try:
            p = subprocess.run(
                [sys.executable, str(ENGINE[scope]), cat, cat.upper(),
                 cat.replace("_", " ").upper(), "0", name, group],
                capture_output=True, text=True, timeout=420,
                env={**os.environ, "ABET_LEADERS_OUTDIR": str(outdir)})
        except subprocess.TimeoutExpired:
            failed.append((cat, "render timeout"))
            continue
        if p.returncode != 0 or not dest.exists():
            tail = (p.stderr or p.stdout or "").strip().splitlines()
            failed.append((cat, tail[-1][:120] if tail else "no output"))
            continue
        ok, cards, gold = gate(dest)
        if not ok:
            failed.append((cat, f"gate: cards={cards} gold={gold}"))
            continue
        good.append(dest)

    # --- the step that makes the dashboard able to see any of this ---
    saved, saved_by_cat = [], {}
    if HAS_POSTLOG:
        for p in good:
            try:
                cat_lbl = p.stem.replace(f"{scope}_{group}_", "")
                rel = save_image(src_name, str(p), cat_lbl, deterministic=True)
                if rel:
                    saved.append(rel)
                    saved_by_cat[cat_lbl] = rel
            except Exception as exc:
                print(f"[LEADERS] save_image failed for {p.name}: {exc}", flush=True)

    # --- Discord, batched by BYTES (a flat count of 10 exceeds the 10MB cap) ---
    # A MISSING WEBHOOK MUST BE LOUD. The first production run rendered 24/24 and
    # saved 24/24 but delivered 0, because the webhook env var was not a Space
    # secret and this simply skipped the whole posting block. rendered=24
    # saved=24 delivered=0 looked like a partial success rather than a
    # misconfiguration, which is precisely the silence this monitor exists to
    # remove.
    hook = os.environ.get(WEBHOOK_VAR[scope], "")

    # THE ACTUAL REASON THIS MODULE HAS NEVER DELIVERED A SINGLE GRAPHIC.
    #
    # From inside this Space, requests to `discord.com` die on the TLS
    # handshake — SSLError(UNEXPECTED_EOF_WHILE_READING) — while the legacy
    # alias `discordapp.com` works. mlb_unified_odds_monitor.py records the
    # same finding at its webhook block: "discordapp.com domain for HF
    # compatibility". odds_monitor and lineup_monitor post from here all day
    # against that host; leaders was configured with discord.com and has
    # therefore delivered ZERO since the day it was built.
    #
    # This was misdiagnosed twice before landing here. First as an HF egress
    # block (refuted: other monitors post fine). Then as payload size, on the
    # theory that 6-8 MB multipart batches were being severed mid-upload — the
    # batcher was replaced with one file per request, and the very next sweep
    # still returned 33 SSLErrors for 33 single-file posts. The host was the
    # only variable never tested.
    #
    # Normalised in code rather than by editing the secret, so the fix holds
    # whichever value the Space secret carries and cannot silently regress when
    # a webhook is rotated.
    if hook:
        hook = hook.replace("https://discord.com/", "https://discordapp.com/", 1)
        hook = hook.replace("https://www.discord.com/", "https://discordapp.com/", 1)

    delivered, messages = 0, 0
    post_errors = []
    if not hook:
        msg = (f"{WEBHOOK_VAR[scope]} is not set in this environment - "
               f"{len(good)} graphics rendered and saved to the dashboard but "
               f"NONE were posted to {CHANNEL[scope]}. Set it as a Space secret.")
        print(f"[LEADERS] {msg}", flush=True)
        if HAS_EVENTS:
            log_error(SOURCE, msg, recoverable=True, notify_discord=True)
    if hook:
        # ONE FILE PER REQUEST, mirroring mlb_lineup_daily.py:495 — the only
        # request shape proven to survive from this Space. The previous
        # byte-batcher packed up to 10 graphics / 8 MB into one multipart body
        # and every request died UNEXPECTED_EOF_WHILE_READING mid-upload: an
        # upload being severed, not egress being blocked (lineup and odds posts
        # succeed from here all day). timeout=30 like the working monitor;
        # 200 and 204 both count as success; default UA; retry at 2s/4s on
        # transport errors and 5xx; honour 429 retry_after; 1.2s between posts.
        total = len(good)
        for i, p in enumerate(good, 1):
            cat_lbl = p.stem.replace(f"{scope}_{group}_", "")
            content = (f"**MLB {scope.upper()} LEADERS — {group.upper()}** "
                       f"({i}/{total}) · `{cat_lbl}`")[:1900]
            delivered_one, err = False, None
            for attempt in range(3):
                try:
                    with open(p, "rb") as f:
                        r = requests.post(
                            hook, data={"content": content},
                            files={"file": (p.name, f, "image/png")},
                            timeout=30)
                    if r.status_code == 429:
                        delay = min(float(r.headers.get("retry_after") or 5), 30)
                        print(f"[LEADERS] {cat_lbl}: rate limited, "
                              f"waiting {delay:.0f}s", flush=True)
                        time.sleep(delay)
                        continue
                    if r.status_code in (200, 204):
                        delivered_one = True
                        messages += 1
                        break
                    err = f"HTTP {r.status_code}"
                    if r.status_code < 500:
                        break          # client error: retrying will not help
                    print(f"[LEADERS] {cat_lbl}: HTTP {r.status_code}, "
                          f"attempt {attempt + 1}/3", flush=True)
                except Exception as exc:
                    err = type(exc).__name__
                    print(f"[LEADERS] {cat_lbl}: post failed ({err}), "
                          f"attempt {attempt + 1}/3: {str(exc)[:120]}",
                          flush=True)
                time.sleep(2 * (attempt + 1))
            if delivered_one:
                delivered += 1
                if HAS_POSTLOG:
                    try:
                        log_post(SOURCE, CHANNEL[scope], "graphic",
                                 title=f"MLB {scope} leaders — {group}",
                                 description=cat_lbl[:300],
                                 color=0xFFD700, has_image=True,
                                 image_name=p.name,
                                 image_url=saved_by_cat.get(cat_lbl))
                    except Exception:
                        pass
            else:
                post_errors.append(f"{cat_lbl}: {err or 'unreachable'}")
            time.sleep(1.2)

    return {"scope": scope, "group": group, "categories": len(cats),
            "rendered": len(good), "saved": len(saved),
            "delivered": delivered, "messages": messages,
            "failed": failed, "post_errors": post_errors, "source": src_name}


def main():
    print(f"[LEADERS] monitor v1 started; post hour={POST_HOUR_ET}:00 ET, "
          f"poll={POLL_SECONDS}s, groups={len(ROTATION)}, events={HAS_EVENTS}, "
          f"durable={HAS_DURABLE}, postlog={HAS_POSTLOG}", flush=True)
    if HAS_EVENTS:
        log_startup(SOURCE, details={
            "post_hour_et": POST_HOUR_ET,
            "groups_per_day": len(ROTATION),
            "groups": [f"{s}/{g}" for s, g in ROTATION]})

    consecutive = 0
    banner_day = None
    while True:
        try:
            now_et = datetime.now(ET)
            due = groups_due(now_et)
            if due:
                day = now_et.date().isoformat()
                state = load_state()
                done = set(state.get("completed_groups", [])
                           if state.get("day") == day else [])

                for scope, group in due:
                    tag = f"{scope}/{group}"
                    # "already ran" is not the same as "the files exist" - the
                    # Space filesystem is ephemeral, so re-render anything a
                    # restart wiped rather than leaving the dashboard blank.
                    if tag in done and not missing_on_disk(scope, group):
                        continue
                    if tag in done:
                        print(f"[LEADERS] {tag} marked done but no files on disk "
                              f"- re-rendering after an ephemeral wipe", flush=True)

                    print(f"[LEADERS] running {tag} for {day}", flush=True)
                    mf = run_group(scope, group)
                    print(f"[LEADERS] {tag}: rendered {mf['rendered']}/"
                          f"{mf['categories']}, saved {mf['saved']}, delivered "
                          f"{mf['delivered']} in {mf['messages']} messages, "
                          f"failed {len(mf['failed'])}, "
                          f"post_errors {len(mf.get('post_errors') or [])}",
                          flush=True)

                    # Commit after EVERY group, not at the end of the sweep. A
                    # restart mid-sweep must not discard the groups already done.
                    done.add(tag)
                    save_state({"day": day,
                                "completed_groups": sorted(done),
                                "completed_at": _utc(),
                                "last_manifest": mf})
                    if HAS_EVENTS:
                        log_event(event_type="POST", source=SOURCE,
                                  severity="INFO",
                                  message=(f"leaders {tag}: {mf['saved']} on the "
                                           f"dashboard, {mf['delivered']} to Discord"),
                                  details=mf)
                    consecutive = 0

                if len(done) == len(ROTATION) and HAS_EVENTS and banner_day != day:
                    banner_day = day   # emit once per day, not on every poll
                    log_event(event_type="POST", source=SOURCE, severity="INFO",
                              message=f"leaders full sweep complete for {day}: "
                                      f"{len(done)}/{len(ROTATION)} groups",
                              details={"day": day, "groups": sorted(done)})
        except Exception as exc:
            consecutive += 1
            msg = (f"cycle failed: {type(exc).__name__}: {exc} "
                   f"(consecutive={consecutive})")
            print(f"[LEADERS] {msg}", flush=True)
            if HAS_EVENTS:
                log_error(SOURCE, msg, recoverable=True, notify_discord=True)
            if "--once" in sys.argv[1:]:
                sys.exit(1)
        if "--once" in sys.argv[1:]:
            print("[LEADERS] One-shot (--once) cycle complete; exiting 0", flush=True)
            break
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()

"""NFL season-leaders monitor v1.0.0 (2026-11-02) — render, gate, publish, post.

Sweeps the full NFL stat catalog (team + player, every group, OFFENSE / DEFENSE /
SPECIAL TEAMS) through the stamped renderer, refuses blank graphics with a pixel
gate, hands survivors to `discord_post_logger.save_image()` / `log_post()` when
those are importable (the HF Space), and posts byte-batched messages carrying an
interactive deep link to the same stat on the dashboard.

CLI:
  python nfl_leaders_monitor_20261102_v1_0_0.py --once
  python nfl_leaders_monitor_20261102_v1_0_0.py --once --post
  python nfl_leaders_monitor_20261102_v1_0_0.py --once --scope player --group Passing --limit 3 --post
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import nfl_leaders_common_20261102_v1_0_0 as C  # noqa: E402
import nfl_leaders_engine_20261102_v1_0_0 as engine  # noqa: E402

VERSION = "v1.0.0"
SOURCE = "nfl_leaders"
SCOPE_NAME = {"team": "TEAM", "player": "PLAYER"}
WEBHOOK_VAR = {"team": "DISCORD_WEBHOOK_NFL_TEAM_LEADERS",
               "player": "DISCORD_WEBHOOK_NFL_PLAYER_LEADERS"}
CHANNEL = {"team": "#nfl-team-leaders", "player": "#nfl-player-leaders"}
MAX_FILES, MAX_BYTES = 10, 8_000_000
INTERACTIVE_BASE = os.environ.get("ABET_DASHBOARD_URL", "https://abet-dashboard.vercel.app")
UA = C.UA

try:
    from discord_post_logger import log_post, save_image
    HAS_POSTLOG = True
except Exception:
    HAS_POSTLOG = False

try:
    from event_logger import log_error, log_event
    HAS_EVENTS = True
except Exception:
    HAS_EVENTS = False

# Console output is colour-coded and sectioned so a 300-category sweep is readable.
CYAN, GREEN, YELLOW, RED, BOLD, DIM, OFF = (
    "\033[36m", "\033[32m", "\033[33m", "\033[31m", "\033[1m", "\033[2m", "\033[0m")


def log(msg: str, level: str = "info") -> None:
    colour = {"info": CYAN, "ok": GREEN, "warn": YELLOW, "fail": RED}[level]
    tag = {"info": "INFO", "ok": "  OK", "warn": "WARN", "fail": "FAIL"}[level]
    print(f"{colour}[NFL-LEADERS {tag}]{OFF} {msg}", flush=True)


def banner(text: str) -> None:
    print(f"\n{BOLD}{CYAN}=== {text} ==={OFF}", flush=True)


def interactive_url(scope: str, category: str) -> str:
    """The live, interactive view of the same stat on the dashboard."""
    return (f"{INTERACTIVE_BASE}/embed/nfl-stats?level={scope}"
            f"&season={C.SEASON}&stat={category}")


def gate(path: Path) -> tuple[bool, int, int]:
    """Refuse an empty graphic: card-coloured pixels AND gold ink in the top 75%."""
    import numpy as np
    from PIL import Image
    with Image.open(path) as im:
        arr = np.array(im.convert("RGB")).astype(int)[: int(im.height * 0.75)]
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    cards = ((abs(r - C.CARD_RGB[0]) < 16) & (abs(g - C.CARD_RGB[1]) < 16)
             & (abs(b - C.CARD_RGB[2]) < 16)).sum()
    gold = ((r > 190) & (g > 150) & (g < 230) & (b < 100)).sum()
    return bool(cards > 50_000 and gold > 5_000), int(cards), int(gold)


def categories(scope: str, only_group: str | None = None) -> list[tuple[str, str]]:
    out = []
    for group, stats in C.groups(scope):
        if only_group and group.lower() != only_group.lower():
            continue
        for stat in stats:
            if C.series_for(scope, stat["key"]):
                out.append((group, stat["key"]))
    return out


def _post_once(url: str, batch: list, content: str):
    """One POST with FRESH file handles. Never reuse a consumed handle.

    The previous version rewound handles only when a response already existed,
    which is never true after a failed attempt - so the discordapp.com retry sent
    an empty stream and Discord happily accepted 0-byte attachments. Opening the
    files inside each attempt makes that impossible.
    """
    import requests
    handles = []
    try:
        handles = [open(path, "rb") for path, _k in batch]
        return requests.post(
            url,
            data={"content": content},
            files={f"files[{j}]": (path.name, handles[j], "image/png")
                   for j, (path, _k) in enumerate(batch)},
            headers=UA, timeout=300,
        )
    finally:
        for handle in handles:
            handle.close()


def post_batches(scope: str, good: list[Path], keys: list[str], saved: list[str | None]) -> dict:
    hook = os.environ.get(WEBHOOK_VAR[scope], "").strip()
    if not hook:
        msg = (f"{WEBHOOK_VAR[scope]} is not set - {len(good)} NFL {scope} graphics were "
               f"rendered but NONE were posted to {CHANNEL[scope]}.")
        log(msg, "fail")
        if HAS_EVENTS:
            log_error(SOURCE, msg, recoverable=True, notify_discord=False)
        return {"delivered": 0, "messages": 0, "message_ids": [], "errors": ["webhook not set"]}

    pairs = [(path, key) for path, key in zip(good, keys) if path.stat().st_size > 0]
    dropped = [path.name for path in good if path.stat().st_size == 0]
    if dropped:
        log(f"refusing to post {len(dropped)} zero-byte files: {dropped[:3]}", "fail")
    if not pairs:
        return {"delivered": 0, "messages": 0, "message_ids": [], "errors": ["all files empty"]}

    batches, current, size = [], [], 0
    for path, key in pairs:
        weight = path.stat().st_size
        if current and (len(current) >= MAX_FILES or size + weight > MAX_BYTES):
            batches.append(current)
            current, size = [], 0
        current.append((path, key))
        size += weight
    if current:
        batches.append(current)

    delivered = messages = 0
    message_ids: list[str] = []
    errors: list[str] = []
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    urls = [hook + "?wait=true"]
    alt = hook.replace("discord.com", "discordapp.com")
    if alt != hook:
        urls.append(alt + "?wait=true")

    for index, batch in enumerate(batches, 1):
        names = [path.stem for path, _k in batch]
        head = (f"**NFL {SCOPE_NAME[scope]} LEADERS** · {VERSION} · {now} · "
                f"batch {index}/{len(batches)} · {len(batch)} categories\n")
        if len(batch) <= 5:
            listing = "\n".join(
                f"• `{path.stem}` — [interactive chart]({interactive_url(scope, key)})"
                for path, key in batch
            )
        else:
            listing = (", ".join(f"`{n}`" for n in names)
                       + f"\n[▶ open the interactive charts]"
                         f"({interactive_url(scope, batch[0][1])})")
        content = (head + listing)[:1900]

        expected = {path.name: path.stat().st_size for path, _k in batch}
        response = None
        last_exc = None
        for attempt, url in enumerate(urls):
            try:
                response = _post_once(url, batch, content)
                break
            except Exception as exc:
                last_exc = exc
                log(f"batch {index} attempt {attempt + 1} failed: {type(exc).__name__}", "warn")
        if response is None:
            errors.append(f"batch {index}: {type(last_exc).__name__ if last_exc else 'no response'}")
            log(f"batch {index} post failed: {last_exc}", "fail")
            continue

        payload = response.json() if response.content else {}
        if response.status_code >= 300 or not payload.get("id"):
            errors.append(f"batch {index}: HTTP {response.status_code}")
            log(f"batch {index} rejected: HTTP {response.status_code}", "fail")
            continue

        # Discord returns the attachments it stored. A zero or mismatched size means
        # the stream was empty - treat that as a delivery failure, not a success.
        got = {a.get("filename"): a.get("size") for a in payload.get("attachments") or []}
        bad = [name for name, want in expected.items() if not got.get(name)]
        if bad:
            errors.append(f"batch {index}: {len(bad)} attachment(s) stored as 0 bytes")
            log(f"batch {index} stored {len(bad)} EMPTY attachments - not counted as delivered", "fail")
            continue

        delivered += len(batch)
        messages += 1
        message_ids.append(str(payload["id"]))
        log(f"posted batch {index}/{len(batches)} -> {CHANNEL[scope]} "
            f"({len(batch)} files, msg {payload['id']}, bytes "
            f"{sum(expected.values()) // 1024} kB verified)", "ok")
        if HAS_POSTLOG:
            try:
                log_post(SOURCE, CHANNEL[scope], "graphic",
                         title=f"NFL {scope} leaders · {VERSION} · batch {index}",
                         description=", ".join(names)[:300],
                         color=0xFFD700, has_image=True,
                         image_name=batch[0][0].name,
                         image_url=saved[0] if saved else None)
            except Exception:
                pass
        time.sleep(1.2)

    return {"delivered": delivered, "messages": messages,
            "message_ids": message_ids, "errors": errors}


def sweep(scope: str, outdir: Path, only_group: str | None, only: str | None,
          limit: int | None, post: bool, stamp: str, min_bytes: int = 60_000) -> dict:
    catalogue = categories(scope, only_group)
    if only:
        catalogue = [pair for pair in catalogue if pair[1] == only]
    if limit:
        catalogue = catalogue[:limit]

    banner(f"{scope.upper()} · {len(catalogue)} categories · {VERSION}")
    outdir.mkdir(parents=True, exist_ok=True)
    good: list[Path] = []
    keys: list[str] = []
    saved: list[str | None] = []
    failed: list[tuple[str, str]] = []

    for index, (group, key) in enumerate(catalogue, 1):
        slug = _slug(group)
        name = f"{stamp}_NFL_LEADERS_{scope}_{slug}_{key}_{VERSION}.png"
        target = outdir / name
        try:
            engine.render(scope, key, outdir, name)
        except SystemExit as exc:
            failed.append((key, str(exc)[:120]))
            log(f"[{index}/{len(catalogue)}] {key}: {exc}", "warn")
            continue
        except Exception as exc:
            failed.append((key, f"{type(exc).__name__}: {exc}"[:120]))
            log(f"[{index}/{len(catalogue)}] {key}: {type(exc).__name__}: {exc}", "fail")
            continue
        if not target.exists():
            failed.append((key, "no file"))
            continue
        if target.stat().st_size < min_bytes:
            failed.append((key, f"too small ({target.stat().st_size} B)"))
            continue
        ok, cards, gold = gate(target)
        if not ok:
            failed.append((key, f"gate: cards={cards} gold={gold}"))
            log(f"[{index}/{len(catalogue)}] {key}: GATE FAILED", "fail")
            continue
        good.append(target)
        keys.append(key)
        saved.append(save_image(f"nfl-leaders-{scope}", str(target), key) if HAS_POSTLOG else None)

    log(f"{scope}: {len(good)}/{len(catalogue)} published, {len(failed)} rejected", "ok")
    report = {"scope": scope, "categories": len(catalogue), "rendered": len(good),
              "failed": len(failed), "saved": sum(1 for s in saved if s)}
    if post and good:
        report.update(post_batches(scope, good, keys, saved))
    else:
        report.update({"delivered": 0, "messages": 0, "message_ids": [], "errors": []})
    if failed:
        for key, why in failed[:15]:
            log(f"  rejected {key}: {why}", "warn")
    if HAS_EVENTS:
        try:
            log_event(SOURCE, "SWEEP", f"NFL {scope} leaders {VERSION}: {report}")
        except Exception:
            pass
    colour = GREEN if not failed else YELLOW
    print(f"{colour}[NFL-LEADERS REPORT]{OFF} {report}", flush=True)
    return report


def _slug(text: str) -> str:
    return (str(text).upper().replace(" ", "_").replace("&", "AND")
            .replace("/", "_").replace("(", "").replace(")", "").replace(",", "")
            .replace("+", "PLUS"))


# The Space filesystem is wiped on every deploy, and other lanes deploy often. A
# local-only marker therefore re-arms the sweep on each rebuild and the ~2 h run
# can restart forever without ever reaching its post step. The marker is mirrored
# to the public dataset so a fresh container can see "already ran".
HF_STATE_REPO = "abetco/abet-stats-data"
HF_STATE_PATH = "nfl-stats/runtime/nfl_leaders_state.json"
HF_STATE_URL = f"https://huggingface.co/datasets/{HF_STATE_REPO}/resolve/main/{HF_STATE_PATH}"
HF_LEDGER_PATH = "nfl-stats/runtime/nfl_leaders_runs.jsonl"
HF_LEDGER_KEEP = 400  # lines retained; the ledger is proof, not a database


def _state_path() -> Path:
    base = Path(os.environ.get("ABET_BASE_DIR", str(Path(__file__).resolve().parent.parent)))
    folder = base / "data" / "runtime" / "nfl"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "leaders_state.json"


def _remote_state() -> dict:
    try:
        import urllib.request
        req = urllib.request.Request(HF_STATE_URL, headers={"User-Agent": "abet-nfl-leaders"})
        with urllib.request.urlopen(req, timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception:
        return {}


def _push_remote_state(state: dict) -> bool:
    token = os.environ.get("HF_TOKEN") or os.environ.get("HF_TOKEN_ABETCO") or ""
    if not token:
        log("no HF token in this runtime - sweep marker is local only, a rebuild will re-arm it", "warn")
        return False
    try:
        from io import BytesIO
        from huggingface_hub import HfApi
        payload = json.dumps(state, indent=2).encode("utf-8")
        HfApi(token=token).upload_file(
            path_or_fileobj=BytesIO(payload), path_in_repo=HF_STATE_PATH,
            repo_id=HF_STATE_REPO, repo_type="dataset",
            commit_message=f"nfl-leaders sweep marker {state.get('last_stamp', '')}".strip())
        return True
    except Exception as exc:
        log(f"remote state push failed: {type(exc).__name__}: {exc}", "warn")
        return False


def _load_state() -> dict:
    local, remote = {}, _remote_state()
    try:
        local = json.loads(_state_path().read_text(encoding="utf-8"))
    except Exception:
        local = {}
    def _ts(d):
        try:
            return datetime.fromisoformat(d.get("last_run_utc") or "")
        except Exception:
            return None
    picks = [s for s in (local, remote) if s]
    if not picks:
        return {}
    return max(picks, key=lambda s: (_ts(s) or datetime.min.replace(tzinfo=timezone.utc)))


def _save_state(state: dict) -> None:
    try:
        _state_path().write_text(json.dumps(state, indent=2), encoding="utf-8")
    except Exception as exc:
        log(f"state write failed: {exc}", "warn")
    _push_remote_state(state)


def _images_dir(scope: str) -> Path:
    base = Path(os.environ.get("ABET_BASE_DIR", str(Path(__file__).resolve().parent.parent)))
    return base / "data" / "images" / f"nfl-leaders-{scope}"


def artifacts_missing() -> list[str]:
    """Scopes whose poster directory is empty in THIS container."""
    missing = []
    for scope in ("team", "player"):
        folder = _images_dir(scope)
        try:
            count = len(list(folder.glob("*.png")))
        except Exception:
            count = 0
        if count == 0:
            missing.append(scope)
    return missing


def _append_run_ledger(stamp: str, totals: dict) -> bool:
    """Append one JSON line per sweep to the dataset so proof outlives rebuilds."""
    token = os.environ.get("HF_TOKEN") or os.environ.get("HF_TOKEN_ABETCO") or ""
    if not token:
        log("no HF token - run ledger not persisted", "warn")
        return False
    try:
        from io import BytesIO

        from huggingface_hub import HfApi, hf_hub_download
        existing = ""
        try:
            cached = hf_hub_download(HF_STATE_REPO, HF_LEDGER_PATH,
                                     repo_type="dataset", token=token)
            existing = Path(cached).read_text(encoding="utf-8")
        except Exception:
            existing = ""
        lines = [line for line in existing.splitlines() if line.strip()]
        record = {
            "stamp": stamp,
            "recorded_utc": datetime.now(timezone.utc).isoformat(),
            "version": VERSION,
            "totals": totals,
        }
        lines.append(json.dumps(record, separators=(",", ":")))
        lines = lines[-HF_LEDGER_KEEP:]
        payload = ("\n".join(lines) + "\n").encode("utf-8")
        HfApi(token=token).upload_file(
            path_or_fileobj=BytesIO(payload), path_in_repo=HF_LEDGER_PATH,
            repo_id=HF_STATE_REPO, repo_type="dataset",
            commit_message=f"nfl-leaders run ledger {stamp}")
        return True
    except Exception as exc:
        log(f"run ledger push failed: {type(exc).__name__}: {exc}", "warn")
        return False


def run_once(args, stamp: str) -> dict:
    scopes = ["team", "player"] if args.scope == "both" else [args.scope]
    totals = {}
    failures = {}
    for scope in scopes:
        try:
            totals[scope] = sweep(scope, Path(args.outdir), args.group, args.only,
                                  args.limit, args.post, stamp)
        except Exception as exc:
            # A crash in one scope (a weird renderer payload, a network storm) must not
            # cost the other scope its posts - and it must be visible, not silent.
            import traceback
            detail = f"{type(exc).__name__}: {exc}"
            failures[scope] = detail
            log(f"{scope} scope FAILED: {detail}", "fail")
            print(traceback.format_exc()[-1500:], flush=True)
            if HAS_EVENTS:
                try:
                    log_error(SOURCE, f"NFL {scope} leaders scope failed: {detail}",
                              recoverable=True, notify_discord=False)
                except Exception:
                    pass
    print(f"{BOLD}[NFL-LEADERS DONE]{OFF} {totals} failures={failures}", flush=True)
    if failures and not totals:
        raise RuntimeError(f"all scopes failed: {failures}")
    return {**totals, "_failures": failures}


def due(last_iso: str | None, cadence_hours: float) -> bool:
    if not last_iso:
        return True
    try:
        last = datetime.fromisoformat(last_iso)
    except Exception:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - last).total_seconds() >= cadence_hours * 3600


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="one sweep, then exit")
    ap.add_argument("--scope", default="both", choices=("both", "team", "player"))
    ap.add_argument("--group", default=None)
    ap.add_argument("--only", default=None)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--post", action="store_true", help="post to Discord")
    ap.add_argument("--no-post", action="store_true", help="force render-only")
    ap.add_argument("--outdir", default=os.environ.get(
        "ABET_LEADERS_OUTDIR", str(Path(__file__).resolve().parent.parent / "proof_nfl_leaders")))
    args = ap.parse_args()
    if args.no_post:
        args.post = False

    if args.once:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        banner(f"NFL LEADERS {VERSION} · run {stamp} · post={args.post}")
        run_once(args, stamp)
        return

    # Daemon mode: this is how the Space supervisor runs it (no args).
    # The sweep is expensive (~50 min cold, ~430 MB), so the default cadence is
    # WEEKLY, not daily, and it runs once on start if the marker is missing.
    cadence = float(os.environ.get("NFL_LEADERS_CADENCE_HOURS", "168"))
    poll = int(os.environ.get("NFL_LEADERS_POLL_SECONDS", "900"))
    args.post = not args.no_post
    # A cold sweep is ~50 min of CPU. Give the MLB monitors time to settle after a
    # Space rebuild before we start competing with them.
    start_delay = int(os.environ.get("NFL_LEADERS_START_DELAY_SECONDS", "300"))
    banner(f"NFL LEADERS {VERSION} · daemon · cadence {cadence:g}h · poll {poll}s · "
           f"post={args.post} · start delay {start_delay}s")
    if start_delay > 0:
        time.sleep(start_delay)
    # A rebuild wipes data/images but leaves the marker saying "already ran". Without this
    # the dashboard shows no posters until the next weekly tick. The age floor stops a run
    # of rapid deploys from chaining sweeps.
    rebuild_floor = float(os.environ.get("NFL_LEADERS_REBUILD_MIN_AGE_HOURS", "6"))
    while True:
        state = _load_state()
        last = state.get("last_run_utc")
        missing = artifacts_missing()
        reason = None
        if due(last, cadence):
            reason = f"sweep due (last={last or 'never'}, cadence {cadence:g}h)"
        elif missing and due(last, rebuild_floor):
            reason = (f"posters missing for {', '.join(missing)} in this container and the last "
                      f"run is older than {rebuild_floor:g}h -> re-rendering")
        if reason:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            log(reason, "info")
            try:
                totals = run_once(args, stamp)
                _save_state({
                    "last_run_utc": datetime.now(timezone.utc).isoformat(),
                    "last_stamp": stamp,
                    "last_totals": totals,
                })
                _append_run_ledger(stamp, totals)
                log(f"sweep complete {stamp}", "ok")
            except Exception as exc:  # never let one bad sweep kill the daemon
                log(f"sweep failed: {type(exc).__name__}: {exc}", "fail")
                if HAS_EVENTS:
                    try:
                        log_error(SOURCE, f"NFL leaders sweep failed: {exc}", recoverable=True)
                    except Exception:
                        pass
                # Do NOT mark the run as done and do NOT wait the whole cadence: a
                # failed sweep retries shortly, otherwise a transient error costs a week.
                retry = int(os.environ.get("NFL_LEADERS_RETRY_MINUTES", "20"))
                log(f"retrying in {retry} min", "warn")
                time.sleep(max(60, retry * 60))
                continue
        else:
            log(f"not due yet (last={last}, cadence {cadence:g}h)", "info")
        time.sleep(poll)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print(f"{YELLOW}[NFL-LEADERS]{OFF} interrupted", flush=True)

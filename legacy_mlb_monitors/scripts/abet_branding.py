"""Shared Discord provenance branding for every odds monitor.

Every monitor configures this module once with its SCRIPT_NAME and LOG_DIR.
All four sports then sign their Discord posts the same way:

- visible author:  "<SCRIPT_NAME> [<SOURCE_ID>]"
- visible footer:  "<SCRIPT_NAME> [<SOURCE_ID>@<host>#<sha>]"
- covert marker:   zero-width ZWSP/ZWJ bits between ZWNJ sentinels
- JSONL receipt:   one row per successful post, under LOG_DIR/post_receipts.jsonl

SOURCE_ID comes from the environment (required in deployments; missing -> "unknown").
SOURCE_SHA is SOURCE_SHA env or the short git HEAD of the scripts checkout.
"""
import json
import os
import socket
import subprocess
from datetime import datetime, timezone
from pathlib import Path

SOURCE_ID = os.environ.get("SOURCE_ID", "").strip() or "unknown"
SOURCE_HOST = socket.gethostname()
SOURCE_SHA = os.environ.get("SOURCE_SHA", "").strip() or "nogit"
SIGNATURE = f"{SOURCE_ID}@{SOURCE_HOST}#{SOURCE_SHA}"

_ZWNJ = "\u200c"
_ZWSP = "\u200b"
_ZWJ = "\u200d"

_script_name = ""
_log_dir = None


def _git_sha7(scripts_dir: Path) -> str:
    """Short HEAD sha when running from a checkout; 'nogit' otherwise."""
    try:
        r = subprocess.run(["git", "rev-parse", "--short=7", "HEAD"],
                           cwd=str(scripts_dir), capture_output=True, text=True,
                           timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return "nogit"


def configure(script_name: str, log_dir, scripts_dir) -> None:
    """Bind this monitor's name/log directory and finish the signature."""
    global _script_name, _log_dir, SOURCE_SHA, SIGNATURE
    _script_name = script_name
    _log_dir = Path(log_dir)
    if SOURCE_SHA == "nogit":
        SOURCE_SHA = _git_sha7(Path(scripts_dir))
    SIGNATURE = f"{SOURCE_ID}@{SOURCE_HOST}#{SOURCE_SHA}"


def covert_signature(venue: str) -> str:
    """Invisible venue fingerprint: ZWSP/ZWJ bits between ZWNJ sentinels."""
    bits = "".join(f"{b:08b}" for b in venue.encode("utf-8"))
    return _ZWNJ + "".join(_ZWSP if b == "0" else _ZWJ for b in bits) + _ZWNJ


def decode_covert_signature(text: str) -> str:
    """Recover the venue string from a covert_signature() marker."""
    bits = "".join("0" if ch == _ZWSP else "1" for ch in text
                   if ch in (_ZWSP, _ZWJ))
    try:
        return bytes(int(bits[i:i + 8], 2)
                     for i in range(0, len(bits) - len(bits) % 8, 8)
                     ).decode("utf-8")
    except Exception:
        return ""


def signed_footer() -> str:
    """Visible signature + covert fingerprint for embed footers."""
    return f"{_script_name} [{SIGNATURE}]" + covert_signature(SIGNATURE)


def signed_author() -> str:
    """Visible Discord author (webhook username override)."""
    return f"{_script_name} [{SOURCE_ID}]"


def _post_receipt(kind: str, channel: str, detail: str = "") -> None:
    """Append a JSONL receipt row for every successful post. Never raises."""
    try:
        p = Path(os.environ.get("POST_RECEIPT_LOG")
                 or (_log_dir / "post_receipts.jsonl"))
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": datetime.now(timezone.utc).isoformat(),
                "venue": SOURCE_ID, "host": SOURCE_HOST, "sha": SOURCE_SHA,
                "kind": kind, "channel": channel, "detail": detail,
            }) + "\n")
    except Exception:
        pass

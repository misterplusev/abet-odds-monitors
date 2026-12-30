"""Identity and image-integrity contract for MLB monitor graphics."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Callable, Iterable, Mapping

from PIL import Image


CONTRACT_VERSION = "1.0.0"
MIN_LOGO_DIMENSION = 32


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _average_hash(image: Image.Image) -> str:
    small = image.convert("L").resize((16, 16), Image.Resampling.LANCZOS)
    pixels = list(small.getdata())
    average = sum(pixels) / len(pixels)
    return "".join("1" if pixel > average else "0" for pixel in pixels)


def decode_logo_payload(
    payload: bytes,
    *,
    team_id: int,
    expected_abbr: str,
    source: str,
    source_url: str,
    identity_verified: bool,
    content_type: str = "",
) -> tuple[Image.Image | None, dict]:
    """Decode an image and return a machine-auditable asset receipt."""
    receipt = {
        "contract_version": CONTRACT_VERSION,
        "checked_at": _utc_now(),
        "team_id": int(team_id),
        "expected_abbr": expected_abbr,
        "source": source,
        "source_url": source_url,
        "content_type": content_type,
        "identity_verified": bool(identity_verified),
        "payload_bytes": len(payload),
        "payload_sha256": hashlib.sha256(payload).hexdigest(),
        "decode_ok": False,
        "status": "fail",
        "errors": [],
    }
    try:
        with Image.open(BytesIO(payload)) as decoded:
            decoded.load()
            image = decoded.convert("RGBA")
    except Exception as exc:
        receipt["errors"].append(f"decode_error:{type(exc).__name__}:{exc}")
        return None, receipt

    width, height = image.size
    receipt.update(
        {
            "decode_ok": True,
            "width": width,
            "height": height,
            "mode": image.mode,
            "pixel_sha256": hashlib.sha256(image.tobytes()).hexdigest(),
            "average_hash": _average_hash(image),
        }
    )
    if width < MIN_LOGO_DIMENSION or height < MIN_LOGO_DIMENSION:
        receipt["errors"].append(f"image_too_small:{width}x{height}")
    if image.getchannel("A").getbbox() is None:
        receipt["errors"].append("image_fully_transparent")
    if not identity_verified:
        receipt["errors"].append("identity_not_verified")

    receipt["status"] = "pass" if not receipt["errors"] else "fail"
    return image, receipt


def _team_value(game: Mapping, side: str, field: str, default=None):
    direct = game.get(f"{side}_{field}")
    if direct not in (None, "", 0):
        return direct
    team = game.get("teams", {}).get(side, {}).get("team", {})
    return team.get(field, default)


def validate_graphic_assets(
    games: Mapping | Iterable[Mapping],
    *,
    monitor: str,
    expected_abbrs: Mapping[int, str],
    receipt_getter: Callable[[int], Mapping],
) -> dict:
    """Validate both team identities and logo receipts for every graphic game."""
    game_list = [games] if isinstance(games, Mapping) else list(games or [])
    result = {
        "contract_version": CONTRACT_VERSION,
        "checked_at": _utc_now(),
        "monitor": monitor,
        "status": "fail",
        "games_checked": len(game_list),
        "teams_checked": 0,
        "checks": [],
        "errors": [],
    }
    if not game_list:
        result["errors"].append("no_game_identity_supplied")
        return result

    for game_index, game in enumerate(game_list):
        game_id = game.get("gamePk") or game.get("game_pk") or game.get("pk")
        for side in ("away", "home"):
            raw_team_id = _team_value(game, side, "team_id")
            if raw_team_id in (None, "", 0):
                raw_team_id = _team_value(game, side, "id")
            try:
                team_id = int(raw_team_id)
            except (TypeError, ValueError):
                team_id = 0

            expected_abbr = expected_abbrs.get(team_id, "")
            observed_abbr = str(_team_value(game, side, "abbr", "") or "").upper()
            observed_name = str(_team_value(game, side, "name", "") or "")
            check = {
                "game_index": game_index,
                "game_id": game_id,
                "side": side,
                "team_id": team_id,
                "expected_abbr": expected_abbr,
                "observed_abbr": observed_abbr,
                "observed_name": observed_name,
                "status": "fail",
                "errors": [],
            }
            result["teams_checked"] += 1
            if not team_id:
                check["errors"].append("missing_team_id")
            if not expected_abbr:
                check["errors"].append("unknown_team_id")
            if observed_abbr and expected_abbr and observed_abbr != expected_abbr.upper():
                check["errors"].append(
                    f"abbr_mismatch:observed={observed_abbr}:expected={expected_abbr.upper()}"
                )

            asset_receipt = dict(receipt_getter(team_id) or {}) if team_id else {}
            check["asset"] = asset_receipt
            if asset_receipt.get("team_id") != team_id:
                check["errors"].append("asset_team_id_mismatch")
            if asset_receipt.get("status") != "pass":
                check["errors"].append("asset_receipt_not_pass")

            check["status"] = "pass" if not check["errors"] else "fail"
            result["checks"].append(check)
            result["errors"].extend(
                f"game={game_id or game_index}:side={side}:{error}"
                for error in check["errors"]
            )

    result["status"] = "pass" if not result["errors"] else "fail"
    return result


def append_preflight_receipt(receipt: Mapping, path: str | Path) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(receipt), sort_keys=True) + "\n")

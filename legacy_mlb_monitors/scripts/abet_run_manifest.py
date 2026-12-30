"""Shared per-run posted-chart manifest for all odds monitors."""
import json
from datetime import datetime, timezone
from pathlib import Path


def write(log_dir, signature, script_version, ml, sp, to,
          games_n, records_n, elapsed_s, gate) -> None:
    """Per-run JSON manifest of exactly what this run published. Never raises."""
    try:
        man = {
            "ts_utc": datetime.now(timezone.utc).isoformat(),
            "source": signature, "script_version": script_version,
            "games": games_n, "records": records_n,
            "elapsed_seconds": round(float(elapsed_s), 1),
            "gate": gate if isinstance(gate, dict) else {"verdict": "SKIPPED"},
            "charts": {
                "moneyline": [p.name for p, _ in ml],
                "spreads": [p.name for p, _ in sp],
                "totals": [p.name for p, _ in to],
            },
            "total_charts": len(ml) + len(sp) + len(to),
        }
        p = Path(log_dir) / ("posted_manifest_"
                             + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S") + ".json")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(man, indent=2), encoding="utf-8")
        print(f"[manifest] wrote {p.name} ({man['total_charts']} charts)", flush=True)
    except Exception as e:
        print(f"[manifest] write failed: {e}", flush=True)

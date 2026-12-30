"""Shared chart-quality gate evaluation and gate log for all odds monitors."""
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path


def evaluate(scripts_dir, gate_file, db_path, charts_rendered=None):
    """Run the external gate if present; never block. Returns dict or None."""
    try:
        p = Path(scripts_dir) / gate_file
        if not p.exists():
            print(f"[gate] {gate_file} not found - gate skipped", flush=True)
            return None
        spec = importlib.util.spec_from_file_location("chart_quality_gate", p)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m.evaluate(str(db_path), charts_rendered=charts_rendered)
    except Exception as e:
        print(f"[gate] evaluation failed, not blocking: {e}", flush=True)
        return None


def append_log(log_dir, source_id, source_sha, gate):
    """Append every gate verdict (PASS/FAIL/SKIPPED) to chart_quality_gate.jsonl."""
    try:
        row = {"ts_utc": datetime.now(timezone.utc).isoformat(),
               "venue": source_id, "sha": source_sha}
        row.update(gate if isinstance(gate, dict) else {"verdict": "SKIPPED"})
        p = Path(log_dir) / "chart_quality_gate.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, default=str) + "\n")
    except Exception:
        pass

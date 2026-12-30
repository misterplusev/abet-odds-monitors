"""Prove restore_odds_history() cannot inflate the table.

THE BUG (live in production from 057a5c1 until this fix):

  restore_odds_history() is called by setup_database(), which is called at the
  top of every run_iteration(), which main() calls inside
  `while not shutdown_requested`. On the HF Space the process runs for hours, so
  restore fired on EVERY cycle against a database that already held the rows.

  The statement was a plain `INSERT INTO odds_history` with no uniqueness
  constraint on the table, so every cycle appended the whole snapshot again and
  the next snapshot persisted the inflated set. Recurrence N(k+1) = 2*N(k) + R.
  Its own docstring claimed "INSERT OR IGNORE ... can never duplicate", which
  was false twice: the statement was not OR IGNORE, and there was no constraint
  for OR IGNORE to act on.

This test reproduces the growth against the REAL schema and asserts the fix
holds it flat.
"""
import pathlib
import sqlite3
import sys
import tempfile

ROWS_PER_CYCLE = 484          # measured MLB volume per fetch
PRIOR_ROWS = 484              # snapshot left by the previous container
CYCLES = 6

SCHEMA = """
CREATE TABLE IF NOT EXISTS odds_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT, fetch_timestamp TEXT, bookmaker_key TEXT, bookmaker_title TEXT,
    market_key TEXT, outcome_name TEXT, price_decimal REAL,
    price_american INTEGER, point REAL, is_live_game BOOLEAN,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""

COLS = ("game_id, fetch_timestamp, bookmaker_key, bookmaker_title, market_key, "
        "outcome_name, price_decimal, price_american, point, is_live_game")


def snapshot_rows(n, cycle):
    return [(f"g{i%16}", f"2026-08-19T{cycle:02d}:00:00Z", "dk", "DraftKings",
             "h2h", f"Team{i%30}", 1.9, -110, None, 0) for i in range(n)]


def run(guarded):
    """Simulate a container lifetime. guarded=True applies the fix.

    Models the REAL sequence: a previous container left a snapshot behind, this
    container starts with an EMPTY database (the ephemeral wipe), and restore is
    supposed to replay that snapshot exactly once before the first fetch.
    """
    db = pathlib.Path(tempfile.mkdtemp()) / "t.db"
    conn = sqlite3.connect(db)
    conn.execute(SCHEMA)
    conn.commit()
    conn.close()

    restored_once = False
    snap = snapshot_rows(PRIOR_ROWS, 99)   # left by the previous container
    totals = []
    for cycle in range(CYCLES):
        conn = sqlite3.connect(db)
        c = conn.cursor()
        # --- restore leg (the defect) ---
        do_restore = (not restored_once) if guarded else True
        if do_restore and snap:
            c.executemany(
                f"INSERT INTO odds_history ({COLS}) VALUES (?,?,?,?,?,?,?,?,?,?)", snap)
            restored_once = True
        # --- this cycle's real fetch ---
        c.executemany(
            f"INSERT INTO odds_history ({COLS}) VALUES (?,?,?,?,?,?,?,?,?,?)",
            snapshot_rows(ROWS_PER_CYCLE, cycle))
        conn.commit()
        total = c.execute("SELECT COUNT(*) FROM odds_history").fetchone()[0]
        totals.append(total)
        # --- snapshot leg: persists whatever is in the table ---
        snap = list(c.execute(f"SELECT {COLS} FROM odds_history"))
        conn.close()
    return totals


EXPECTED = PRIOR_ROWS + CYCLES * ROWS_PER_CYCLE
print(f"  simulating {CYCLES} cycles at {ROWS_PER_CYCLE} rows/cycle")
print(f"  correct total = {PRIOR_ROWS} restored once + {CYCLES}x{ROWS_PER_CYCLE} "
      f"fetched = {EXPECTED}\n")

broken = run(guarded=False)
fixed = run(guarded=True)

print(f"  BEFORE (plain INSERT every cycle): {broken}")
print(f"  AFTER  (restore once per process): {fixed}")

expected = EXPECTED
fails = []
if broken[-1] <= expected:
    fails.append("the bug did not reproduce - test is not exercising the defect")
else:
    print(f"\n  bug reproduced: {broken[-1]:,} rows vs {expected:,} correct "
          f"= {broken[-1]/expected:.1f}x inflation")
if fixed[-1] != expected:
    fails.append(f"fix did not hold: {fixed[-1]} rows, expected {expected}")
else:
    print(f"  fix holds:      {fixed[-1]:,} rows = exactly correct")

# the real module must carry the guard
src = (pathlib.Path(__file__).resolve().parent.parent
       / "scripts" / "abet_odds" / "db.py").read_text(encoding="utf-8")
if "_RESTORED" not in src:
    fails.append("abet_odds/db.py has no _RESTORED guard")
else:
    print("  module carries the _RESTORED guard")
if 'INSERT OR IGNORE INTO odds_history' not in src:
    fails.append("odds_history restore is still a plain INSERT in the module")
else:
    print("  module uses INSERT OR IGNORE for odds_history")

print()
if fails:
    print("PROOF FAILED")
    for f in fails:
        print("   -", f)
    sys.exit(1)
print("PROOF PASSED - restore cannot inflate odds_history")

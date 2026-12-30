import sys
import os
import json

# Force the script to look in the right place
SCRIPT_DIR = r"E:\abet\mlb-monitors\scripts"
sys.path.append(SCRIPT_DIR)

# Credentials from environment
URL = os.environ.get("SUPABASE_URL", "https://kiujpszjsszqzinyxkoi.supabase.co")
KEY = os.environ.get("SUPABASE_KEY", "")

print("--- ABET PRODUCTION INFRASTRUCTURE AUDIT ---")

try:
    from supabase_client import SupabaseClient
    # PASSING KEY DIRECTLY TO PREVENT "NO KEY" ERROR
    db = SupabaseClient(url=URL, key=KEY)
    print("[OK] Supabase Client Imported.")
except ImportError:
    print("[FAIL] Could not find supabase_client.py.")
    sys.exit(1)

# 1. Test Connection
if db.test_connection():
    print("[OK] Connection to Cloud established.")
else:
    print("[FAIL] Supabase Connection Failed.")
    sys.exit(1)

# 2. Audit Logos
res = db._get("mlb_team_assets?select=team_id,team_abbr,logo_espn_base64&limit=1")
if res and len(res) > 0:
    print(f"[OK] Assets Table Found. (Team {res[0].get('team_id')})")
else:
    print("[FAIL] mlb_team_assets table is missing/empty.")

print("-" * 45)
print("AUDIT COMPLETE.")

import requests
import json

import os
_SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://kiujpszjsszqzinyxkoi.supabase.co")
URL = f"{_SUPABASE_URL}/rest/v1/mlb_team_assets"
KEY = os.environ.get("SUPABASE_KEY", "")

headers = {
    "apikey": KEY,
    "Authorization": f"Bearer {KEY}",
    "Content-Type": "application/json"
}

print("--- SUPABASE ASSET PROOF ---")
try:
    # Fetch all records, but only the IDs and lengths of the data
    params = {"select": "team_id,team_abbr,logo_espn_base64,logo_mlb_svg"}
    r = requests.get(URL, headers=headers, params=params)
    r.raise_for_status()
    data = r.json()
    
    print(f"{'TEAM':<5} | {'ABBR':<5} | {'PNG SIZE (Chars)':<18} | {'SVG SIZE (Chars)':<18}")
    print("-" * 60)
    
    for row in sorted(data, key=lambda x: x['team_id']):
        png_len = len(row.get('logo_espn_base64') or "")
        svg_len = len(row.get('logo_mlb_svg') or "")
        print(f"{row['team_id']:<5} | {row['team_abbr']:<5} | {png_len:<18,} | {svg_len:<18,}")

    print("-" * 60)
    print(f"[PROVED] Total Teams in DB: {len(data)}")

except Exception as e:
    print(f"ERROR: {e}")

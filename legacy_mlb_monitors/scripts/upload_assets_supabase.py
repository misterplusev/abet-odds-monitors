import requests
import os
import base64
import json

# Connection Details from environment
_SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://kiujpszjsszqzinyxkoi.supabase.co")
URL = f"{_SUPABASE_URL}/rest/v1/mlb_team_assets"
KEY = os.environ.get("SUPABASE_KEY", "")

headers = {
    "apikey": KEY,
    "Authorization": f"Bearer {KEY}",
    "Content-Type": "application/json",
    "Prefer": "resolution=merge-duplicates"
}

# Source Directory
local_dir = r"E:\abet\mlb-monitors\raw_dual_source_logos"

TEAMS = {
    108: "laa", 109: "ari", 110: "bal", 111: "bos", 112: "chc",
    113: "cin", 114: "cle", 115: "col", 116: "det", 117: "hou",
    118: "kc",  119: "lad", 120: "wsh", 121: "nym", 133: "oak",
    134: "pit", 135: "sd",  136: "sea", 137: "sf",  138: "stl",
    139: "tb",  140: "tex", 141: "tor", 142: "min", 143: "phi",
    144: "atl", 145: "cws", 146: "mia", 147: "nyy", 158: "mil"
}

print("--- UPLOADING ASSETS TO SUPABASE ---")

for tid, abbr in TEAMS.items():
    # Paths
    svg_path = os.path.join(local_dir, f"{tid}_mlb_raw.svg")
    png_path = os.path.join(local_dir, f"{tid}_espn_raw.png")
    
    data = {
        "team_id": tid,
        "team_abbr": abbr.upper()
    }
    
    # 1. Process SVG (As Text)
    if os.path.exists(svg_path):
        with open(svg_path, 'r', encoding='utf-8', errors='ignore') as f:
            data["logo_mlb_svg"] = f.read()
            
    # 2. Process PNG (As Base64)
    if os.path.exists(png_path):
        with open(png_path, 'rb') as f:
            b64_str = base64.b64encode(f.read()).decode('utf-8')
            data["logo_espn_base64"] = b64_str

    # 3. UPSERT to Supabase
    try:
        r = requests.post(URL, headers=headers, data=json.dumps(data))
        if r.status_code in [200, 201, 204]:
            print(f"  [OK] Team {tid} ({abbr.upper()}) uploaded.")
        else:
            print(f"  [FAIL] Team {tid}: {r.status_code} - {r.text}")
    except Exception as e:
        print(f"  [ERROR] Team {tid}: {e}")

print("\n[COMPLETE] All raw assets are now stored in Supabase.")

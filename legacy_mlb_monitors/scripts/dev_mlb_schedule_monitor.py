#!/usr/bin/env python3
import os, sys, json, time, ssl
import datetime as dt
from pathlib import Path
from typing import Optional
import urllib.request

# DEV IMPORT
sys.path.insert(0, str(Path(__file__).parent))
try:
    from dev_mlb_daily import generate_infographic, post_to_discord as post_graphic
    HAS_GRAPHIC = True
except ImportError as e:
    print(f"[DEV ERROR] dev_mlb_daily import failed: {e}")
    HAS_GRAPHIC = False

DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_MLB_SCHEDULE", "")

def api_get(url: str, timeout: int = 15) -> Optional[dict]:
    try:
        ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
        req = urllib.request.Request(url, headers={"User-Agent": "MLB-Monitor/3.0"})
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except: return None

def post_discord_embed(title: str, description: str, color: int):
    embed = {"title": title, "description": description, "color": color, "timestamp": dt.datetime.utcnow().isoformat()}
    try:
        data = json.dumps({"embeds": [embed]}).encode("utf-8")
        req = urllib.request.Request(DISCORD_WEBHOOK, data=data, headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp: return resp.status in (200, 204)
    except: return False

def main():
    print("--- DEV MLB SCHEDULE MONITOR STARTING ---")
    today = dt.datetime.now().strftime("%Y-%m-%d")
    
    # FORCE TEST RUN
    print(f"Generating graphic for {today}...")
    if HAS_GRAPHIC:
        img_path = generate_infographic(today)
        if img_path:
            print(f"Posting graphic: {img_path}")
            if post_graphic(img_path):
                print("SUCCESS: Graphic posted.")
                if os.path.exists(img_path): os.remove(img_path)
            else:
                print("ERROR: Discord post failed.")
    
    # Text backup
    sched = api_get(f"https://statsapi.mlb.com/api/v1/schedule?sportId=1&date={today}")
    if sched:
        games = []
        for d in sched.get("dates", []):
            for g in d.get("games", []):
                away = g.get("teams", {}).get("away", {}).get("team", {}).get("name")
                home = g.get("teams", {}).get("home", {}).get("team", {}).get("name")
                games.append(f"**{away}** @ **{home}**")
        if games:
            post_discord_embed("📅 Today's Matchups", "\n".join(games[:15]), 0x1E90FF)
            print("SUCCESS: Text summary posted.")

if __name__ == "__main__":
    main()

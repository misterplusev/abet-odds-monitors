import requests
import os
import base64
import json
from PIL import Image, ImageDraw, ImageFont
from io import BytesIO
from datetime import datetime
import sys

# --- CONFIG ---
import os as _os
_SUPABASE_URL = _os.environ.get("SUPABASE_URL", "https://kiujpszjsszqzinyxkoi.supabase.co")
URL = f"{_SUPABASE_URL}/rest/v1/mlb_team_assets"
KEY = _os.environ.get("SUPABASE_KEY", "")
headers = {"apikey": KEY, "Authorization": f"Bearer {KEY}"}

IS_WINDOWS = sys.platform == "win32"
FONT_DIR = "C:/Windows/Fonts/" if IS_WINDOWS else "/usr/share/fonts/truetype/liberation/"
F_BLACK = FONT_DIR + ("ariblk.ttf" if IS_WINDOWS else "LiberationSans-Bold.ttf")
F_BOLD = FONT_DIR + ("arialbd.ttf" if IS_WINDOWS else "LiberationSans-Bold.ttf")

MLB_LOGO_PATH = r"D:\exported_logos\MLB\league\MLB.png"
SCHEDULE_WEBHOOK = _os.environ.get("DISCORD_WEBHOOK_MLB_SCHEDULE", "")

TEAM_THEMES = {
    109: {"circle": "#E3D4AD", "abbr": "AZ"}, 144: {"circle": "#EAAA00", "abbr": "ATL"},
    110: {"circle": "#000000", "abbr": "BAL"}, 111: {"circle": "#0C2340", "abbr": "BOS"},
    112: {"circle": "#CC3433", "abbr": "CHC"}, 145: {"circle": "#27251f", "abbr": "CWS"}, 
    113: {"circle": "#FFFFFF", "abbr": "CIN"}, 114: {"circle": "#0C2340", "abbr": "CLE"},
    115: {"circle": "#333366", "abbr": "COL"}, 116: {"circle": "#FA4616", "abbr": "DET"},
    117: {"circle": "#F4911E", "abbr": "HOU"}, 118: {"circle": "#74B4E7", "abbr": "KC"},
    108: {"circle": "#003263", "abbr": "LAA"}, 119: {"circle": "#A5ACAF", "abbr": "LAD"},
    146: {"circle": "#EF3340", "abbr": "MIA"}, 158: {"circle": "#12284B", "abbr": "MIL"},
    142: {"circle": "#B9975B", "abbr": "MIN"}, 121: {"circle": "#002D72", "abbr": "NYM"},
    147: {"circle": "#FFFFFF", "abbr": "NYY"}, 133: {"circle": "#EFB21E", "abbr": "ATH"},
    143: {"circle": "#002D72", "abbr": "PHI"}, 134: {"circle": "#27251F", "abbr": "PIT"},
    135: {"circle": "#FFC425", "abbr": "SD"}, 137: {"circle": "#27251F", "abbr": "SF"},
    136: {"circle": "#005C5C", "abbr": "SEA"}, 138: {"circle": "#0A2351", "abbr": "STL"},
    139: {"circle": "#8FBCE6", "abbr": "TB"}, 140: {"circle": "#003278", "abbr": "TEX"},
    141: {"circle": "#134A8E", "abbr": "TOR"}, 120: {"circle": "#14225A", "abbr": "WSH"},
}

ESPN_ABBR = {
    108: "laa", 109: "ari", 110: "bal", 111: "bos", 112: "chc",
    113: "cin", 114: "cle", 115: "col", 116: "det", 117: "hou",
    118: "kc",  119: "lad", 120: "wsh", 121: "nym", 133: "oak",
    134: "pit", 135: "sd",  136: "sea", 137: "sf",  138: "stl",
    139: "tb",  140: "tex", 141: "tor", 142: "min", 143: "phi",
    144: "atl", 145: "cws", 146: "mia", 147: "nyy", 158: "mil",
}

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0"})

def hex_to_rgb(h):
    h = h.lstrip("#"); return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))

def get_supabase_logo(team_id):
    try:
        r = SESSION.get(f"{URL}?team_id=eq.{team_id}&select=logo_espn_base64", headers=headers, timeout=5)
        data = r.json()
        if data and data[0].get("logo_espn_base64"):
            return Image.open(BytesIO(base64.b64decode(data[0]["logo_espn_base64"]))).convert("RGBA")
    except: return None

def fetch_transparent_headshot(player_id, size=(200, 200)):
    url = f"https://img.mlbstatic.com/mlb-photos/image/upload/d_people:generic:headshot:silo:current.png/v1/people/{player_id}/headshot/silo/current"
    try:
        r = SESSION.get(url, timeout=5); img = Image.open(BytesIO(r.content)).convert("RGBA")
        return img.resize(size, Image.LANCZOS)
    except: return None

def paste_c(canvas, img, cx, cy):
    if img: canvas.alpha_composite(img, (int(cx - img.width//2), int(cy - img.height//2)))

def mkfont(path, size):
    try: return ImageFont.truetype(path, size)
    except: return ImageFont.load_default()

def tw(draw, txt, f):
    bb = draw.textbbox((0, 0), txt, font=f); return bb[2] - bb[0]

def th(draw, txt, f):
    bb = draw.textbbox((0, 0), txt, font=f); return bb[3] - bb[1]

def fit_font(draw, txt, fpath, start, maxw):
    sz = start
    while sz >= 10:
        f = mkfont(fpath, sz); 
        if tw(draw, txt, f) <= maxw: return f
        sz -= 1
    return mkfont(fpath, 10)

def draw_header(canvas, draw, W, date_str):
    formatted = datetime.strptime(date_str, "%Y-%m-%d").strftime("%A, %B %d, %Y").upper()
    f_title, f_date = mkfont(F_BLACK, 110), mkfont(F_BOLD, 36)
    
    # 1. 450px MLB LOGO (Starting at Y=10 for minimal top padding)
    logo_h = 450
    try:
        if os.path.exists(MLB_LOGO_PATH):
            mlb = Image.open(MLB_LOGO_PATH).convert("RGBA")
        else:
            r = SESSION.get("https://www.mlbstatic.com/team-logos/league/1.png", timeout=5)
            mlb = Image.open(BytesIO(r.content)).convert("RGBA")
        mlb = mlb.resize((int(logo_h * (mlb.width/mlb.height)), logo_h), Image.LANCZOS)
        canvas.alpha_composite(mlb, ((W - mlb.width)//2, 10))
    except: pass
    
    # 2. TEXT (Gap reduced: Sits slightly inside logo bounds to remove dead space)
    wD, wS = tw(draw, "DAILY ", f_title), tw(draw, "SCHEDULE", f_title)
    tx, ty = (W - (wD + wS)) // 2, 10 + logo_h - 40
    draw.text((tx, ty), "DAILY ", font=f_title, fill=(255,255,255), anchor="lt")
    draw.text((tx + wD, ty), "SCHEDULE", font=f_title, fill=(37, 99, 235), anchor="lt")
    
    # 3. DATE PILL (Close to text)
    pill_y = ty + 120; pill_w = tw(draw, formatted, f_date) + 100
    draw.rounded_rectangle([(W-pill_w)//2, pill_y, (W+pill_w)//2, pill_y+60], radius=30, fill=(37, 99, 235))
    draw.text((W//2, pill_y+30), formatted, font=f_date, fill=(255,255,255), anchor="mm")
    
    return pill_y + 100

def draw_game_card(canvas, draw, game, y, W):
    CARD_H, PAD = 300, 50; mid_y = y + CARD_H // 2; cx = W // 2
    cl = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(cl).rounded_rectangle([PAD, y, W - PAD, y + CARD_H], radius=30, fill=(13, 24, 41, 215), outline=(30, 58, 95, 170), width=3)
    canvas.alpha_composite(cl)
    draw = ImageDraw.Draw(canvas)

    CIRC_R, ICON_SZ, HEAD_SZ = 86, (120, 120), (200, 200)
    a_logo_x, a_head_x = PAD + 100, PAD + 310
    h_logo_x, h_head_x = W - PAD - 100, W - PAD - 310

    for side in ["away", "home"]:
        team = game["teams"][side]; tid = team["team"]["id"]
        theme = TEAM_THEMES.get(tid, {"circle": "#1e293b", "abbr": "???"})
        c_x = a_logo_x if side == "away" else h_logo_x
        draw.ellipse([c_x-CIRC_R, mid_y-CIRC_R, c_x+CIRC_R, mid_y+CIRC_R], fill=hex_to_rgb(theme["circle"]))
        logo = get_supabase_logo(tid)
        if logo: paste_c(canvas, logo.resize(ICON_SZ, Image.LANCZOS), c_x, mid_y)
        bx, by = c_x - 30, mid_y + CIRC_R + 5
        draw.rounded_rectangle([bx, by, bx + 60, by + 24], radius=3, fill=(255, 255, 255))
        draw.text((c_x, by + 12), theme.get("abbr", "???"), font=mkfont(F_BLACK, 15), fill=(10, 10, 10), anchor="mm")
        
        p_data = team.get("probablePitcher")
        if p_data:
            hx = a_head_x if side == "away" else h_head_x
            hs = fetch_transparent_headshot(p_data["id"], HEAD_SZ)
            if hs: paste_c(canvas, hs, hx, mid_y)
            parts = p_data["fullName"].split(); fn, ln = parts[0].upper(), parts[-1].upper()
            tx = hx + 110 if side == "away" else hx - 110
            anchor = "la" if side == "away" else "ra"
            draw.text((tx, mid_y-30), fn, font=mkfont(F_BOLD, 22), fill=(148, 163, 184), anchor=anchor)
            draw.text((tx, mid_y+2), ln, font=mkfont(F_BLACK, 32), fill=(255,255,255), anchor=anchor)

    draw.text((cx, mid_y - 65), "VS", font=mkfont(F_BLACK, 42), fill=(70, 90, 120, 255), anchor="mm")
    tl = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(tl).rounded_rectangle([cx-90, mid_y-10, cx+90, mid_y+65], radius=15, fill=(2, 6, 20, 255), outline=(30, 99, 235, 230), width=2)
    canvas.alpha_composite(tl)
    draw = ImageDraw.Draw(canvas); f_time_fit = fit_font(draw, "2:05 PM", F_BLACK, 36, 160)
    draw.text((cx, mid_y + 27), "2:05 PM", font=f_time_fit, fill=(255,255,255), anchor="mm")
    return draw

def generate_infographic(date_str=None, output="mlb_infographic.png"):
    if not date_str: date_str = datetime.now().strftime("%Y-%m-%d")
    data = requests.get(f"https://statsapi.mlb.com/api/v1/schedule?sportId=1&date={date_str}&hydrate=team,probablePitcher").json()
    if not data.get("dates"): return None
    games = data["dates"][0]["games"][:12]; W = 1600; H = max(650 + len(games) * 320 + 40, 1000)
    canvas = Image.new("RGBA", (W, H), (2, 6, 23, 255)); draw = ImageDraw.Draw(canvas)
    y = draw_header(canvas, draw, W, date_str)
    for g in games: draw = draw_game_card(canvas, draw, g, y, W); y += 320
    canvas.convert("RGB").save(output, quality=90, optimize=True); return output

def post_to_discord(path):
    try:
        with open(path, "rb") as f:
            r = requests.post(SCHEDULE_WEBHOOK, files={"file": ("mlb.png", f, "image/png")})
        return r.status_code in (200, 204)
    except: return False

def main():
    today = datetime.now().strftime("%Y-%m-%d")
    out = generate_infographic(today)
    if out: post_to_discord(out)

if __name__ == "__main__": main()

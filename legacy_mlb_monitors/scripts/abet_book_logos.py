"""Canonical sportsbook logo loader for chart headers.

The ONLY image source is https://sportsbook-master-list.vercel.app. A missing
or failed logo degrades to a text fallback in the header, never breaks a chart.
"""
import re
from io import BytesIO

import numpy as np
import requests
from PIL import Image

BASE = "https://sportsbook-master-list.vercel.app/logos/"

FILES = {
    "draftkings": "draftkings.png",
    "fanduel": "fanduel.png",
    "betmgm": "betmgm_com_uk.png",
    "pinnacle": "pinnacle_com.png",
    "novig": "novig_com.png",
    "kalshi": "kalshi_com_256.png",
    "polymarketus": "polymarket.png",
    "prophetx": "prophetx_co.png",
    "betopenly": "betopenly_com_fixed.png",
    "lowvig": "lowvig_ag.png",
}

_cache = {}
_session = requests.Session()
_session.headers.update({"User-Agent": "Mozilla/5.0 (compatible; ABETMonitor/1.0)"})


def _key(label: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(label).lower())


def get_book_logo(label: str, height: int = 20):
    """Return an RGBA ndarray scaled to `height`, or None. Never raises."""
    key = _key(label)
    if key in _cache:
        return _cache[key]
    fname = FILES.get(key)
    if not fname:
        _cache[key] = None
        return None
    try:
        r = _session.get(BASE + fname, timeout=8)
        if r.status_code != 200 or len(r.content) < 100:
            _cache[key] = None
            return None
        im = Image.open(BytesIO(r.content)).convert("RGBA")
        w = max(1, round(im.width * height / max(1, im.height)))
        _cache[key] = np.array(im.resize((w, height), Image.LANCZOS))
    except Exception:
        _cache[key] = None
    return _cache[key]

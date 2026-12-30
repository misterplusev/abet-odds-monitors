"""Proof that no credential can reach the public /api/events feed.

2026-08-19: a monitor logged an SSLError whose text carried a full Discord
webhook URL. /api/events is served publicly through abet-mlb-proxy, so that
credential was readable by anyone. Redaction now happens inside log_event -
the single write point - so every monitor is covered.

EVERY CREDENTIAL BELOW IS SYNTHETIC. The first version of this file used the
REAL tokens as fixtures and HuggingFace's pre-receive secret scanner rejected
the push - correctly. A test that guards against leaking secrets must not
itself contain one. The fixtures match the SHAPE of each credential, which is
all the redaction patterns key on.
"""
import importlib.util
import pathlib
import sys

SCRIPTS = pathlib.Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("el", SCRIPTS / "event_logger.py")
el = importlib.util.module_from_spec(spec)
spec.loader.exec_module(el)

# Synthetic values, shaped like the real thing. None of these are live.
FAKE_WEBHOOK_ID = "1234567890123456789"
FAKE_WEBHOOK_TOK = "AAAAbbbbCCCCddddEEEEffffGGGGhhhhIIIIjjjjKKKKllllMMMMnnnn"
FAKE_HF = "hf_" + "A" * 34
FAKE_OR = "sk-or-v1-" + "b" * 64
FAKE_ODDS = "c" * 24
FAKE_NESTED = "ZZZZnestedSECRETshape0000"

FORBIDDEN = (FAKE_WEBHOOK_TOK, FAKE_HF.split("_", 1)[1], FAKE_OR.split("-v1-", 1)[1],
             FAKE_ODDS, FAKE_NESTED)

CASES = [
    ("SSLError as actually logged (host separated from path)",
     "cycle failed: SSLError: HTTPSConnectionPool(host='discord.com', port=443): "
     f"Max retries exceeded with url: /api/webhooks/{FAKE_WEBHOOK_ID}/{FAKE_WEBHOOK_TOK} "
     "(Caused by SSLError(SSLEOFError(8, 'EOF')))"),
    ("full webhook URL inline",
     f"POST https://discord.com/api/webhooks/{FAKE_WEBHOOK_ID}/{FAKE_WEBHOOK_TOK} -> 500"),
    ("HF token in an auth error", f"401 Unauthorized using {FAKE_HF}"),
    ("odds api key in a query string",
     f"GET https://api.the-odds-api.com/v4/sports?apiKey={FAKE_ODDS}"),
    ("openrouter key", f"auth error for {FAKE_OR}"),
    ("nested inside details dict",
     {"error": f"url: /api/webhooks/999/{FAKE_NESTED}", "attempt": 3}),
    ("nested inside a list",
     ["ok", {"url": f"https://discord.com/api/webhooks/123/{FAKE_NESTED}"}]),
]

fails = []
for label, value in CASES:
    out = str(el._redact(value))
    leaked = [f for f in FORBIDDEN if f in out]
    if leaked:
        fails.append(f"{label}: leaked {len(leaked)} fragment(s)")
        print(f"  LEAK   {label}")
        print(f"         {out[:110]}")
    else:
        print(f"  clean  {label}")

SAFE = "6 of 6 monitors alive, 0 abandoned; date=2026-08-18 hitting=34"
if el._redact(SAFE) != SAFE:
    fails.append(f"over-redaction: {el._redact(SAFE)!r}")
else:
    print("  clean  ordinary log text passes through unchanged")

print()
if fails:
    print("REDACTION PROOF FAILED")
    for f in fails:
        print("   -", f)
    sys.exit(1)
print("REDACTION PROOF PASSED - no known credential shape survives")

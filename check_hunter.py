"""One-off health check for the Hunter key. Prints no names or emails (the repo is public)."""
import os, json, urllib.request, urllib.parse
key = os.environ.get("HUNTER_API_KEY", "").strip()
if not key:
    raise SystemExit("HUNTER_API_KEY is missing")
def get(ep, **p):
    url = f"https://api.hunter.io/v2/{ep}?" + urllib.parse.urlencode(p | {"api_key": key})
    with urllib.request.urlopen(url, timeout=40) as r:
        return json.loads(r.read().decode())
acc = get("account")["data"]
print("Key works. Plan:", acc.get("plan_name"), "| credits:", json.dumps(acc.get("requests", {})))
d = get("email-finder", domain="fentybeauty.com", first_name="Kristy", last_name="Tran").get("data") or {}
print("Test lookup (Fenty influencer manager): email found:", bool(d.get("email")), "| confidence score:", d.get("score"))

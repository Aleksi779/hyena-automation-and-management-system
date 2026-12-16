"""Check the live deployment without sending messages or modifying orders."""
import hashlib
import hmac
import secrets
import sys
from pathlib import Path

import httpx
from dotenv import dotenv_values

BASE = "https://hyena-bot.swedencentral.cloudapp.azure.com"
ROOT = Path(__file__).resolve().parents[1]


def check():
    config = dotenv_values(ROOT / ".env")
    failures = []

    def expect(name, response, code, valid=True):
        ok = response.status_code == code and valid
        print("OK" if ok else "FAIL", name, response.status_code)
        if not ok:
            failures.append(name)

    with httpx.Client(base_url=BASE, timeout=45) as client:
        health = client.get("/health")
        expect("health", health, 200, health.json() == {"status": "ok"})
        welcome = client.get("/")
        expect("welcome", welcome, 200, "<h1>Hyena</h1>" in welcome.text)
        dashboard = client.get("/dashboard")
        expect("main dashboard", dashboard, 200, 'id="overviewStats"' in dashboard.text and "Hyena · მართვის პანელი" in dashboard.text)
        for path in ("/demo", "/test", "/test/private"):
            page = client.get(path)
            chat_api = "/demo" if path == "/demo" else "/test"
            expect("Messenger chat " + path, page, 200, f"const chatApi = '{chat_api}'" in page.text and 'id="ownerSend"' not in page.text)
        old_dashboard = client.get("/demo/dashboard")
        expect("old dashboard link", old_dashboard, 302, old_dashboard.headers.get("location") == "/dashboard")
        old_private_link = client.get("/dashboard/private")
        expect("old dashboard alias", old_private_link, 308, old_private_link.headers.get("location") == "/dashboard")
        for path in ("/dashboard/api/orders", "/dashboard/api/overview", "/dashboard/api/catalog"):
            expect("dashboard api " + path, client.get(path), 200)
        for path in ("/.env", "/docs", "/telegram/setup", "/admin/reset"):
            expect("disabled " + path, client.get(path), 404)
        expect("cross-origin guard", client.get("/dashboard", headers={"Origin": "https://example.org"}), 403)

        challenge = str(secrets.randbelow(1000000000))
        params = {"hub.mode": "subscribe", "hub.verify_token": config["VERIFY_TOKEN"], "hub.challenge": challenge}
        verify = client.get("/webhook", params=params)
        expect("Meta verification", verify, 200, verify.text == challenge)
        expect("missing verification", client.get("/webhook"), 403)
        body = b'{"object":"page","entry":[]}'
        expect("unsigned event", client.post("/webhook", content=body), 403)
        digest = hmac.new(config["APP_SECRET"].encode(), body, hashlib.sha256).hexdigest()
        signed = client.post("/webhook", content=body, headers={"X-Hub-Signature-256": "sha256=" + digest})
        expect("signed empty event", signed, 200)
    return bool(failures)


if __name__ == "__main__":
    try:
        sys.exit(check())
    except Exception as exc:
        # Never print the request URL, response body or the verification token.
        sys.exit("Check failed: " + type(exc).__name__)

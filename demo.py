"""Public entry page and chat experience."""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path
from time import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

import db

router = APIRouter()
ORDER_DB = Path(os.environ.get("BOT_DATA_DIR", ".")) / "guest-orders.sqlite3"


def open_orders():
    conn = sqlite3.connect(ORDER_DB, timeout=5)
    conn.execute("CREATE TABLE IF NOT EXISTS receipts (visitor TEXT, request_id TEXT, receipt TEXT, PRIMARY KEY(visitor, request_id))")
    return conn


def open_telegram():
    conn = sqlite3.connect(ORDER_DB, timeout=5)
    conn.execute("""CREATE TABLE IF NOT EXISTS telegram_demo (
        visitor TEXT PRIMARY KEY, code TEXT UNIQUE, expires INTEGER, chat_id TEXT
    )""")
    return conn


def telegram_link(visitor, *, renew=False, disconnect=False):
    with closing(open_telegram()) as conn, conn:
        if disconnect:
            conn.execute("DELETE FROM telegram_demo WHERE visitor=?", (visitor,))
            return None
        if renew:
            conn.execute("""INSERT INTO telegram_demo VALUES(?,?,?,NULL)
                ON CONFLICT(visitor) DO UPDATE SET code=excluded.code, expires=excluded.expires
                WHERE telegram_demo.chat_id IS NULL""", (visitor, secrets.token_urlsafe(24), int(time()) + 600))
        row = conn.execute("SELECT code, expires, chat_id FROM telegram_demo WHERE visitor=?", (visitor,)).fetchone()
        return row if row else (None, 0, None)


def connect_telegram(code, chat_id):
    with closing(open_telegram()) as conn, conn:
        return conn.execute("""UPDATE telegram_demo SET chat_id=?, code=NULL
            WHERE code=? AND expires>=? AND chat_id IS NULL""", (chat_id, code, int(time()))).rowcount == 1


def guest_receipt(psid):
    # Approved demo orders are real rows in the project's existing orders table.
    # The legacy SQLite fallback keeps older demo receipts readable.
    rows = (
        db.sb.table("orders")
        .select("id,bag_id,created_at,status,client_name,address,phone,total,delivery_fee,payment_method,delivery_status,payment_received_at,payment_received_amount,item_price_snapshot")
        .eq("psid", psid)
        .in_("status", ["confirmed", "delivered"])
        .order("id", desc=True)
        .limit(1)
        .execute()
        .data
        or []
    )
    if rows:
        receipt = rows[0]
        bag_rows = db.get_bags_by_ids([str(receipt["bag_id"])]) if receipt.get("bag_id") else []
        receipt["bag_name"] = bag_rows[0].get("name") if bag_rows else "ჩანთა"
        receipt["from_messenger_test"] = True
        receipt["stored_guest_order"] = True
        return receipt

    visitor = psid.rsplit(":", 1)[0] + ":"
    with closing(open_orders()) as conn, conn:
        row = conn.execute("SELECT receipt FROM receipts WHERE visitor=? AND request_id=?", (visitor, psid)).fetchone()
        if not row:
            return None
        receipt = json.loads(row[0])
        receipt.setdefault("stored_guest_order", True)
        return receipt


def visitor_prefix(request):
    token = request.cookies.get("hyena_chat", "")
    if not re.fullmatch(r"[a-f0-9]{64}", token):
        raise HTTPException(403, "Open the chat first")
    return "browser-test:" + hmac.new(os.environ["APP_SECRET"].encode(), token.encode(), hashlib.sha256).hexdigest()[:32] + ":"


@router.get("/welcome")
def welcome():
    return FileResponse(Path(__file__).with_name("demo.html"))


@router.get("/demo")
def demo(request: Request):
    page = Path(__file__).with_name("test_ui.html").read_text(encoding="utf-8")
    response = HTMLResponse(page.replace("const chatApi = '/test';", "const chatApi = '/demo';"))
    if not re.fullmatch(r"[a-f0-9]{64}", request.cookies.get("hyena_chat", "")):
        response.set_cookie("hyena_chat", secrets.token_hex(32), httponly=True, secure=True, samesite="strict", max_age=2592000)
    return response


@router.get("/demo/dashboard")
def dashboard_preview():
    return RedirectResponse(url="/dashboard", status_code=307)




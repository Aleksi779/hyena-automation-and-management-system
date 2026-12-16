import os
import base64
import re
import time
import asyncio
import hmac
import hashlib
import json
import uuid
from datetime import datetime, timezone
import httpx
from fastapi import FastAPI, Request, Response, HTTPException
from fastapi.responses import HTMLResponse
from dotenv import load_dotenv
import subprocess, sys

load_dotenv()

import db
import flow
from ai import ask_ai, ask_followup, match_catalog_images

VERIFY_TOKEN = os.getenv("VERIFY_TOKEN")
PAGE_ACCESS_TOKEN = os.getenv("PAGE_ACCESS_TOKEN")
APP_SECRET = os.getenv("APP_SECRET")
OUR_APP_ID = (os.getenv("APP_ID") or "").strip()  # Meta App ID (საიდუმლო არ არის)
TELEGRAM_BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
TELEGRAM_CHAT_ID = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
BOT_DATA_DIR = os.getenv("BOT_DATA_DIR") or os.path.dirname(os.path.abspath(__file__))
BOT_PAUSE_STATE_PATH = os.path.join(BOT_DATA_DIR, ".bot_pause_state.json")


def _load_global_bot_pause() -> bool:
    try:
        with open(BOT_PAUSE_STATE_PATH, encoding="utf-8") as state_file:
            return bool(json.load(state_file).get("paused", False))
    except FileNotFoundError:
        return False
    except Exception as e:
        # დაზიანებული მდგომარეობის ფაილისას უსაფრთხოდ ჩუმად დავრჩეთ, სანამ მფლობელი resume-ს არ დააჭერს.
        print("BOT PAUSE STATE LOAD ERROR; defaulting to paused:", repr(e))
        return True


GLOBAL_BOT_PAUSED = _load_global_bot_pause()


def _set_global_bot_pause(paused: bool):
    global GLOBAL_BOT_PAUSED
    temporary_path = BOT_PAUSE_STATE_PATH + ".tmp"
    state = {"paused": bool(paused), "updated_at": datetime.now(timezone.utc).isoformat()}
    with open(temporary_path, "w", encoding="utf-8") as state_file:
        json.dump(state, state_file, ensure_ascii=False)
    os.replace(temporary_path, BOT_PAUSE_STATE_PATH)
    GLOBAL_BOT_PAUSED = bool(paused)


def _global_bot_status_text() -> str:
    return "⏸️ AI პასუხები შეჩერებულია." if GLOBAL_BOT_PAUSED else "▶️ AI პასუხები ჩართულია."


def _bot_control_keyboard() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "⏸ AI-ის შეჩერება", "callback_data": "bot:pause"},
                {"text": "▶️ AI-ის გაგრძელება", "callback_data": "bot:resume"},
            ],
            [{"text": "🔄 სტატუსი", "callback_data": "bot:status"}],
        ]
    }



def _seconds_from_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        seconds = float(raw)
    except ValueError as e:
        raise ValueError(f"{name} must be a number of seconds") from e
    if seconds < 0:
        raise ValueError(f"{name} must not be negative")
    return seconds

CONFIDENCE_THRESHOLD = 0.9   # ფოტოს ამოცნობის ბარიერი
MAX_CLIENT_IMAGES = 4        # ერთ პასუხზე მაქსიმუმ რამდენ კლიენტის ფოტოს ვამუშავებთ
AI_RETRY_LIMIT = 2    # AI-ს მიუწვდომლობისას რამდენჯერ ვცდით თავიდან
AI_RETRY_WAIT = 20    # წამი ცდებს შორის

# მნიშვნელობები .env-იდან წამებში იკითხება; fallback ინარჩუნებს არსებულ ქცევას.
REPLY_DELAY = _seconds_from_env("REPLY_DELAY", 30)
PRICE_NO_PHOTO_DELAY = _seconds_from_env("PRICE_NO_PHOTO_DELAY", 60)
FOLLOWUP_DELAY = _seconds_from_env("FOLLOWUP_DELAY", 60)

PRICE_RE = re.compile(r"ფას|ღირს|რა ღირ|რამდენია|რამდენად", re.IGNORECASE)


def _owner_media_request_reason(text: str) -> str | None:
    """რეალური ფოტოს ან ვიდეოს მოთხოვნა მფლობელთან გადაამისამართოს."""
    normalized = re.sub(r"\s+", " ", (text or "").casefold()).strip()
    if re.search(r"ვიდეო|\bvideo\b", normalized, re.IGNORECASE):
        return "კლიენტს ვიდეოს ნახვა/მიღება სურს; უპასუხე პირადად."
    if re.search(
        r"(?:რეალ\w*|ნამდვილ\w*|ნატურალურ\w*|ცოცხალ\w*|\breal\b|\bactual\b)"
        r".{0,35}(?:ფოტო\w*|სურათ\w*|\bphoto\b|\bpicture\b)|"
        r"(?:ფოტო\w*|სურათ\w*|\bphoto\b|\bpicture\b)"
        r".{0,35}(?:რეალ\w*|ნამდვილ\w*|ნატურალურ\w*|ცოცხალ\w*|\breal\b|\bactual\b)",
        normalized,
        re.IGNORECASE,
    ):
        return "კლიენტს ჩანთის რეალური ფოტოს ნახვა/მიღება სურს; უპასუხე პირადად."
    return None


def _asks_for_all_stock_bags(text: str) -> bool:
    """ამოიცნოს მარაგში არსებული ჩანთების ფართო ჩამონათვალის მოთხოვნა."""
    normalized = re.sub(r"\s+", " ", (text or "").casefold()).strip()
    if re.search(r"\bრა\s+გაქვთ\b|\bwhat\s+(?:bags|models)\s+do\s+you\s+have\b", normalized):
        return True
    bag_word = r"(?:ჩანთ\w*|მოდელ\w*|\bbags?\b|\bmodels?\b)"
    plural_bag_word = r"(?:ჩანთებ\w*|მოდელებ\w*|\bbags\b|\bmodels\b)"
    all_scope = r"(?:ყველა|მთელ\w*|all)"
    plural_scope = r"(?:სხვა|კიდევ|რა|რომელ\w*|other|what|which|more)"
    request_action = r"(?:გაქვთ|მაჩვენ\w*|გამომიგზავნ\w*|მომწერ\w*|ფოტო\w*|სურათ\w*|have|show|send|available)"
    return bool(
        re.search(rf"{all_scope}.{{0,24}}{bag_word}", normalized)
        or re.search(rf"{plural_scope}.{{0,24}}{plural_bag_word}", normalized)
        or (re.search(plural_bag_word, normalized) and re.search(request_action, normalized))
    )

app = FastAPI()

from dashboard_api import router as dashboard_router
from demo import connect_telegram, guest_receipt, router as demo_router, telegram_link, visitor_prefix

app.include_router(dashboard_router)
app.include_router(demo_router)


@app.get("/")
def health():
    return {"status": "ok"}


# ---------------------------------------------------------------
# Meta webhook-ის დადასტურება
# ---------------------------------------------------------------
@app.get("/webhook")
def verify(request: Request):
    p = request.query_params
    if p.get("hub.mode") == "subscribe" and p.get("hub.verify_token") == VERIFY_TOKEN:
        return Response(content=p.get("hub.challenge"), media_type="text/plain")
    raise HTTPException(status_code=403, detail="Verification failed")


def signature_ok(body: bytes, header: str | None) -> bool:
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.split("=", 1)[1])


# ---------------------------------------------------------------
# Messenger-ში გაგზავნა
# ---------------------------------------------------------------
GRAPH_URL = "https://graph.facebook.com/v21.0/me/messages"

class MessengerSendError(RuntimeError):
    """Messenger-მა შეტყობინება არ მიიღო."""

async def _post(payload: dict, label: str):
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(GRAPH_URL, headers={"Authorization": f"Bearer {PAGE_ACCESS_TOKEN}"}, json=payload)
    print(label, r.status_code, r.text[:300])
    if r.status_code >= 400:
        try:
            err = r.json().get("error", {})
        except ValueError:
            err = {}
        raise MessengerSendError(
            f"{label} HTTP {r.status_code} | კოდი {err.get('code')}/{err.get('error_subcode')} | {err.get('message') or r.text[:150]}"
        )


async def send_text(psid: str, text: str):
    await _post({"recipient": {"id": psid}, "messaging_type": "RESPONSE", "message": {"text": text}}, "SEND:")


async def send_image(psid: str, image_url: str):
    await _post(
        {
            "recipient": {"id": psid},
            "messaging_type": "RESPONSE",
            "message": {"attachment": {"type": "image", "payload": {"url": image_url, "is_reusable": True}}},
        },
        "SEND IMAGE:",
    )


async def send_action(psid: str, action: str):
    try:
        await _post({"recipient": {"id": psid}, "sender_action": action}, "ACTION:")
    except MessengerSendError:
        pass # "წერს..." ინდიკატორი არასავალდებულოა


async def send_replies(psid: str, replies: list[str], *, stop_if_globally_paused: bool = False):
    """მესიჯები თითო-თითოდ, 'წერს...' ინდიკატორით, რომ ადამიანურად ჩანდეს."""
    for r in replies:
        if stop_if_globally_paused and GLOBAL_BOT_PAUSED:
            return
        await send_action(psid, "typing_on")
        await asyncio.sleep(min(4.0, 0.8 + len(r) / 50))
        if stop_if_globally_paused and GLOBAL_BOT_PAUSED:
            return
        await send_text(psid, r)


# ---------------------------------------------------------------
# შეტყობინება მფლობელს: კონსოლი და, თუ დაყენებულია, Telegram
# ---------------------------------------------------------------
telegram_tasks: set[asyncio.Task] = set()
telegram_poll_task: asyncio.Task | None = None
telegram_update_offset: int | None = None
pending_order_reviews: dict[str, dict] = {}
pending_review_by_psid: dict[str, str] = {}
approved_order_ids: set[str] = set()
guest_screenshot_images: dict[str, str] = {}


async def _telegram_api(method: str, payload: dict) -> dict:
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("Telegram ბოტის გასაღები არ არის მითითებული.")
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    try:
        async with httpx.AsyncClient(timeout=40) as client:
            response = await client.post(url, json=payload)
    except httpx.HTTPError as exc:
        # httpx exceptions include the request URL, which contains the bot token.
        # Log only the exception type so secrets never end up in server logs.
        raise RuntimeError(
            f"Telegram {method} მოთხოვნა ვერ შესრულდა ({type(exc).__name__})."
        ) from None
    try:
        data = response.json()
    except ValueError:
        data = {}
    if not response.is_success:
        description = data.get("description") if isinstance(data, dict) else None
        raise RuntimeError(
            f"Telegram {method} შეცდომა HTTP {response.status_code}: "
            f"{description or 'Telegram API-მ მოთხოვნა უარყო.'}"
        )
    if not data.get("ok"):
        raise RuntimeError(data.get("description") or f"Telegram {method} ვერ შესრულდა.")
    return data


async def _send_telegram(text: str, reply_markup: dict | None = None):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("Telegram-ის ბოტის გასაღები ან პირადი ჩატის ნომერი არ არის მითითებული.")
    chunks = [text[start:start + 4000] for start in range(0, len(text), 4000)] or [""]
    for index, chunk in enumerate(chunks):
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": chunk}
        if index == 0 and reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            await _telegram_api("sendMessage", payload)
        except httpx.HTTPError as e:
            status = e.response.status_code if e.response is not None else "unavailable"
            raise RuntimeError(f"Telegram HTTP მოთხოვნა ვერ შესრულდა (სტატუსი {status}).") from None


async def _send_telegram_photo(path: str, caption: str, *, chat_id: str | None = None):
    target_chat_id = str(chat_id or TELEGRAM_CHAT_ID)
    if not TELEGRAM_BOT_TOKEN or not target_chat_id:
        raise RuntimeError("Telegram არ არის დაკავშირებული.")
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            with open(path, "rb") as f:
                r = await client.post(
                    url,
                    data={"chat_id": target_chat_id, "caption": caption[:1000]},
                    files={"photo": ("order.png", f, "image/png")},
                )
        r.raise_for_status()
    except httpx.HTTPError as e:
        status = e.response.status_code if getattr(e, "response", None) is not None else "unavailable"
        raise RuntimeError(f"Telegram ფოტოს გაგზავნა ვერ მოხერხდა (სტატუსი {status}).") from None


async def _send_telegram_url_photo(
    image_url: str,
    caption: str,
    *,
    chat_id: str,
    reply_markup: dict | None = None,
):
    if not TELEGRAM_BOT_TOKEN or not chat_id:
        raise RuntimeError("Telegram არ არის დაკავშირებული.")
    payload = {"chat_id": str(chat_id), "photo": image_url, "caption": caption[:1024]}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    await _telegram_api("sendPhoto", payload)


def _telegram_task_done(task: asyncio.Task):
    telegram_tasks.discard(task)
    try:
        task.result()
    except Exception as e:
        print("TELEGRAM SEND ERROR:", repr(e))


def notify_owner(text: str):
    print(f"📩 OWNER NOTIFY | {text}")
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("TELEGRAM NOT CONFIGURED | set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
        return
    try:
        task = asyncio.get_running_loop().create_task(_send_telegram(text))
    except RuntimeError:
        print("TELEGRAM SEND ERROR: no running asyncio event loop")
        return
    telegram_tasks.add(task)
    task.add_done_callback(_telegram_task_done)


ORDER_REVIEW_FIELD_LABELS = {
    "bag": "ჩანთა",
    "name": "სახელი და გვარი",
    "phone": "ტელეფონის ნომერი",
    "address": "ზუსტი მისამართი",
    "zone": "მიწოდების ზონა",
    "payment_method": "გადახდის მეთოდი",
    "fee": "საკურიერო თანხა",
    "total": "ჯამი",
}


def _review_state_save(review: dict):
    review["updated_at"] = int(time.time())
    db.save_order_review_state(review["psid"], review)


def _review_bag(review: dict) -> dict | None:
    bag_id = (review.get("order") or {}).get("bag_id")
    if not bag_id:
        return None
    return next((b for b in db.get_all_bags() if b.get("id") == bag_id), None)


def _refresh_review_totals(review: dict):
    order = review.setdefault("order", {})
    bag = _review_bag(review)
    if bag:
        order["bag_name"] = bag.get("name")
        order["price"] = float(bag.get("price") or 0)
        order["out_of_stock"] = float(bag.get("stock") or 0) <= 0 or bag.get("status") == "sold_out"
    else:
        order["bag_name"] = None
        order["price"] = None
        order["out_of_stock"] = False

    zone = order.get("zone")
    if "fee_override" in review:
        order["fee"] = review["fee_override"]
    elif zone in flow.FEES:
        order["fee"] = float(flow.FEES[zone])
    else:
        order["fee"] = None

    if "total_override" in review:
        order["total"] = review["total_override"]
    elif order.get("price") is not None and order.get("fee") is not None:
        order["total"] = float(order["price"]) + float(order["fee"])
    else:
        order["total"] = None


def _review_missing_field(review: dict) -> str | None:
    order = review.get("order") or {}
    bag = _review_bag(review)
    if not bag or order.get("out_of_stock"):
        return "bag"
    if len((order.get("name") or "").split()) < 2:
        return "name"
    if len(re.sub(r"\D", "", order.get("phone") or "")) < 9:
        return "phone"
    if not (order.get("address") or "").strip():
        return "address"
    if order.get("zone") not in flow.FEES:
        return "zone"
    if order.get("payment_method") not in ("courier", "transfer"):
        return "payment_method"
    if order.get("fee") is None or order.get("total") is None:
        return "zone"
    return None


def _review_keyboard(review_id: str) -> dict:
    return {"inline_keyboard": [[
        {"text": "✅ ვეთანხმები და შეინახე", "callback_data": f"or:approve:{review_id}"},
        {"text": "✏️ შევასწორო", "callback_data": f"or:edit:{review_id}"},
    ]]}


def _review_edit_keyboard(review_id: str) -> dict:
    fields = ["bag", "name", "phone", "address", "zone", "payment_method", "fee", "total"]
    buttons = [
        {"text": ORDER_REVIEW_FIELD_LABELS[field], "callback_data": f"or:field:{review_id}:{field}"}
        for field in fields
    ]
    return {"inline_keyboard": [buttons[i:i + 2] for i in range(0, len(buttons), 2)]}


def _review_summary(review: dict) -> str:
    order = review.get("order") or {}
    test_label = "\nწყარო: სატესტო ჩატი" if review.get("source") == "test" else ""
    status_label = "შენახვის შემდეგ დადასტურდება" if review.get("final_status") == "confirmed" else "შენახვის შემდეგ დაელოდება გადახდას"
    return (
        f"🛍 შეკვეთის მონაცემები შესამოწმებლად\n"
        f"კოდი: {review['review_id']}{test_label}\n"
        f"ჩატის კოდი: {review.get('psid')}\n"
        f"ჩანთა: {order.get('bag_name') or 'ვერ დადგინდა'}\n"
        f"სახელი და გვარი: {order.get('name') or '—'}\n"
        f"ტელეფონი: {order.get('phone') or '—'}\n"
        f"მისამართი: {order.get('address') or '—'}\n"
        f"ზონა: {order.get('zone') or '—'}\n"
        f"ჩანთის ფასი: {order.get('price') if order.get('price') is not None else '—'} ლარი\n"
        f"საკურიერო: {order.get('fee') if order.get('fee') is not None else '—'} ლარი\n"
        f"ჯამი: {order.get('total') if order.get('total') is not None else '—'} ლარი\n"
        f"გადახდა: {order.get('payment_method') or 'ჯერ არ არის მითითებული'}\n"
        f"მდგომარეობა: {status_label}"
        + (f"\nშენიშვნა: {review['reason']}" if review.get("reason") else "")
        + "\n\nშეამოწმე მონაცემები და დააჭირე თანხმობას."
    )


async def _ask_for_review_field(review: dict, field: str | None = None):
    _refresh_review_totals(review)
    field = field or _review_missing_field(review)
    if not field:
        review["state"] = "pending"
        review["awaiting_field"] = None
        review["prompt_signature"] = json.dumps(review.get("order"), sort_keys=True, ensure_ascii=False)
        _review_state_save(review)
        await _send_telegram(_review_summary(review), _review_keyboard(review["review_id"]))
        return

    review["state"] = "collecting"
    review["awaiting_field"] = field
    _review_state_save(review)
    prompts = {
        "bag": "რომელი ჩანთაა შეკვეთაში? მომწერე კატალოგში არსებული ზუსტი სახელი.",
        "name": "მომწერე კლიენტის სახელი და გვარი.",
        "phone": "მომწერე კლიენტის სწორი ტელეფონის ნომერი.",
        "address": "მომწერე კლიენტის ზუსტი მისამართი.",
        "zone": "მომწერე მიწოდების ზონა: თბილისი, სხვა ქალაქი ან სოფელი/მაღალმთიანი რაიონი.",
        "payment_method": "მომწერე გადახდის მეთოდი: კურიერთან ან ჩარიცხვით.",
        "fee": "მომწერე საკურიერო თანხა ლარებში.",
        "total": "მომწერე შეკვეთის ჯამი ლარებში.",
    }
    extra = " ჩანთა მარაგში აღარ არის; აირჩიე მარაგში არსებული სხვა ჩანთა." if field == "bag" and (review.get("order") or {}).get("out_of_stock") else ""
    await _send_telegram(
        f"შეკვეთა ბაზაში ჯერ არ არის შენახული. დასაზუსტებლად ერთი მონაცემი მაკლია. კოდი: {review['review_id']}\n{prompts[field]}{extra}"
    )


async def _notify_guest_telegram(psid, text):
    chat_id = telegram_link(psid.rsplit(":", 1)[0] + ":")[2]
    if not chat_id:
        return
    try:
        await _telegram_api("sendMessage", {"chat_id": chat_id, "text": text})
    except Exception:
        print("Guest alert Telegram delivery failed")


async def _send_guest_review(review, image=None):
    chat_id = telegram_link(review["psid"].rsplit(":", 1)[0] + ":")[2]
    if not chat_id:
        return False
    order = review["order"]
    signature = json.dumps({
        "chat_id": chat_id,
        "order": order,
        "screenshot": bool(review.get("guest_screenshot")),
    }, sort_keys=True, ensure_ascii=False)
    if review.get("guest_notification_signature") == signature:
        return True
    payment = "ანგარიშზე ჩარიცხვა" if order.get("payment_method") == "transfer" else "კურიერთან გადახდა"
    screenshot_note = (
        "\nგადახდის სქრინი: თან ერთვის — გადაამოწმე."
        if review.get("guest_screenshot") and image else
        "\nმომხმარებელმა სქრინი ჩატში ატვირთა; ამ შეტყობინებას ფოტო არ ახლავს. სატესტო შეკვეთაზე სქრინი სავალდებულო არ არის."
        if review.get("guest_screenshot") else
        "\nგადახდის სქრინი: სატესტო შეკვეთაზე სავალდებულო არ არის."
        if order.get("payment_method") == "transfer" else ""
    )
    notice = (
        "Hyena · შეკვეთის დადასტურება\n"
        f"ჩანთა: {order.get('bag_name') or '—'}\n"
        f"მომხმარებელი: {order.get('name') or '—'}\n"
        f"ტელეფონი: {order.get('phone') or '—'}\n"
        f"მისამართი: {order.get('address') or '—'}\n"
        f"ჩანთის ფასი: {flow.money(order.get('price') or 0)} ₾\n"
        f"მიწოდება: {flow.money(order.get('fee') or 0)} ₾\n"
        f"ჯამი: {flow.money(order.get('total') or 0)} ₾\n"
        f"გადახდა: {payment}{screenshot_note}\n\n"
        "შეამოწმე შეკვეთის მონაცემები და დაადასტურე."
    )
    keyboard = {"inline_keyboard": [[{"text": "✅ დავადასტუროთ", "callback_data": f"g:approve:{review['review_id']}"}]]}
    try:
        bag = _review_bag(review)
        bag_photo = (bag.get("photos") or [None])[0] if bag else None
        notice_sent = False
        if bag_photo:
            caption = f"👜 შესამოწმებელი ჩანთა: {order.get('bag_name') or bag.get('name') or '—'}\n\n{notice}"
            await _send_telegram_url_photo(
                bag_photo,
                caption,
                chat_id=chat_id,
                reply_markup=keyboard if len(caption) <= 1024 else None,
            )
            notice_sent = len(caption) <= 1024
            if not notice_sent:
                await _telegram_api("sendMessage", {"chat_id": chat_id, "text": notice, "reply_markup": keyboard})
                notice_sent = True
        if image:
            mime, encoded = image[5:].split(";base64,", 1)
            photo_payload = {"chat_id": chat_id}
            if not notice_sent and not bag_photo and len(notice) <= 1024:
                photo_payload.update({"caption": notice, "reply_markup": json.dumps(keyboard)})
            else:
                photo_payload["caption"] = "Hyena · მომხმარებლის მიერ გამოგზავნილი გადახდის სქრინი. გადაამოწმე."
            async with httpx.AsyncClient(timeout=12) as client:
                response = await client.post(
                    f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto",
                    data=photo_payload,
                    files={"photo": ("sample-payment", base64.b64decode(encoded), mime)},
                )
                response.raise_for_status()
            if not notice_sent and (bag_photo or len(notice) > 1024):
                await _telegram_api("sendMessage", {"chat_id": chat_id, "text": notice, "reply_markup": keyboard})
        elif not notice_sent and not bag_photo:
            await _telegram_api("sendMessage", {"chat_id": chat_id, "text": notice, "reply_markup": keyboard})
        review["guest_notification_signature"] = signature
        _review_state_save(review)
        if image:
            guest_screenshot_images.pop(review["review_id"], None)
        return True
    except Exception:
        print("Guest review Telegram delivery failed")
        return False


async def _notify_linked_guest_reviews(visitor, chat_id):
    for review in list(pending_order_reviews.values()):
        if review.get("source") != "guest" or not review.get("guest_ready"):
            continue
        review_visitor = review["psid"].rsplit(":", 1)[0] + ":"
        if review_visitor == visitor and telegram_link(review_visitor)[2] == chat_id:
            await _send_guest_review(review, image=guest_screenshot_images.get(review["review_id"]))


def _approve_guest_review(review):
    if not review or review.get("source") != "guest" or not review.get("guest_ready"):
        raise HTTPException(409, "დადასტურებისთვის შეკვეთა მზად არ არის.")
    if not review.get("bag_selection_verified"):
        _clear_unconfirmed_bag_selection(review["psid"])
        raise HTTPException(409, "ჩანთა თავიდან მიუთითე კატალოგის ზუსტი სახელით; შეკვეთა ჯერ არ დადასტურებულა.")
    receipt = guest_receipt(review["psid"])
    if receipt and str(receipt.get("id", "")).startswith("H-"):
        receipt = None
    if not receipt:
        order = review["order"]
        saved = db.create_confirmed_chat_order(
            review["psid"], order, order["payment_method"]
        )
        review["order_id"] = saved["id"]
        receipt = guest_receipt(review["psid"]) or saved
    review["state"] = "approved"
    review["order_id"] = receipt["id"]
    _review_state_save(review)
    guest_screenshot_images.pop(review["review_id"], None)
    pending_order_reviews.pop(review["review_id"], None)
    pending_review_by_psid.pop(review["psid"], None)
    return receipt


def _guest_approval_confirmation(receipt, review):
    order = review.get("order") or {}
    payment = (
        "ჩარიცხვით — გადახდილია"
        if receipt.get("payment_received_at") else
        "კურიერთან — თანხა გადასახდელია"
    )
    return (
        "✅ შეკვეთა დადასტურდა და პროექტის დეშბორდში ჩაიწერა\n"
        f"ნომერი: {receipt.get('id')}\n"
        f"ჩანთა: {order.get('bag_name') or receipt.get('bag_name') or '—'}\n"
        f"მომხმარებელი: {order.get('name') or receipt.get('client_name') or '—'}\n"
        f"ტელეფონი: {order.get('phone') or receipt.get('phone') or '—'}\n"
        f"მისამართი: {order.get('address') or receipt.get('address') or '—'}\n"
        f"ჩანთის ფასი: {flow.money(order.get('price') or receipt.get('item_price_snapshot') or 0)} ₾\n"
        f"მიწოდება: {flow.money(order.get('fee') or receipt.get('delivery_fee') or 0)} ₾\n"
        f"ჯამი: {flow.money(order.get('total') or receipt.get('total') or 0)} ₾\n"
        f"გადახდა: {payment}"
    )


def _transfer_waiting_for_receipt(review):
    return review["order"].get("payment_method") == "transfer" and not review.get("transfer_receipt_received")


def _transfer_payment_fields(payment_method, total):
    if payment_method != "transfer":
        return {}
    return {
        "payment_received_at": datetime.now(timezone.utc).isoformat(),
        "payment_received_amount": round(float(total), 2),
        "payment_received_by": "transfer_approval",
    }


async def _send_order_review(review: dict, *, force: bool = False):
    _refresh_review_totals(review)
    if review.get("source") == "guest":
        review["guest_ready"] = not _review_missing_field(review)
        _review_state_save(review)
        if review["guest_ready"]:
            await _send_guest_review(review)
        return
    missing = _review_missing_field(review)
    if missing:
        signature = f"{missing}:{json.dumps(review.get('order'), sort_keys=True, ensure_ascii=False)}"
        if force or review.get("prompt_signature") != signature:
            review["prompt_signature"] = signature
            await _ask_for_review_field(review, missing)
        else:
            _review_state_save(review)
        return

    if _transfer_waiting_for_receipt(review):
        review["state"] = "awaiting_screenshot"
        review["awaiting_field"] = None
        _review_state_save(review)
        return

    signature = json.dumps(
        {"order": review.get("order"), "final_status": review.get("final_status")},
        sort_keys=True,
        ensure_ascii=False,
    )
    review["state"] = "pending"
    review["awaiting_field"] = None
    if force or review.get("prompt_signature") != signature:
        review["prompt_signature"] = signature
        _review_state_save(review)
        summary = _review_summary(review)
        bag = _review_bag(review)
        photo = (bag.get("photos") or [None])[0] if bag else None
        if photo:
            caption = f"👜 შესამოწმებელი ჩანთა: {bag.get('name') or '—'}\n\n{summary}"
            await _send_telegram_url_photo(
                photo,
                caption if len(caption) <= 1024 else f"👜 შესამოწმებელი ჩანთა: {bag.get('name') or '—'}",
                chat_id=TELEGRAM_CHAT_ID,
                reply_markup=_review_keyboard(review["review_id"]) if len(caption) <= 1024 else None,
            )
            if len(caption) > 1024:
                await _send_telegram(summary, _review_keyboard(review["review_id"]))
        else:
            await _send_telegram(summary, _review_keyboard(review["review_id"]))
    else:
        _review_state_save(review)


async def _queue_order_review(
    psid: str,
    candidate: dict,
    *,
    final_status: str = "draft",
    source: str = "messenger",
    reason: str = "",
    customer_replies: list[str] | None = None,
    collecting_only: bool = False,
) -> dict:
    if source != "guest" and (not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID):
        raise RuntimeError("Telegram არ არის დაკავშირებული; შეკვეთა თანხმობამდე არ შეინახა.")
    db.get_or_create_conversation(psid)
    review_id = pending_review_by_psid.get(psid)
    review = pending_order_reviews.get(review_id) if review_id else None
    if not review or review.get("state") == "approved":
        review_id = uuid.uuid4().hex[:10]
        review = {
            "review_id": review_id,
            "psid": psid,
            "order": {},
            "state": "collecting",
            "source": source,
            "locked_fields": [],
        }
        existing_order = db.get_pending_order(psid)
        if existing_order:
            review["existing_order_id"] = existing_order.get("id")
    order = review.setdefault("order", {})
    locked = set(review.get("locked_fields") or [])
    for key, value in candidate.items():
        if not key.startswith("_") and key not in locked and value is not None:
            order[key] = value
    if candidate.get("_bag_selection_verified") and order.get("bag_id"):
        review["bag_selection_verified"] = True
    review["source"] = source or review.get("source")
    review["final_status"] = final_status
    review["reason"] = reason or ""
    if customer_replies:
        review["customer_replies"] = customer_replies
    review["state"] = "collecting"
    # Keep the first verified catalog selection stable across later AI turns.
    if order.get("bag_id"):
        review["locked_fields"] = list(dict.fromkeys([*locked, "bag_id", "bag_name"]))
    pending_order_reviews[review_id] = review
    pending_review_by_psid[psid] = review_id
    _refresh_review_totals(review)
    _review_state_save(review)
    if not collecting_only:
        await _send_order_review(review)
    return review


def _clear_unconfirmed_bag_selection(psid: str):
    review_id = pending_review_by_psid.get(psid)
    review = pending_order_reviews.get(review_id) if review_id else None
    if not review or review.get("state") == "approved":
        return
    order = review.setdefault("order", {})
    for key in ("bag_id", "bag_name", "price", "out_of_stock", "payment_method"):
        order.pop(key, None)
    review["locked_fields"] = [
        key for key in (review.get("locked_fields") or []) if key not in ("bag_id", "bag_name")
    ]
    review.pop("fee_override", None)
    review.pop("total_override", None)
    review["guest_ready"] = False
    review.pop("guest_screenshot", None)
    review.pop("transfer_receipt_received", None)
    guest_screenshot_images.pop(review_id, None)
    review["bag_selection_verified"] = False
    review["state"] = "collecting"
    _refresh_review_totals(review)
    _review_state_save(review)


def _order_candidate_from_result(
    result: dict,
    *,
    force: bool = False,
    psid: str | None = None,
) -> dict | None:
    plan = result.get("plan") or {}
    planned = plan.get("order")
    raw = result.get("order") or {}
    if result.get("ai_unavailable") or result.get("bag_reference_uncertain") or result.get("wrong_bag_correction"):
        return None
    if not force and not planned and not (
        raw.get("status") in ("collecting", "info_complete")
        or (result.get("needs_human") and result.get("purchase_intent"))
    ):
        return None
    source = planned or raw
    bag_id = source.get("bag_id")
    matched_ids = list(dict.fromkeys(
        item for item in (result.get("matched_bag_ids") or []) if isinstance(item, str)
    ))
    try:
        confidence = float(result.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0
    if not bag_id and len(matched_ids) == 1 and confidence >= CONFIDENCE_THRESHOLD:
        bag_id = matched_ids[0]
    if not bag_id:
        return None

    existing_review = None
    if psid:
        existing_review_id = pending_review_by_psid.get(psid)
        existing_review = pending_order_reviews.get(existing_review_id) if existing_review_id else None
    locked_bag_id = (existing_review or {}).get("order", {}).get("bag_id")
    is_locked_existing = (
        locked_bag_id == bag_id
        and (existing_review or {}).get("bag_selection_verified")
        and (existing_review or {}).get("state") != "approved"
        and "bag_id" in ((existing_review or {}).get("locked_fields") or [])
    )
    if locked_bag_id and locked_bag_id != bag_id and (existing_review or {}).get("state") != "approved":
        return None
    if matched_ids:
        if len(matched_ids) != 1 or matched_ids[0] != bag_id or (not is_locked_existing and confidence < CONFIDENCE_THRESHOLD):
            return None
    elif not is_locked_existing:
        return None

    if result.get("_input_has_image"):
        if len(matched_ids) != 1 or matched_ids[0] != bag_id or confidence < CONFIDENCE_THRESHOLD:
            return None

    catalog_bag = next(
        (bag for bag in db.get_ai_catalog_bags() if str(bag.get("id")) == str(bag_id)),
        None,
    )
    if not catalog_bag:
        return None
    try:
        if float(catalog_bag.get("stock") or 0) <= 0 or catalog_bag.get("status") != "active":
            return None
    except (TypeError, ValueError):
        return None
    ai_bag_name = str(source.get("bag_name") or "").strip().casefold()
    catalog_bag_name = str(catalog_bag.get("name") or "").strip().casefold()
    if ai_bag_name and ai_bag_name != catalog_bag_name:
        return None
    zone = source.get("zone") or source.get("delivery_zone")
    candidate = {
        "bag_id": bag_id,
        "bag_name": catalog_bag.get("name"),
        "name": source.get("name"),
        "phone": source.get("phone"),
        "address": source.get("address"),
        "zone": zone,
        "payment_method": plan.get("payment_method") or source.get("payment_method"),
    }
    candidate.update({
        "price": float(catalog_bag.get("price") or 0),
        "fee": planned.get("fee") if planned else None,
        "total": planned.get("total") if planned else None,
        "_bag_selection_verified": True,
    })
    return candidate


def _explicit_purchase_intent(text: str) -> bool:
    if re.search(r"\b(?:არ|აღარ)\s+(?:მინდა|მსურს|ვიყიდი|ავიღებ|შევიძენ)", text or ""):
        return False
    return bool(re.search(
        r"(?:მინდა|მსურს)\s+(?:ვიყიდო|შევიძინო|შევუკვეთო|შეკვეთა|შეძენა|ყიდვა)"
        r"|(?:ჩანთა|შეძენა|ყიდვა|შეკვეთა|შეკვეთის გაფორმება|ეს|ამას)\s+(?:მინდა|მსურს)"
        r"|(?:მინდა|მსურს)\s+(?:ეს\s+)?ჩანთა\b|(?:ავიღებ|შევიძენ|ვიყიდი|შევუკვეთავ|შეკვეთას გავაკეთებ)\b",
        text or "",
        re.IGNORECASE,
    ))


def _request_bag_again(result: dict, prompt: str):
    result.update(
        replies=[prompt], bot_notes=[prompt], photos=[], send_photos_of=[], matched_bag_ids=[],
        awaiting_answer=True, skipped_question=False, confidence=0.0, reselect_bag=True,
        bag_reference_uncertain=False, show_bag_photo=False, needs_human=False, reason="",
    )
    result["order"].update(status="none", bag_id=None, payment_method=None)


def _candidate_or_clarify(result: dict, text: str, psid: str, stage: str | None):
    if result.get("reselect_bag"):
        _clear_unconfirmed_bag_selection(psid)
        return None
    candidate = _order_candidate_from_result(
        result, force=bool(result["needs_human"] and _explicit_purchase_intent(text)), psid=psid,
    )
    if candidate or result["needs_human"] or stage not in (None, "summary_sent"):
        return candidate
    order = result["order"]
    if order["status"] not in ("collecting", "info_complete"):
        return None
    if not (order.get("bag_id") or result["matched_bag_ids"]):
        return None

    # Invalidate the old draft before asking for a new selection. Never send
    # payment details or a total calculated for an unverified item.
    _clear_unconfirmed_bag_selection(psid)
    prompt = "რომელი ჩანთის შეძენა გსურთ? გთხოვთ, გამომიგზავნოთ მისი ფოტო ან ზუსტი მოდელი და ფერი 💛"
    _request_bag_again(result, prompt)
    result["plan"] = flow.plan(result, None, {})
    return None


def _waiting_for_bag(history: list[dict]) -> bool:
    for message in reversed(history[-12:]):
        content = message.get("content") or ""
        if message.get("role") == "client":
            if re.search(r"გადავიფიქრე|აღარ მინდა|არ მინდა|გავაუქმ", content):
                return False
            if _explicit_purchase_intent(content):
                return True
        elif message.get("role") == "bot":
            if "სახელი და გვარი" in content or "შეკვეთის გასაფორმებლად" in content:
                return False
            if re.search(r"რომელ\w* (?:ჩანთ|მოდელ)\w*.*(?:შეძენ|ყიდვ|გსურთ|გინდათ|შეკვეთ)", content):
                return True
    return False


def _price_note(bag: dict) -> str:
    return f"[[BAG_PRICE:{bag['id']}:{flow.money(bag['price'])}]]"


def _quotes_price(reply: str, bag: dict) -> bool:
    amount = re.escape(flow.money(bag["price"])).replace(r"\.", "[.,]")
    return bool(re.search(rf"(?<![\d.,])(?:₾\s*{amount}(?!\d|[.,]\d)|{amount}(?:[.,]0+)?\s*(?:ლარ|₾))", reply))


def _price_already_sent(history: list[dict], bag: dict) -> bool:
    marker = _price_note(bag)
    for message in history:
        if message.get("role") != "bot":
            continue
        content = message.get("content") or ""
        if marker in content:
            return True
        if "[[BAG_PRICE:" not in content and bag["name"] in content and _quotes_price(content, bag):
            return True
    return False


def _purchase_selection(result, catalog_by_id, review, text, history, stage, all_stock_request):
    """Continue a purchase only after a single verified, available selection."""
    if (stage or all_stock_request or result["needs_human"] or result.get("wrong_bag_correction")
            or result.get("bag_reference_uncertain") or result["order"]["status"] == "info_complete"):
        return None
    if re.search(r"გადავიფიქრე|(?:არ|აღარ) (?:მინდა|მსურს|ვიყიდი)|გავაუქმ", text):
        return None
    matches = set(result["matched_bag_ids"])
    order = result["order"]
    # A short follow-up can refer to the last priced item without repeating its name.
    if (not matches and not result["_input_has_image"] and history
            and history[-1].get("role") == "bot" and result["confidence"] >= CONFIDENCE_THRESHOLD
            and re.fullmatch(r"(?:ეს|ამას|ეს ჩანთა)\s+(?:მინდა|მსურს|ავიღებ|ვიყიდი)[.! ]*", text.strip())
            and (prior := catalog_by_id.get(order.get("bag_id")))
            and _price_note(prior) in (history[-1].get("content") or "")):
        matches = {prior["id"]}
        result["matched_bag_ids"] = [prior["id"]]
    if len(matches) != 1 or result["confidence"] < CONFIDENCE_THRESHOLD:
        return None
    bag = catalog_by_id.get(next(iter(matches)))
    if not bag or bag["status"] != "active" or int(bag.get("stock") or 0) < 1:
        return None
    existing = review.get("order") or {}
    if any(key and key != bag["id"] for key in (order.get("bag_id"), existing.get("bag_id"))):
        return None
    wants_purchase = result.get("purchase_intent") or _explicit_purchase_intent(text)
    if not wants_purchase and not existing.get("bag_id"):
        wants_purchase = order["status"] == "collecting" or _waiting_for_bag(history)
    if not wants_purchase:
        return None
    order.update(status="collecting", bag_id=bag["id"])
    return bag


def _find_review_bag(text: str) -> dict | None:
    value = (text or "").strip().lower()
    bags = db.get_ai_catalog_bags()
    by_id = [b for b in bags if str(b.get("id", "")).lower() == value]
    if by_id:
        return by_id[0]
    exact = [b for b in bags if (b.get("name") or "").strip().lower() == value]
    if exact:
        return exact[0] if len(exact) == 1 else None
    partial = [b for b in bags if value and value in (b.get("name") or "").lower()]
    return partial[0] if len(partial) == 1 else None


def _parse_review_zone(text: str) -> str | None:
    value = (text or "").strip().lower()
    if "თბილის" in value or value == "tbilisi":
        return "tbilisi"
    if any(word in value for word in ("სოფელ", "მაღალმთ", "village")):
        return "village"
    if any(word in value for word in ("ქალაქ", "რეგიონ", "city", "ქუთაის", "ბათუმ", "რუსთავ", "გორ", "ზუგდიდ")):
        return "city"
    return None


def _apply_review_field(review: dict, field: str, text: str) -> bool:
    order = review.setdefault("order", {})
    value = (text or "").strip()
    if field == "bag":
        bag = _find_review_bag(value)
        if not bag or float(bag.get("stock") or 0) <= 0 or bag.get("status") == "sold_out":
            return False
        order["bag_id"] = bag["id"]
        review["bag_selection_verified"] = True
        review.pop("total_override", None)
        review.setdefault("locked_fields", []).extend(["bag_id", "bag_name"])
    elif field == "name":
        if len(value.split()) < 2:
            return False
        order["name"] = value
    elif field == "phone":
        digits = re.sub(r"\D", "", value)
        if len(digits) < 9:
            return False
        order["phone"] = value
    elif field == "address":
        if len(value) < 4:
            return False
        order["address"] = value
        order["zone"] = None
        review.pop("fee_override", None)
        review.pop("total_override", None)
    elif field == "zone":
        zone = _parse_review_zone(value)
        if not zone:
            return False
        order["zone"] = zone
        review.pop("fee_override", None)
        review.pop("total_override", None)
    elif field == "payment_method":
        low = value.lower()
        if any(word in low for word in ("კური", "ადგილზე", "courier")):
            order["payment_method"] = "courier"
            review["final_status"] = "confirmed"
            if review.get("source") == "messenger":
                review["customer_replies"] = flow.COURIER_CONFIRM
        elif any(word in low for word in ("ჩარიც", "ანგარიშ", "ბარათ", "transfer")):
            order["payment_method"] = "transfer"
            review["final_status"] = "confirmed"
            review.pop("customer_replies", None)
        else:
            return False
    elif field == "fee":
        match = re.search(r"\d+(?:[.,]\d+)?", value)
        if not match:
            return False
        review["fee_override"] = float(match.group().replace(",", "."))
        review.pop("total_override", None)
    elif field == "total":
        match = re.search(r"\d+(?:[.,]\d+)?", value)
        if not match:
            return False
        review["total_override"] = float(match.group().replace(",", "."))
    else:
        return False
    review.setdefault("locked_fields", []).append(field)
    review["locked_fields"] = list(dict.fromkeys(review["locked_fields"]))
    review["awaiting_field"] = None
    _refresh_review_totals(review)
    return True


COURIER_ZONE_BY_FEE = {7.0: "tbilisi", 8.0: "city", 10.0: "village"}


def _telegram_recipient_ids(extra_chat_ids=()) -> list[str]:
    recipients = []
    for chat_id in [TELEGRAM_CHAT_ID, *(extra_chat_ids or [])]:
        value = str(chat_id or "").strip()
        if value and value not in recipients:
            recipients.append(value)
    return recipients


async def _notify_telegram_chats(text: str, chat_ids=()):
    recipients = _telegram_recipient_ids(chat_ids)
    if not recipients:
        print(f"📩 OWNER NOTIFY | {text}")
        return
    for chat_id in recipients:
        try:
            await _telegram_api("sendMessage", {"chat_id": chat_id, "text": text})
        except Exception as exc:
            print(f"TELEGRAM MESSAGE DELIVERY FAILED | chat={chat_id} | {type(exc).__name__}")


async def _send_photo_to_telegram_chats(path: str, caption: str, chat_ids=()):
    recipients = _telegram_recipient_ids(chat_ids)
    if not recipients:
        print(f"📩 OWNER NOTIFY (photo unavailable) | {caption}")
        return
    for chat_id in recipients:
        try:
            await _send_telegram_photo(path, caption, chat_id=chat_id)
        except Exception as exc:
            print(f"TELEGRAM PHOTO DELIVERY FAILED | chat={chat_id} | {type(exc).__name__}")


async def _notify_guest_order_approved(receipt: dict, review: dict, chat_id: str | None = None):
    recipients = _telegram_recipient_ids([chat_id] if chat_id else [])
    _schedule_courier_submission(
        str(receipt.get("id")),
        extra_chat_ids=[chat_id] if chat_id else [],
    )
    message = _guest_approval_confirmation(receipt, review)
    await _notify_telegram_chats(message, recipients)
    order = review.get("order") or {}
    bag_id = order.get("bag_id") or receipt.get("bag_id")
    if bag_id and recipients:
        try:
            bags = db.get_bags_by_ids([str(bag_id)])
            bag = bags[0] if bags else None
            photo = (bag.get("photos") or [None])[0] if bag else None
            if photo:
                caption = f"👜 გაყიდული ჩანთა · შეკვეთა {receipt.get('id')}\n{order.get('bag_name') or bag.get('name') or ''}"
                for target in recipients:
                    try:
                        await _send_telegram_url_photo(photo, caption, chat_id=target)
                    except Exception as exc:
                        print(f"SOLD BAG PHOTO DELIVERY FAILED | chat={target} | {type(exc).__name__}")
        except Exception as exc:
            print("SOLD BAG PHOTO LOOKUP FAILED:", type(exc).__name__)


def _schedule_guest_approval_notice(receipt: dict, review: dict, chat_id: str | None = None):
    try:
        task = asyncio.get_running_loop().create_task(
            _notify_guest_order_approved(receipt, review, chat_id)
        )
    except RuntimeError:
        print(f"GUEST APPROVAL NOTICE NOT SCHEDULED | order={receipt.get('id')}")
        return
    telegram_tasks.add(task)
    task.add_done_callback(_telegram_task_done)


courier_submission_tasks: dict[str, asyncio.Task] = {}


def _schedule_courier_submission(order_id: str, *, extra_chat_ids=()):
    key = str(order_id)
    existing = courier_submission_tasks.get(key)
    if existing and not existing.done():
        return
    try:
        task = asyncio.get_running_loop().create_task(
            submit_to_courier(key, extra_chat_ids=extra_chat_ids)
        )
    except RuntimeError:
        print(f"COURIER SUBMISSION NOT SCHEDULED | no event loop | order={key}")
        return
    courier_submission_tasks[key] = task
    telegram_tasks.add(task)

    def _finish_courier_submission(done_task):
        if courier_submission_tasks.get(key) is done_task:
            courier_submission_tasks.pop(key, None)
        _telegram_task_done(done_task)

    task.add_done_callback(_finish_courier_submission)


async def submit_to_courier(order_id, *, extra_chat_ids=()):
    recipients = _telegram_recipient_ids(extra_chat_ids)
    order = db.get_order(order_id)
    print(f"COURIER SUBMIT CHECK | id={order_id} | status={order and order.get('status')} | "
        f"pay={order and order.get('payment_method')} | submitted={order and order.get('courier_submitted')}")
    if not order or order.get("status") != "confirmed" or order.get("courier_submitted"):
        return
    if order.get("payment_method") not in ("courier", "transfer"):
        return
    payload = json.dumps({
        "name": order.get("client_name") or "",
        "phone": order.get("phone") or "",
        "address": order.get("address") or "",
        "payment_method": order["payment_method"],
        "total": float(order.get("total") or 0),
        "zone": COURIER_ZONE_BY_FEE.get(float(order.get("delivery_fee") or 0)),
    }, ensure_ascii=False)
    try:
        db.update_order(order_id, courier_submitted=True)   # ორმაგი გაგზავნისგან დაცვა
    except Exception as e:
        await _notify_telegram_chats(
            f"❌ Day Delivery-ზე ატვირთვა არ დაწყებულა: ბაზაში გაგზავნის მდგომარეობა ვერ ჩაიწერა "
            f"({repr(e)}). | შეკვეთა {order_id} | {order.get('client_name')}",
            recipients,
        )
        return
    try:
        proc = await asyncio.to_thread(
            subprocess.run, [sys.executable, "courier_submit.py", payload],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
            cwd=os.path.dirname(os.path.abspath(__file__)),
        )
        lines = (proc.stdout or "").strip().splitlines()
        res = json.loads(lines[-1]) if lines else {"ok": False, "error": (proc.stderr or "")[:-300]}
        if not isinstance(res, dict):
            raise ValueError("Day Delivery-ის სკრიპტმა არასწორი პასუხი დააბრუნა.")
    except Exception as e:
        # Timeout ან არასწორი პასუხი ტოვებს შედეგს გაურკვეველს; მონიშნული შეკვეთა
        # უცვლელი დარჩეს, რათა განმეორებითმა დადასტურებამ დუბლირება არ გამოიწვიოს.
        await _notify_telegram_chats(
            f"⚠️ Day Delivery-ზე ატვირთვის შედეგი ვერ დადასტურდა ({repr(e)}). "
            f"გადაამოწმე საიტზე შეკვეთა ხელახლა გაგზავნამდე | შეკვეთა {order_id} | "
            f"{order.get('client_name')} | {order.get('phone')}", recipients
        )
        return

    if res.get("uncertain"):
        caption = (
            f"⚠️ Day Delivery-ზე შეკვეთა სიაში ვერ დავადასტურე. ხელახლა გაგზავნამდე საიტზე გადაამოწმე | "
            f"ნომერი: {order_id} | {order.get('client_name')} | {res.get('error') or 'შედეგი გაურკვეველია'}"
        )
        shot = res.get("screenshot")
        if shot and os.path.exists(shot):
            await _send_photo_to_telegram_chats(shot, caption, recipients)
            print(f"📩 OWNER NOTIFY (unverified courier result) | order_id={order_id}")
        else:
            await _notify_telegram_chats(caption, recipients)
        return

    if res.get("ok"):
        caption = f"🚚 შეკვეთა Day Delivery-ზე ატვირთულია | ნომერი: {order_id} | {order.get('client_name')} | {res.get('city')}"
        shot = res.get("screenshot")
        if shot and os.path.exists(shot):
            await _send_photo_to_telegram_chats(shot, caption, recipients)
            print(f"📩 OWNER NOTIFY (photo) | {caption}")
        else:
            await _notify_telegram_chats(caption, recipients)
    else:
        try:
            db.update_order(order_id, courier_submitted=False)
        except Exception as e:
            await _notify_telegram_chats(
                f"❌ Day Delivery-ზე ატვირთვა ვერ მოხერხდა ({res.get('error') or 'უცნობი შეცდომა'}), "
                f"მაგრამ ბაზაში სტატუსის განახლება ვერ მოხერხდა ({repr(e)}). "
                f"შეკვეთის მდგომარეობა გადაამოწმე | ნომერი: {order_id}", recipients
            )
            return
        await _notify_telegram_chats(
            f"❌ Day Delivery-ზე ატვირთვა ვერ მოხერხდა ({res.get('error') or 'უცნობი შეცდომა'}). გააფორმე ხელით | "
            f"{order.get('client_name')} | {order.get('phone')} | {order.get('address')} | ჯამი {order.get('total')}", recipients
        )


async def _approve_order_review(review: dict):
    if review.get("source") == "guest":
        return
    _refresh_review_totals(review)
    if (review.get("order") or {}).get("bag_id") and not review.get("bag_selection_verified"):
        _clear_unconfirmed_bag_selection(review["psid"])
        await _ask_for_review_field(review, "bag")
        return
    missing = _review_missing_field(review)
    if missing:
        await _ask_for_review_field(review, missing)
        return
    if _transfer_waiting_for_receipt(review):
        await _send_telegram("გადარიცხვის შეკვეთა ელოდება სქრინს. სურათის მიღების შემდეგ დაადასტურე.")
        return
    order = review["order"]
    if order.get("payment_method") in ("courier", "transfer"):
        # ძველი, ჯერ კიდევ pending transfer-review-ებიც Telegram-ის თანხმობით დადასტურდეს.
        review["final_status"] = "confirmed"
    try:
        conversation = db.get_or_create_conversation(review["psid"])
        existing = db.get_order(review["existing_order_id"], review["psid"]) if review.get("existing_order_id") else None
        if not existing:
            existing = db.get_pending_order(review["psid"])
        if existing and existing.get("status") == "confirmed":
            review["state"] = "approved"
            review["order_id"] = existing["id"]
            _review_state_save(review)
            approved_order_ids.add(str(existing["id"]))
            pending_order_reviews.pop(review["review_id"], None)
            pending_review_by_psid.pop(review["psid"], None)
            await _send_telegram(f"ეს შეკვეთა უკვე დადასტურებულია. ნომერი: {existing['id']}")
            return
        if existing and existing.get("status") != "draft":
            raise RuntimeError(f"არსებული შეკვეთის მდგომარეობაა {existing.get('status')}.")
        if existing and existing.get("status") == "draft":
            db.update_order(
                existing["id"], bag_id=order["bag_id"], client_name=order["name"],
                address=order["address"], phone=order["phone"], delivery_fee=order["fee"],
                total=order["total"], payment_method=order.get("payment_method"),
            )
            saved_order = {**existing, "id": existing["id"]}
        else:
            saved_order = db.create_order(review["psid"], {
                "bag_id": order["bag_id"], "name": order["name"], "address": order["address"],
                "phone": order["phone"], "fee": order["fee"], "total": order["total"],
            }, order.get("payment_method"), "draft")
        if not saved_order:
            raise RuntimeError("ბაზამ შეკვეთის ნომერი არ დააბრუნა.")

        review["existing_order_id"] = saved_order["id"]
        _review_state_save(review)
        if review.get("final_status") == "confirmed":
            remaining = db.sell_bag(order["bag_id"])
            if remaining is None:
                await _send_telegram("შეკვეთის მონაცემები შენახულია, მაგრამ ჩანთა ამ დროს გაიყიდა. შეკვეთა draft-ად დარჩა და მარაგი არ დადასტურდა.")
                return
            db.update_order(
                saved_order["id"], status="confirmed",
                **_transfer_payment_fields(order.get("payment_method"), order["total"]),
            )
            saved_status = "confirmed"
            try:
                bags = db.get_bags_by_ids([str(order["bag_id"])])
                bag = bags[0] if bags else None
                bag_photo = (bag.get("photos") or [None])[0] if bag else None
                if bag_photo:
                    await _send_telegram_url_photo(
                        bag_photo,
                        f"👜 გაყიდული ჩანთა · შეკვეთა {saved_order['id']}\n{order.get('bag_name') or bag.get('name') or ''}",
                        chat_id=TELEGRAM_CHAT_ID,
                    )
            except Exception as e:
                print("SOLD BAG PHOTO SEND ERROR:", type(e).__name__)
            try:
                await submit_to_courier(saved_order["id"])
            except Exception as e:
                print("COURIER SUBMIT ERROR:", repr(e))
        else:
            saved_status = "draft"

        stage_warning = ""
        if saved_status == "confirmed":
            try:
                next_stage = "done"
                db.set_stage(review["psid"], next_stage)
            except Exception as e:
                print("APPROVED ORDER STAGE SAVE ERROR:", repr(e))
                stage_warning = " საუბრის ეტაპი ბაზაში ვერ განახლდა."

        review["state"] = "approved"
        review["order_id"] = saved_order["id"]
        review["awaiting_field"] = None
        _review_state_save(review)
        approved_order_ids.add(str(saved_order["id"]))
        pending_order_reviews.pop(review["review_id"], None)
        pending_review_by_psid.pop(review["psid"], None)
        # Day Delivery-ის ატვირთვა შეიძლება დიდხანს გაგრძელდეს. Human რეჟიმი
        # თავიდანვე წაკითხულ მნიშვნელობაზე არ დაყრდნობოდე; თანხმობის პასუხამდე ხელახლა შეამოწმე.
        conversation = db.get_or_create_conversation(review["psid"])
        customer_message_note = ""
        if (
            saved_status == "confirmed"
            and review.get("source") == "messenger"
            and conversation.get("mode") != "human"
        ):
            customer_replies = review.get("customer_replies") or flow.COURIER_CONFIRM
            try:
                await send_replies(review["psid"], customer_replies)
                for reply in customer_replies:
                    db.save_message(review["psid"], "bot", reply)
            except Exception as e:
                print("ORDER APPROVAL CUSTOMER MESSAGE ERROR:", repr(e))
                await _send_telegram(f"შეკვეთა შენახულია, მაგრამ კლიენტთან დადასტურების გაგზავნა ვერ მოხერხდა: {e}")
        elif saved_status == "confirmed" and review.get("source") == "messenger":
            customer_message_note = " | კლიენტისთვის ავტომატური შეტყობინება გამოტოვდა: ჩატი Human რეჟიმშია."
            print(f"ORDER APPROVAL CUSTOMER MESSAGE SKIPPED | mode=human | psid={review['psid']}")
        elif saved_status == "confirmed" and review.get("source") == "test":
            customer_message_note = " | დადასტურება/მადლობა სატესტო გვერდზე აისახება; რეალური Messenger-ის შეტყობინება არ იგზავნება."
        await _send_telegram(
            f"✅ შეკვეთა შენახულია. ნომერი: {saved_order['id']} | მდგომარეობა: {saved_status}"
            + customer_message_note
            + stage_warning
        )
    except Exception as e:
        print("ORDER APPROVAL SAVE ERROR:", repr(e))
        review["state"] = "pending"
        review["last_error"] = str(e)
        _review_state_save(review)
        await _send_telegram(f"❌ შეკვეთის დამატება ვერ მოხერხდა. მიზეზი: {e}\nმონაცემები შენახულია დასადასტურებელ მონახაზში. ბაზის პრობლემის გასწორების შემდეგ ისევ დააჭირე თანხმობას.")


def _review_final_status(payment_method: str | None, reserve_stock: bool = False) -> str:
    """Telegram-ში თანხმობა კურიერთან და გადარიცხვით შეკვეთებს ადასტურებს."""
    return "confirmed" if reserve_stock or payment_method in ("courier", "transfer") else "draft"


async def _review_or_update_order(
    psid: str,
    result: dict,
    source: str,
    customer_replies: list[str] | None = None,
) -> dict | None:
    plan = result.get("plan") or {}
    order = plan.get("order")
    if not order:
        return None
    pending_review_id = pending_review_by_psid.get(psid)
    if plan.get("save_draft") or pending_review_id:
        candidate = _order_candidate_from_result(result, psid=psid)
        if not candidate:
            return None
        return await _queue_order_review(
            psid,
            candidate,
            final_status=_review_final_status(plan.get("payment_method"), bool(plan.get("reserve_stock"))),
            source=source,
            customer_replies=customer_replies,
        )

    existing = db.get_pending_order(psid)
    if existing and (plan.get("payment_method") or plan.get("reserve_stock")):
        if str(existing.get("id")) not in approved_order_ids:
            candidate = _order_candidate_from_result(result, psid=psid)
            if candidate:
                return await _queue_order_review(
                    psid,
                    candidate,
                    final_status=_review_final_status(plan.get("payment_method"), bool(plan.get("reserve_stock"))),
                    source=source,
                    customer_replies=customer_replies,
                )
            return None
        return {"order_id": existing["id"], "saved": True}

    if plan.get("payment_method") or plan.get("reserve_stock"):
        candidate = _order_candidate_from_result(result, psid=psid)
        if candidate:
            return await _queue_order_review(
                psid,
                candidate,
                final_status=_review_final_status(plan.get("payment_method"), bool(plan.get("reserve_stock"))),
                source=source,
                customer_replies=customer_replies,
            )
    return None


async def _handle_telegram_callback(query: dict):
    message = query.get("message") or {}
    chat_id = str((message.get("chat") or {}).get("id", ""))
    callback_id = query.get("id")
    data = query.get("data") or ""
    if data.startswith("g:approve:"):
        review = pending_order_reviews.get(data.split(":")[-1])
        permitted = review and review.get("source") == "guest" and telegram_link(review["psid"].rsplit(":", 1)[0] + ":")[2] == chat_id
        if permitted:
            try:
                receipt = _approve_guest_review(review)
                _schedule_guest_approval_notice(receipt, review, chat_id)
            except HTTPException as exc:
                permitted = False
                try:
                    await _telegram_api("sendMessage", {"chat_id": chat_id, "text": exc.detail})
                except Exception as notice_error:
                    print("GUEST APPROVAL RETRY NOTICE ERROR:", type(notice_error).__name__)
            except Exception as exc:
                print("GUEST ORDER APPROVAL ERROR:", repr(exc))
                permitted = False
        if callback_id:
            await _telegram_api("answerCallbackQuery", {"callback_query_id": callback_id, "text": "დადასტურდა" if permitted else "შეკვეთა არაა ხელმისაწვდომი"})
        return
    if chat_id != TELEGRAM_CHAT_ID:
        if callback_id:
            await _telegram_api("answerCallbackQuery", {"callback_query_id": callback_id, "text": "ეს მოქმედება ავტორიზებული არ არის."})
        return
    if data in ("bot:pause", "bot:resume", "bot:status"):
        try:
            if data == "bot:pause":
                _set_global_bot_pause(True)
            elif data == "bot:resume":
                _set_global_bot_pause(False)
            status_text = _global_bot_status_text()
        except Exception as e:
            print("BOT PAUSE STATE SAVE ERROR:", repr(e))
            status_text = "❌ AI-ის მდგომარეობის შენახვა ვერ მოხერხდა."
        if callback_id:
            await _telegram_api("answerCallbackQuery", {"callback_query_id": callback_id, "text": status_text[:180]})
        await _send_telegram(status_text, _bot_control_keyboard())
        return
    if callback_id:
        await _telegram_api("answerCallbackQuery", {"callback_query_id": callback_id, "text": "მუშავდება…"})
    parts = data.split(":")
    if len(parts) < 3 or parts[0] != "or":
        return
    review = pending_order_reviews.get(parts[2])
    if not review or review.get("source") == "guest":
        await _send_telegram("ეს დასადასტურებელი მონახაზი აღარ არის აქტიური.")
        return
    action = parts[1]
    if action == "approve":
        await _approve_order_review(review)
    elif action == "edit":
        await _send_telegram("რომელი მონაცემის შეცვლა გინდა?", _review_edit_keyboard(review["review_id"]))
    elif action == "field" and len(parts) == 4:
        field = parts[3]
        if field not in ORDER_REVIEW_FIELD_LABELS:
            return
        await _ask_for_review_field(review, field)
    elif action == "zone" and len(parts) == 4:
        if _apply_review_field(review, "zone", parts[3]):
            _review_state_save(review)
            await _send_order_review(review, force=True)


async def _handle_telegram_message(message: dict):
    chat = message.get("chat") or {}
    chat_id = str(chat.get("id", ""))
    text = (message.get("text") or "").strip()
    if chat.get("type") == "private":
        pair = re.fullmatch(r"/start(?:@\w+)? hyena_([\w-]{32})", text)
        if pair:
            linked = connect_telegram(pair[1], chat_id)
            await _telegram_api("sendMessage", {"chat_id": chat_id, "text": (
                "Hyena დაკავშირებულია. დაბრუნდი იმავე ბრაუზერში და გამოცადე შეკვეთის დადასტურება."
                if linked else "ბმულის ვადა გასულია. ჩატში შექმენი ახალი ბმული."
            )})
            if linked:
                linked_visitors = {
                    review["psid"].rsplit(":", 1)[0] + ":"
                    for review in pending_order_reviews.values()
                    if review.get("source") == "guest"
                    and telegram_link(review["psid"].rsplit(":", 1)[0] + ":")[2] == chat_id
                }
                for linked_visitor in linked_visitors:
                    await _notify_linked_guest_reviews(linked_visitor, chat_id)
            return
    if chat_id != TELEGRAM_CHAT_ID or chat.get("type") != "private":
        return
    if not text:
        return

    control_command = re.match(r"^/(control|pause|pause_ai|resume|resume_ai|status)(?:@\w+)?(?:\s|$)", text, re.IGNORECASE)
    if control_command:
        command = control_command.group(1).casefold()
        if command == "control":
            await _send_telegram(
                "AI-ის მართვა: ღილაკით შეაჩერე ან განაახლე პასუხები. ბრძანებებიც მუშაობს: /pause, /resume, /status.",
                _bot_control_keyboard(),
            )
        elif command in ("pause", "pause_ai"):
            try:
                _set_global_bot_pause(True)
                response = "⏸️ AI შეჩერებულია. Messenger-ის კლიენტებს ბოტი აღარ უპასუხებს."
            except Exception as e:
                print("BOT PAUSE STATE SAVE ERROR:", repr(e))
                response = "❌ AI-ის შეჩერება ვერ მოხერხდა; მდგომარეობის შენახვა ვერ შევძელი."
            await _send_telegram(response, _bot_control_keyboard())
        elif command in ("resume", "resume_ai"):
            try:
                _set_global_bot_pause(False)
                response = "▶️ AI განახლებულია და Messenger-ის ახალ შეტყობინებებს უპასუხებს."
            except Exception as e:
                print("BOT PAUSE STATE SAVE ERROR:", repr(e))
                response = "❌ AI-ის განახლება ვერ მოხერხდა; მდგომარეობის შენახვა ვერ შევძელი."
            await _send_telegram(response, _bot_control_keyboard())
        else:
            await _send_telegram(_global_bot_status_text(), _bot_control_keyboard())
        return
    if text == "/start":
        return

    command = re.match(r"^/(approve|edit|set)\s+([a-f0-9]{6,16})(?:\s+(.+))?$", text, re.IGNORECASE)
    if command:
        action, review_id, remainder = command.groups()
        review = pending_order_reviews.get(review_id)
        if not review or review.get("source") == "guest":
            await _send_telegram("ამ კოდით აქტიური შეკვეთის მონახაზი ვერ მოიძებნა.")
            return
        if action.lower() == "approve":
            await _approve_order_review(review)
            return
        if action.lower() == "edit":
            await _send_telegram("რომელი მონაცემის შეცვლა გინდა?", _review_edit_keyboard(review_id))
            return
        field = review.get("awaiting_field")
        if not field or not remainder or not _apply_review_field(review, field, remainder):
            await _ask_for_review_field(review, field)
            return
        _review_state_save(review)
        await _send_order_review(review, force=True)
        return

    waiting = [r for r in pending_order_reviews.values() if r.get("state") == "collecting" and r.get("awaiting_field")]
    if len(waiting) == 1:
        review = waiting[0]
        field = review["awaiting_field"]
        if not _apply_review_field(review, field, text):
            await _ask_for_review_field(review, field)
            return
        _review_state_save(review)
        await _send_order_review(review, force=True)
        return
    if len(waiting) > 1:
        await _send_telegram("რამდენიმე შეკვეთას მონაცემები აკლია. პასუხში გამოიყენე /set და შესაბამისი შეკვეთის კოდი.")
        return

    awaiting_approval = [r for r in pending_order_reviews.values() if r.get("state") == "pending"]
    if text.lower() in ("ვეთანხმები", "თანახმა ვარ", "შეინახე", "შეინახეთ", "დავეთანხმე"):
        if len(awaiting_approval) == 1:
            await _approve_order_review(awaiting_approval[0])
        elif awaiting_approval:
            await _send_telegram("რამდენიმე შეკვეთა ელოდება თანხმობას. გამოიყენე თითოეული შეკვეთის ღილაკი ან /approve და მისი კოდი.")
        else:
            await _send_telegram("ახლა დასადასტურებელი შეკვეთა არ არის.")


async def _handle_telegram_update(update: dict):
    if update.get("callback_query"):
        await _handle_telegram_callback(update["callback_query"])
    elif update.get("message"):
        await _handle_telegram_message(update["message"])


def _restore_order_review_state():
    try:
        for review in db.get_order_review_states():
            if review.get("state") == "approved" and review.get("order_id"):
                approved_order_ids.add(str(review["order_id"]))
            if review.get("state") in ("pending", "collecting", "awaiting_screenshot") and review.get("review_id"):
                pending_order_reviews[review["review_id"]] = review
                pending_review_by_psid[review["psid"]] = review["review_id"]
    except Exception as e:
        print("ORDER REVIEW RESTORE ERROR:", repr(e))


async def _telegram_poll_loop():
    global telegram_update_offset
    while True:
        try:
            params = {"timeout": 25, "allowed_updates": json.dumps(["message", "callback_query"])}
            if telegram_update_offset is not None:
                params["offset"] = telegram_update_offset
            payload = await _telegram_api("getUpdates", params)
            for update in payload.get("result", []):
                try:
                    await _handle_telegram_update(update)
                except Exception as e:
                    print("TELEGRAM UPDATE ERROR:", repr(e))
                telegram_update_offset = max(telegram_update_offset or 0, int(update.get("update_id", 0)) + 1)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print("TELEGRAM POLLING ERROR:", repr(e))
            await asyncio.sleep(5)


@app.on_event("startup")
async def _start_telegram_polling():
    global telegram_poll_task
    _restore_order_review_state()
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID and (telegram_poll_task is None or telegram_poll_task.done()):
        telegram_poll_task = asyncio.create_task(_telegram_poll_loop())


@app.on_event("shutdown")
async def _stop_telegram_polling():
    global telegram_poll_task
    if telegram_poll_task and not telegram_poll_task.done():
        telegram_poll_task.cancel()
        try:
            await telegram_poll_task
        except asyncio.CancelledError:
            pass
    telegram_poll_task = None


# ---------------------------------------------------------------
# საერთო ლოგიკა: ერთი და იგივე Messenger-ისთვისაც და სატესტო გვერდისთვისაც
# ---------------------------------------------------------------
def photos_for(bag_ids: list) -> list[dict]:
    """თითო ჩანთის პირველი ფოტო: [{"name":..., "url":...}]"""
    ids: list[str] = []
    for i in bag_ids or []:
        if isinstance(i, str) and i not in ids:
            ids.append(i)
    if not ids:
        return []
    try:
        rows = db.get_bags_by_ids(ids)
    except Exception as e:
        print("PHOTO LOOKUP ERROR:", repr(e))
        return []
    return [{"name": r["name"], "url": r["photos"][0]} for r in rows if r.get("photos")]


async def run_ai(ad_id: str | None, history: list[dict], text: str, image_urls: list[str], stage: str | None, psid: str | None = None) -> dict:
    image_urls = image_urls[:MAX_CLIENT_IMAGES]
    if image_urls:
        catalog = db.get_ai_catalog_bags()  # archived ჩანთები კლიენტისთვის ხელმისაწვდომ კატალოგში აღარ შედის
        context = db.bags_to_text(catalog)
    else:
        # ტექსტური სახელის/აღწერის დამთხვევისთვის AI კატალოგის ყველა აქტიური
        # ჩანთა უნდა ჩანდეს, მათ შორის კონკრეტულ რეკლამას მიბმულის გარეთაც.
        catalog = db.get_ai_catalog_bags()
        context = db.bags_to_text(catalog)

    all_stock_request = _asks_for_all_stock_bags(text)
    review = pending_order_reviews.get(pending_review_by_psid.get(psid)) or {}
    if review.get("state") == "approved":
        review = {}
    result = flow.payment_reply(text, review) if stage == "summary_sent" and not image_urls else None
    verify_images = bool(image_urls and catalog and not all_stock_request)
    visual_matches = None
    if result is None:
        requests = [ask_ai(context, history, text or "", image_urls, catalog, stage)]
        if verify_images:
            requests.append(match_catalog_images(image_urls, catalog))
        # Leave time to return a retryable response before the proxy timeout.
        try:
            responses = await asyncio.wait_for(asyncio.gather(*requests), timeout=210)
            result = responses[0]
            visual_matches = responses[1] if verify_images else None
        except asyncio.TimeoutError:
            result = {"ai_unavailable": True, "reason": "პასუხის მიღებას დიდი დრო დასჭირდა. სცადე ხელახლა."}
    result["_input_has_image"] = bool(image_urls)
    if result.get("ai_unavailable") or (verify_images and visual_matches is None and not result["needs_human"]):
        return {
            "ai_unavailable": True,
            "client_note": text or "[კლიენტმა ფოტო გამოაგზავნა]",
            "reason": result.get("reason") or "ფოტოს შემოწმება დროებით ვერ მოხერხდა.",
        }

    locked_id = (review.get("order") or {}).get("bag_id")
    if (not image_urls and not stage and locked_id and review.get("bag_selection_verified")
            and "bag_id" in review.get("locked_fields", []) and not result["needs_human"]
            and result["order"]["status"] in ("collecting", "info_complete")
            and not result.get("wrong_bag_correction") and not _explicit_purchase_intent(text)
            and flow.is_recipient_reply(text, result["order"])):
        result["order"]["bag_id"] = locked_id
        result.update(matched_bag_ids=[], send_photos_of=[], show_bag_photo=False,
                      bag_reference_uncertain=False)

    rejection = bool(re.search(
        r"(?:\bარა\b\s*(?:,\s*)?(?:ეგ|ეს|ის).{0,18}(?:არა|არ არის|არ მინდა|არასწორ)|(?:ეგ|ეს|ის).{0,18}(?:არაა|არ არის|არ მინდა|სხვა)|სხვა ჩანთა.{0,16}(?:ვიგულისხმე|მინდოდა)|არასწორ(?:ი|ად))",
        text or "",
        re.IGNORECASE,
    ))
    recent_bag_reply = any(
        m.get("role") == "bot" and (
            "[ბოტმა გაუგზავნა ფოტო:" in (m.get("content") or "")
            or re.search(r"ჩანთ|მოდელ|ფერს|ფერი", m.get("content") or "", re.IGNORECASE)
        )
        for m in history[-8:]
    )
    if rejection and recent_bag_reply:
        result["wrong_bag_correction"] = True
        result["needs_human"] = False
        result["reason"] = ""
        result["replies"] = ["უკაცრავად, სწორად რომ ამოვიცნო, შეგიძლიათ ჩანთის ფოტო გამომიგზავნოთ? 💛"]
        result["matched_bag_ids"] = []
        result["send_photos_of"] = []
        result["show_bag_photo"] = False
        result["order"]["status"] = "none"
        result["order"]["bag_id"] = None
        result["awaiting_answer"] = True
        result["skipped_question"] = False

    # თუ მოდელმა გააზრებაში კონკრეტული კატალოგის ID ახსენა, მაგრამ სტრუქტურირებულ
    # matched_bag_ids ველში გამოტოვა, მაღალი დარწმუნებულობისას ID-ს ვამოწმებთ კატალოგში.
    price_question = bool(re.search(
        r"(?:ფას(?:ი|ის|ს|ზე|ები|ების)|ღირს|ღირებულ|რამდენი\s*(?:ლარ|ღირს|ჯდება)|\bprice\b|\bcost\b|how\s+much)",
        text or "",
        re.IGNORECASE,
    ))
    client_sent_photo_recently = bool(image_urls) or any(
        m.get("role") == "client"
        and "ფოტო გამოაგზავნა" in (m.get("content") or "").casefold()
        for m in history[-8:]
    )
    interest_terms = r"გაქვთ|გაქვტ|არის|მარაგ|მოგვეპოვ|ყიდ|იყიდ|შეძ|ავიღ|მინდა|ფას|ღირ|რამდენ"
    product_interest = bool(
        re.search(r"ჩანთ|bag|მოდელ", text or "", re.IGNORECASE)
        and re.search(interest_terms, text or "", re.IGNORECASE)
    )
    catalog_ids = {b["id"] for b in catalog or []}
    matched_ids = [i for i in result.get("matched_bag_ids", []) if isinstance(i, str) and i in catalog_ids]
    if (product_interest or price_question) and result.get("confidence", 0) >= CONFIDENCE_THRESHOLD:
        if not matched_ids:
            cited_ids = re.findall(
                r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
                result.get("thinking", ""),
            )
            matched_ids = [i for i in cited_ids if i in catalog_ids]
        if matched_ids:
            result["matched_bag_ids"] = matched_ids
            if price_question and client_sent_photo_recently:
                # კლიენტს ახლახან ჩანთის ფოტო აქვს გამოგზავნილი — იგივე ჩანთის
                # ფოტოს ბოტი მეორედ აღარ მიაყოლებს.
                result["show_bag_photo"] = False
                result["send_photos_of"] = []
            else:
                # ტექსტურ ფასის კითხვას დამთხვევილი ჩანთის ფოტო მივაყოლოთ.
                result["show_bag_photo"] = True

    retry_photo_selection = (
        len(image_urls) == 1 and not stage and not result["needs_human"]
        and (_waiting_for_bag(history) or result.get("purchase_intent") or _explicit_purchase_intent(text))
    )
    image_match_conflict = False
    if image_urls and not all_stock_request:
        order = result.setdefault("order", {})
        selected_ids = list(dict.fromkeys(matched_ids))
        order_bag_id = order.get("bag_id")
        if order_bag_id:
            if order_bag_id not in catalog_ids:
                selected_ids.append(str(order_bag_id))
            elif order_bag_id not in selected_ids:
                selected_ids.append(order_bag_id)

        verified_rows = visual_matches or []
        visual_ids = [
            row["bag_id"] for row in verified_rows
            if row.get("bag_id") in catalog_ids
            and row.get("confidence", 0) >= CONFIDENCE_THRESHOLD
        ]
        visual_confidence = min(
            (row.get("confidence", 0) for row in verified_rows), default=0.0
        )
        visual_ok = (
            len(verified_rows) == len(image_urls)
            and all(row.get("bag_id") in catalog_ids and row.get("confidence", 0) >= CONFIDENCE_THRESHOLD
                    for row in verified_rows)
            and len(visual_ids) == len(image_urls)
        )
        selected_ids = list(dict.fromkeys(selected_ids))
        model_ok = not selected_ids or set(selected_ids) == set(visual_ids)
        if not visual_ok or not model_ok:
            image_match_conflict = True
            result["needs_human"] = True
            result["reason"] = "კლიენტის ფოტოზე ჩანთის დამთხვევა კატალოგთან დამოუკიდებლად ვერ დადასტურდა."
            result["bag_reference_uncertain"] = True
            result["matched_bag_ids"] = []
            result["send_photos_of"] = []
            result["show_bag_photo"] = False
            order["status"] = "none"
            order["bag_id"] = None
            result["replies"] = []
            result["awaiting_answer"] = False
            print(
                "IMAGE MATCH CHECK | decision=handoff | "
                f"model={selected_ids} | visual={visual_ids} | "
                f"visual_confidence={visual_confidence:.2f}"
            )
        else:
            verified_ids = list(dict.fromkeys(visual_ids))
            result["matched_bag_ids"] = verified_ids
            result["bag_reference_uncertain"] = False
            if order.get("status") in ("collecting", "info_complete") and not order.get("bag_id") and len(verified_ids) == 1:
                order["bag_id"] = verified_ids[0]
            model_confidence = float(result.get("confidence") or 0)
            result["confidence"] = min(
                visual_confidence,
                model_confidence if model_confidence >= CONFIDENCE_THRESHOLD else visual_confidence,
            )
            print(
                "IMAGE MATCH CHECK | decision=confirmed | "
                f"bag_ids={verified_ids} | confidence={result['confidence']:.2f}"
            )

    # ტექსტური ჩანთის დამთხვევა მხოლოდ მაღალი დარწმუნებულობისას გამოიყენება.
    matched_ids = [i for i in result.get("matched_bag_ids", []) if isinstance(i, str)]
    if result.get("show_bag_photo") and matched_ids and result.get("confidence", 0) >= CONFIDENCE_THRESHOLD:
        result["send_photos_of"] = list(dict.fromkeys(
            [i for i in (result.get("send_photos_of") or []) if isinstance(i, str)] + matched_ids
        ))
    elif (result.get("show_bag_photo") or result.get("bag_reference_uncertain")) and not all_stock_request:
        result["bag_reference_uncertain"] = True
        result["matched_bag_ids"] = []
        result["send_photos_of"] = []
        result["replies"] = ["რომელი ჩანთა იგულისხმეთ? თუ ფოტოს ან მოდელის სახელს მომწერთ, ზუსტად შეგიმოწმებთ 💛"]
        result["order"]["status"] = "none"
        result["order"]["bag_id"] = None
        result["awaiting_answer"] = True

    # გაყიდული საწყისი ჩანთის ფოტოს არ ვუგზავნით, როცა სხვა ფერებს ვთავაზობთ.
    catalog_by_id = {b["id"]: b for b in catalog or []}
    referenced_sold_out = any(
        (bag := catalog_by_id.get(bag_id)) is not None
        and (float(bag.get("stock") or 0) <= 0 or bag.get("status") == "sold_out")
        for bag_id in result.get("matched_bag_ids", [])
        if isinstance(bag_id, str)
    )
    if referenced_sold_out:
        available_photo_ids = []
        for bag_id in result.get("send_photos_of", []):
            bag = catalog_by_id.get(bag_id) if isinstance(bag_id, str) else None
            if bag and float(bag.get("stock") or 0) > 0 and bag.get("status") != "sold_out":
                if bag_id not in available_photo_ids:
                    available_photo_ids.append(bag_id)
        if available_photo_ids:
            result["send_photos_of"] = available_photo_ids
    elif image_urls and not all_stock_request and not image_match_conflict:
        # მომხმარებელს ჩანთის ფოტო უკვე გამოგზავნილი აქვს; მარაგში მყოფი ნივთის
        # ხელახლა გაგზავნა სხვა კატალოგის ფოტოსთან აღრევას იწვევს.
        result["send_photos_of"] = []
        result["show_bag_photo"] = False

    # ფართო კატალოგის მოთხოვნაზე ყველა აქტიური, მარაგში მყოფი ჩანთა გავგზავნოთ.
    # ეს არჩევანი პირდაპირ კატალოგის მარაგსა და სტატუსს ეყრდნობა და არ არის დამოკიდებული
    # AI-ის მიერ შერჩეულ ID-ებზე ან იმაზე, ჩანთის ფოტო რეკლამისთვის იყო თუ არა შეცვლილი.
    if all_stock_request and not result["needs_human"]:
        available_stock_ids = []
        for bag in catalog or []:
            try:
                in_stock = float(bag.get("stock") or 0) > 0
            except (TypeError, ValueError):
                in_stock = False
            if in_stock and bag.get("status") == "active" and bag.get("id"):
                available_stock_ids.append(bag["id"])
        result["bag_reference_uncertain"] = False
        result["send_photos_of"] = available_stock_ids
        result["show_bag_photo"] = bool(available_stock_ids)
        result["matched_bag_ids"] = []
        if result["order"].get("status") != "info_complete" and not result.get("purchase_intent"):
            result["replies"] = (
                ["აი, მარაგში არსებული ჩანთები 💛"]
                if available_stock_ids else ["ამჟამად მარაგში ჩანთები აღარ გვაქვს 💛"]
            )

    # A purchase selected from an image must have one high-confidence catalog
    # match, and any model-selected bag_id must agree with that exact match.
    unsafe_image_order = False
    if image_urls and not all_stock_request:
        image_matches = list(dict.fromkeys(
            item for item in (result.get("matched_bag_ids") or [])
            if isinstance(item, str) and item in catalog_ids
        ))
        order = result.setdefault("order", {})
        image_order_intent = bool(
            result.get("purchase_intent")
            or order.get("bag_id")
            or order.get("status") in ("collecting", "info_complete")
        )
        match_is_uncertain = not image_matches or result.get("confidence", 0) < CONFIDENCE_THRESHOLD
        selection_conflicts = image_order_intent and (
            len(image_matches) != 1
            or (order.get("bag_id") and order.get("bag_id") != image_matches[0])
        )
        if not image_match_conflict and (match_is_uncertain or selection_conflicts):
            result["needs_human"] = True
            result["bag_reference_uncertain"] = True
            result["reason"] = (result.get("reason") or "") + (
                f" | ფოტოს ჩანთა ერთმნიშვნელოვნად ვერ დადასტურდა ({result.get('confidence')})"
            )
            if image_order_intent:
                unsafe_image_order = True
                order["status"] = "none"
                order["bag_id"] = None
                result["matched_bag_ids"] = []
                result["send_photos_of"] = []
                result["replies"] = []
                result["awaiting_answer"] = True

    # შეკვეთის ლოგიკა (ჯამი, საკურიერო, გადახდა): ამას კოდი წყვეტს და არა AI
    if image_match_conflict and retry_photo_selection:
        _request_bag_again(result, "რომელი ჩანთის შეძენა გსურთ? გთხოვთ, მომწეროთ მოდელი და ფერი ან გამომიგზავნოთ უფრო მკაფიო ფოტო 💛")
        unsafe_image_order = False
    bags_by_id = {}
    selection = _purchase_selection(result, catalog_by_id, review, text, history, stage, all_stock_request)
    flow.preserve_recipient(result, review, stage, history, text)
    if selection:
        prompt = flow.recipient_prompt(result["order"])
        if prompt:
            result["replies"] = [prompt]
            if not _price_already_sent(history, selection):
                result["replies"].insert(0, f"ამ მოდელის ფასია {flow.money(selection['price'])} ლარი 💛")
            result["awaiting_answer"] = True
            result["skipped_question"] = False
        elif result["order"].get("delivery_zone") in flow.FEES:
            result["order"]["status"] = "info_complete"
    if (not image_urls and review.get("state") != "approved" and review.get("bag_selection_verified")
            and not result.get("wrong_bag_correction") and not result.get("bag_reference_uncertain")
            and result["order"]["status"] in ("collecting", "info_complete") and not result["order"].get("bag_id")
            and not result.get("matched_bag_ids")):
        result["order"]["bag_id"] = review["order"].get("bag_id")
    if result["order"]["status"] == "info_complete" and not result["needs_human"]:
        order = result["order"]
        if not order.get("bag_id") and len(result["matched_bag_ids"]) == 1 and result["confidence"] >= CONFIDENCE_THRESHOLD:
            order["bag_id"] = result["matched_bag_ids"][0]
        bag = catalog_by_id.get(order.get("bag_id"))
        if not bag or bag.get("status") != "active" or int(bag.get("stock") or 0) <= 0:
            _request_bag_again(result, AUTO_PURCHASE_PROMPT if not bag else "ეს ჩანთა აღარ არის მარაგში. სხვა მოდელის შერჩევა გსურთ? 💛")
            stage = None
        else:
            bags_by_id = catalog_by_id
    plan = flow.plan(result, stage, bags_by_id)
    result["plan"] = plan
    result["needs_human"] = bool(result.get("needs_human") or plan["needs_human"])
    result["reason"] = plan["reason"] or result["reason"]
    result["replies"] = plan["replies"]
    if unsafe_image_order:
        result["replies"] = []

    photos = []
    if not result["needs_human"] and (not plan["overrode"] or result.get("show_bag_photo")):
        photos = photos_for(result["send_photos_of"])
    result["photos"] = photos

    # ისტორიაში შესანახი ტექსტები (რომ AI-მ მომავალში იცოდეს რა მოხდა)
    note = text or ""
    if image_urls:
        names = []
        if catalog:
            names = [b["name"] for b in catalog if b["id"] in result["matched_bag_ids"]]
        if names and not result["needs_human"]:
            tag = f"[კლიენტმა {len(image_urls)} ფოტო გამოაგზავნა; ამოცნობილია: {', '.join(names)}]"
        else:
            tag = f"[კლიენტმა {len(image_urls)} ფოტო გამოაგზავნა; ჩანთა ვერ დადგინდა]"
        note = (note + " " + tag).strip()
    result["client_note"] = note or "[კლიენტმა ფოტო გამოაგზავნა]"

    bot_notes = list(result["replies"])
    if len(result["matched_bag_ids"]) == 1 and result["confidence"] >= CONFIDENCE_THRESHOLD:
        priced_bag = catalog_by_id.get(result["matched_bag_ids"][0])
        if priced_bag and priced_bag["status"] == "active":
            for index, reply in enumerate(bot_notes):
                if _quotes_price(reply, priced_bag):
                    bot_notes[index] += "\n" + _price_note(priced_bag)
    if photos:
        photo_tag = "[ბოტმა გაუგზავნა ფოტო: " + ", ".join(p["name"] for p in photos) + "]"
        if bot_notes:
            bot_notes[-1] += "\n" + photo_tag
        else:
            bot_notes = [photo_tag]
    result["bot_notes"] = bot_notes
    return result


def _sent_bot_notes(result: dict, replies: list[str]) -> list[str]:
    # Only retain private price/photo annotations for messages actually sent.
    notes = []
    for note in result["bot_notes"]:
        plain = note.split("\n[ბოტმა გაუგზავნა ფოტო:", 1)[0].split("\n[[BAG_PRICE:", 1)[0]
        if plain in replies or note.startswith("[ბოტმა გაუგზავნა ფოტო:"):
            notes.append(note)
    return notes


def escalate(psid: str, reason: str, text: str = "", has_photo: bool = False):
    db.set_mode(psid, "human")
    cancel_followup(psid)
    print(f"ESCALATE to owner | psid={psid} | reason={reason} | msg={text} | photo={has_photo}")
    notify_owner(f"ბოტი ჩუმდება, შენ უპასუხე | psid={psid} | მიზეზი: {reason} | კლიენტი: {text} | ფოტო: {has_photo}")


# ---------------------------------------------------------------
# უპასუხო კითხვის შეხსენება
# ლოგიკა: ბოტმა კითხვა დასვა, კლიენტმა სხვა რამე დაწერა და ბოტმა მას უპასუხა.
# FOLLOWUP_DELAY წმ-ში ჩუმადაა -> კითხვა ერთხელ მეორდება სხვა სიტყვებით.
# კიდევ FOLLOWUP_DELAY წმ-ში ჩუმადაა -> შეტყობინება მფლობელს.
# თუ კლიენტი საერთოდ არაფერს წერს (სხვა რამეზე არ დაუწერია), ბოტი არაფერს წერს და ელოდება.
# ---------------------------------------------------------------
class Followup:
    def __init__(self):
        self.task: asyncio.Task | None = None
        self.reminded = False


followups: dict[str, Followup] = {}


manual_pause_tasks: dict[str, asyncio.Task] = {}
MANUAL_PAUSE_RE = re.compile(r"\[\[OWNER_PAUSE_UNTIL:(\d+)\]\]")


def manual_pause_until(psid: str) -> int | None:
    for message in reversed(db.get_history(psid, limit=500)):
        match = MANUAL_PAUSE_RE.search(message.get("content") or "")
        if match:
            return int(match.group(1))
    return None


def pause_for_manual_reply(psid: str):
    old = manual_pause_tasks.get(psid)
    if old and not old.done():
        old.cancel()
    manual_pause_tasks[psid] = asyncio.create_task(_resume_after_manual_pause(psid))


async def _resume_after_manual_pause(psid: str):
    try:
        await asyncio.sleep(60 * 60)
        conv = db.get_or_create_conversation(psid)
        expires_at = manual_pause_until(psid)
        if conv["mode"] == "human" and expires_at and time.time() >= expires_at:
            db.set_mode(psid, "bot")
        manual_pause_tasks.pop(psid, None)
        print(f"AI RESUMED after one-hour owner pause | psid={psid}")
    except asyncio.CancelledError:
        return
    except Exception as e:
        print("OWNER PAUSE RESUME ERROR:", repr(e))


def cancel_followup(psid: str):
    f = followups.get(psid)
    if f and f.task and not f.task.done() and f.task is not asyncio.current_task():
        f.task.cancel()


def schedule_followup(psid: str, kind: str):
    """kind: "remind" (ხელახალი კითხვა) ან "notify" (შეტყობინება მფლობელს)"""
    f = followups.setdefault(psid, Followup())
    cancel_followup(psid)
    f.task = asyncio.create_task(_followup_fire(psid, kind))


async def _followup_fire(psid: str, kind: str):
    try:
        await asyncio.sleep(FOLLOWUP_DELAY)
    except asyncio.CancelledError:
        return
    try:
        if GLOBAL_BOT_PAUSED:
            return
        conv = db.get_or_create_conversation(psid)
        if conv["mode"] == "human":
            return
        p = pending.get(psid)
        if p and (p.texts or p.images or p.busy):
            return  # კლიენტმა ახალი მესიჯი დაწერა

        if kind == "notify":
            notify_owner(f"კლიენტი არ პასუხობს ბოტის კითხვას შეხსენების შემდეგაც | psid={psid} | შეამოწმე ჩატი")
            return

        stage = conv.get("order_stage")
        history = db.get_history(psid)
        res = await ask_followup(history, stage)
        if GLOBAL_BOT_PAUSED:
            return
        if not res or res["needs_human"] or not res["reply"]:
            notify_owner(f"ბოტმა ვერ შეადგინა შეხსენება | psid={psid} | შეამოწმე ჩატი")
            return

        followups[psid].reminded = True
        await send_replies(psid, [res["reply"]], stop_if_globally_paused=True)
        if GLOBAL_BOT_PAUSED:
            return
        db.save_message(psid, "bot", res["reply"])
        print(f"FOLLOWUP SENT | psid={psid} | thinking={res['thinking']}")
        schedule_followup(psid, "notify")
    except Exception as e:
        print("FOLLOWUP ERROR:", repr(e))


# ---------------------------------------------------------------
# გადახდის სქრინი
# ---------------------------------------------------------------
ORDER_CONFIRMATION_PHRASES = (
    "თქვენი შეკვეთა დადასტურებულია",
    "თქვენი შეკვეთა დადასტურდა",
    "თქვენი შეკვეთა დავადასტურე",
    "შეკვეთას ვადასტურებ",
    "დადასტურებულია",
    "დადასტურდა",
    "დავადასტურე",
)


def is_order_confirmation(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", (text or "").lower()).strip()
    if "?" in normalized or re.search(
        r"არ\s+(?:არის\s+)?დადასტურებულ(?:ი|ა)|არ\s+დადასტურებულა|"
        r"არ\s+დამიდასტურებია|ვერ\s+დავადასტურე",
        normalized,
    ):
        return False
    return any(phrase in normalized for phrase in ORDER_CONFIRMATION_PHRASES)


async def confirm_transfer_order(
    psid: str,
    *,
    notify: bool = True,
    order_id: str | None = None,
    history_override: list[dict] | None = None,
) -> dict:
    """არსებულ, Telegram-ში დამტკიცებულ შეკვეთას ადასტურებს; უცნობი შეკვეთა განხილვაზე გადადის."""
    def report(text: str):
        if notify:
            notify_owner(text)

    conv = db.get_or_create_conversation(psid)
    order = db.get_order(order_id, psid) if order_id else db.get_latest_order(psid)
    if order and order.get("status") in ("confirmed", "delivered"):
        if order.get("payment_method") == "transfer" and not order.get("payment_received_at"):
            received_amount = round(float(order.get("total") or 0), 2)
            payment_fields = {
                "payment_received_at": datetime.now(timezone.utc).isoformat(),
                "payment_received_amount": received_amount,
                "payment_received_by": "messenger_owner_confirmation",
            }
            if order.get("item_price_snapshot") is None:
                payment_fields["item_price_snapshot"] = round(
                    max(0.0, received_amount - float(order.get("delivery_fee") or 0)), 2
                )
            if order.get("item_cost_snapshot") is None and order.get("bag_id"):
                try:
                    inventory_rows = (
                        db.sb.table("business_inventory")
                        .select("purchase_cost,shipping_cost,customs_cost,other_unit_cost")
                        .eq("public_bag_id", order["bag_id"])
                        .is_("deleted_at", "null")
                        .limit(1)
                        .execute()
                        .data
                        or []
                    )
                    if inventory_rows:
                        cost = inventory_rows[0]
                        payment_fields["item_cost_snapshot"] = round(sum(
                            float(cost.get(field) or 0)
                            for field in ("purchase_cost", "shipping_cost", "customs_cost", "other_unit_cost")
                        ), 2)
                except Exception as exc:
                    print("TRANSFER PAYMENT COST SNAPSHOT ERROR:", repr(exc))
            db.update_order(order["id"], **payment_fields)
        message = f"ეს შეკვეთა უკვე დადასტურებულია | შეკვეთის ნომერი: {order['id']}"
        report(message)
        return {
            "ok": True, "status": "confirmed", "message": message,
            "order_id": order["id"], "payment_method": order.get("payment_method"),
        }

    if not order:
        history = history_override if history_override is not None else db.get_history(psid)
        try:
            candidate = await recover_order_from_history(psid, history)
            review = await _queue_order_review(
                psid,
                candidate,
                final_status="confirmed",
                source="test" if psid.startswith("browser-test:") else "messenger",
                reason="მფლობელის დადასტურება მიღებულია, მაგრამ შეკვეთა ჯერ Telegram-ში დასამტკიცებელია.",
            )
            message = f"შეკვეთა Telegram-ში შესამოწმებლად გაიგზავნა. კოდი: {review['review_id']}. ბაზაში ჯერ არ შენახულა."
            return {"ok": True, "status": "awaiting_owner_approval", "message": message, "review_id": review["review_id"]}
        except Exception as e:
            message = f"შეკვეთა ისტორიიდან ვერ აღდგა: {e}"
            report(f"❌ {message} | psid={psid}")
            return {"ok": False, "status": "order_not_found", "message": message}

    if order.get("status") == "draft" and str(order.get("id")) not in approved_order_ids:
        history = history_override if history_override is not None else db.get_history(psid)
        try:
            candidate = await recover_order_from_history(psid, history)
        except Exception:
            candidate = {}
        existing_fee = float(order.get("delivery_fee") or 0)
        inferred_zone = {7.0: "tbilisi", 8.0: "city", 10.0: "village"}.get(existing_fee)
        fallback = {
            # A legacy draft's stored bag_id may be the same unverified AI
            # choice that caused the original mismatch. Reconfirm it explicitly.
            "bag_id": None,
            "name": order.get("client_name"),
            "phone": order.get("phone"),
            "address": order.get("address"),
            "zone": inferred_zone,
            "payment_method": order.get("payment_method"),
            "fee": existing_fee,
            "total": float(order.get("total") or 0),
            "bag_name": None,
        }
        candidate = {**fallback, **{key: value for key, value in candidate.items() if value is not None}}
        review = await _queue_order_review(
            psid,
            candidate,
            final_status="confirmed",
            source="test" if psid.startswith("browser-test:") else "messenger",
            reason="ეს მონახაზი ჯერ არ არის დამტკიცებული Telegram-ში.",
        )
        review["existing_order_id"] = order["id"]
        if review["order"].get("bag_id") == order.get("bag_id") and review["order"].get("zone") == inferred_zone:
            review["fee_override"] = existing_fee
            review["total_override"] = float(order.get("total") or 0)
        _refresh_review_totals(review)
        await _send_order_review(review, force=True)
        return {
            "ok": True,
            "status": "awaiting_owner_approval",
            "message": f"შეკვეთა Telegram-ში შესამოწმებლად გაიგზავნა. კოდი: {review['review_id']}. სანამ არ დაეთანხმები, მარაგი არ შეიცვლება.",
            "review_id": review["review_id"],
        }

    if order.get("status") != "draft" or not order.get("bag_id"):
        message = f"შეკვეთა ვერ დადასტურდა: მიმდინარე მდგომარეობაა „{order.get('status')}“; მოსალოდნელი იყო draft."
        report(f"{message} | psid={psid} | order_id={order['id']}")
        return {"ok": False, "status": "invalid_status", "message": message}

    message = "შეკვეთა ჯერ დადასტურებული განხილვით არ არის. მარაგი არ შეცვლილა; შეკვეთა თავიდან უნდა გადამოწმდეს."
    report(f"{message} | psid={psid} | order_id={order['id']}")
    return {"ok": False, "status": "awaiting_owner_approval", "message": message, "order_id": order["id"]}


async def handle_screenshot_stage(psid: str, text: str, images: list[str]):
    """სქრინს ინახავს და მფლობელს ამოწმებინებს გადარიცხვის შეკვეთაზე."""
    db.save_message(psid, "client", (text + " " if text else "") + "[კლიენტმა გადახდის სქრინი გამოაგზავნა]", images[0])
    review = pending_order_reviews.get(pending_review_by_psid.get(psid))
    if review and review.get("source") == "messenger" and review["order"].get("payment_method") == "transfer":
        review["transfer_receipt_received"] = True
        review["reason"] = "გადარიცხვის სქრინი მიღებულია. გადაამოწმე Messenger-ში და მხოლოდ შემდეგ დაადასტურე."
        _review_state_save(review)
        cancel_followup(psid)
        await _send_order_review(review, force=True)
        return
    order = db.get_latest_order(psid)
    if not order or order.get("status") not in ("draft", "confirmed") or order.get("payment_method") != "transfer":
        db.set_mode(psid, "human")
        cancel_followup(psid)
        review_id = pending_review_by_psid.get(psid)
        if review_id:
            notify_owner(f"💳 სქრინი მოვიდა, მაგრამ შეკვეთა ჯერ Telegram-ში დასადასტურებელია. კოდი: {review_id} | psid={psid}")
        else:
            notify_owner(f"💳 სქრინი მოვიდა, მაგრამ შესაბამისი შეკვეთა ვერ მოიძებნა | psid={psid}")
        return
    db.set_mode(psid, "human")
    cancel_followup(psid)
    if order.get("status") == "confirmed":
        notify_owner(
            f"💳 გადახდის სქრინი მოვიდა. შეკვეთა Telegram-ში უკვე დადასტურებულია და Day Delivery-ზე გაგზავნის მცდელობა შესრულებულია; "
            f"გადაამოწმე გადახდა, ხელახლა ატვირთვა არ არის საჭირო | psid={psid} | შეკვეთა {order.get('id')} | "
            f"{order.get('client_name')} | {order.get('phone')}"
        )
        return
    notify_owner(
        f"💳 გადახდის სქრინი მოვიდა. გადაამოწმე Messenger-ში და დადასტურების შემთხვევაში კლიენტს Messenger Page-ით გაუგზავნე ტექსტი "
        f"«შეკვეთა დადასტურებულია» | psid={psid} | {order.get('client_name')} | {order.get('phone')} | "
        f"{order.get('address')} | ჯამი {order.get('total')}. დადასტურებამდე მარაგი არ შემცირდება."
    )


async def process_batch(psid: str, texts: list[str], images: list[str], ad_id: str | None, attempt: int = 0):
    """კლიენტის (30-60 წამის განმავლობაში დაგროვილი) შეტყობინებების დამუშავება."""
    text = "\n".join(texts)
    conv = db.get_or_create_conversation(psid, ad_id)
    stage = conv.get("order_stage")

    if stage in ("awaiting_screenshot", "awaiting_owner_approval") and images:
        await handle_screenshot_stage(psid, text, images)
        return

    if conv["mode"] == "human":  # ლოდინის დროს შენ უკვე უპასუხე
        db.save_message(psid, "client", text or "[კლიენტმა ფოტო გამოაგზავნა]", images[0] if images else None)
        return

    media_reason = _owner_media_request_reason(text)
    if media_reason:
        db.save_message(psid, "client", text or "[კლიენტმა ფოტო გამოაგზავნა]", images[0] if images else None)
        escalate(psid, media_reason, text, bool(images))
        return

    if GLOBAL_BOT_PAUSED:
        db.save_message(psid, "client", text or "[კლიენტმა ფოტო გამოაგზავნა]", images[0] if images else None)
        print(f"GLOBAL AI PAUSED | customer message stored without reply | psid={psid}")
        return

    # შეკვეთის დადასტურების ან სქრინის მოთხოვნის მერე: მადლობას კოდი პასუხობს, AI-ს გარეშე (რომ არაფერი გაიმეოროს)
    if stage in ("awaiting_screenshot", "done") and not images and flow.is_thanks(text):
        db.save_message(psid, "client", text)
        await send_replies(psid, [flow.THANKS_REPLY])
        db.save_message(psid, "bot", flow.THANKS_REPLY)
        return

    history = db.get_history(psid)  # მთელი წინა საუბარი
    result = await run_ai(conv.get("ad_id"), history, text, images, stage, psid)
    if GLOBAL_BOT_PAUSED:
        db.save_message(psid, "client", result.get("client_note") or text or "[კლიენტმა ფოტო გამოაგზავნა]", images[0] if images else None)
        print(f"GLOBAL AI PAUSED during generation | customer message stored without reply | psid={psid}")
        return
    if result.get("ai_unavailable"):
        if attempt < AI_RETRY_LIMIT:
            print(f"AI UNAVAILABLE, retry {attempt + 1}/{AI_RETRY_LIMIT} in {AI_RETRY_WAIT}s | psid={psid}")
            await asyncio.sleep(AI_RETRY_WAIT)
            await process_batch(psid, texts, images, ad_id, attempt + 1)
            return
        db.save_message(psid, "client", result["client_note"], images[0] if images else None)
        notify_owner(
            f"AI დროებით მიუწვდომელია (Google-ის სერვერი გადატვირთულია). კლიენტს პასუხი ვერ გავეცი, "
            f"ბოტი ჩართული დარჩა. შეამოწმე ჩატი | psid={psid} | კლიენტი: {text}"
        )
        return
    db.save_message(psid, "client", result["client_note"], images[0] if images else None)
    print(f"AI THINKING | psid={psid} | {result.get('thinking')}")

    if result.get("wrong_bag_correction"):
        _clear_unconfirmed_bag_selection(psid)
    candidate = _candidate_or_clarify(result, text, psid, stage)
    alerts = []
    if result.get("purchase_intent"):
        alerts.append("კლიენტს ჩანთის ყიდვა უნდა")
    if result.get("bag_reference_uncertain"):
        alerts.append("ჩანთის სახელის/აღწერის შესაბამისობაში დარწმუნებული არ ვარ")
    if result.get("wrong_bag_correction"):
        alerts.append("კლიენტმა უარყო ჩანთის ამოცნობა; სთხოვე/ელოდე ფოტოს")
    if alerts and not candidate:
        notify_owner(f"{' | '.join(alerts)} | psid={psid} | კლიენტი: {text}")

    if result["needs_human"]:
        if candidate:
            try:
                # რეჟიმი Telegram-ის review შეტყობინების გაგზავნამდე ჩაიწეროს,
                # რათა სწრაფმა დამტკიცებამ Human წესს გვერდი არ აუაროს.
                db.set_mode(psid, "human")
                cancel_followup(psid)
                final_status = _review_final_status(candidate.get("payment_method"))
                await _queue_order_review(
                    psid,
                    candidate,
                    final_status=final_status,
                    source="messenger",
                    reason=result["reason"],
                    customer_replies=(
                        flow.COURIER_CONFIRM
                        if candidate.get("payment_method") in ("courier", "transfer") else None
                    ),
                )
                print(f"ORDER REVIEW REQUIRED | psid={psid} | {result['reason']}")
            except Exception as e:
                print("ORDER REVIEW QUEUE ERROR:", repr(e))
                escalate(psid, f"შეკვეთის Telegram-ში გაგზავნა ვერ მოხერხდა: {e}", text, bool(images))
        else:
            escalate(psid, result["reason"], text, bool(images))
        return

    p = result["plan"]
    o = p["order"]
    if candidate and not o and result["order"]["status"] == "collecting":
        await _queue_order_review(psid, candidate, collecting_only=True)
    order_review_result = None
    if o and (p["save_draft"] or p["reserve_stock"] or p["payment_method"]):
        try:
            order_review_result = await _review_or_update_order(
                psid,
                result,
                "messenger",
                customer_replies=(
                    flow.COURIER_CONFIRM
                    if p.get("payment_method") in ("courier", "transfer") else None
                ),
            )
        except Exception as e:
            print("ORDER REVIEW QUEUE ERROR:", repr(e))
            notify_owner(f"❌ შეკვეთის დასადასტურებლად Telegram-ში გაგზავნა ვერ მოხერხდა. orders ცხრილში ჯერ არ შეგვიტანია. მიზეზი: {e} | psid={psid}")

    effective_stage = p["stage"]
    if p["reserve_stock"] and not (order_review_result and order_review_result.get("saved")):
        effective_stage = "awaiting_owner_approval"
    if effective_stage != stage:
        try:
            db.set_stage(psid, effective_stage)
        except Exception as e:
            print("ORDER STAGE SAVE ERROR:", repr(e))
            notify_owner(f"შეკვეთის ეტაპის განახლება ვერ მოხერხდა, მაგრამ ჩატი გაგრძელდა: {e} | psid={psid}")

    outgoing_replies = result["replies"]
    if (p["save_draft"] or p["reserve_stock"] or p["payment_method"]) and not order_review_result:
        outgoing_replies = []
    if p["reserve_stock"] and not (order_review_result and order_review_result.get("saved")):
        outgoing_replies = [reply for reply in outgoing_replies if reply not in flow.COURIER_CONFIRM]
    try:
        await send_replies(psid, outgoing_replies, stop_if_globally_paused=True)
        if GLOBAL_BOT_PAUSED:
            return
        for ph in result["photos"]:
            if GLOBAL_BOT_PAUSED:
                return
            await send_image(psid, ph["url"])
    except MessengerSendError as e:
        if effective_stage != stage:
            db.set_stage(psid, stage)  # კლიენტს არ მისვლია, ეტაპს უკან ვაბრუნებთ
        escalate(psid, f"Messenger-ში გაგზავნა ვერ მოხერხდა: {e}", text, bool(images))
        return
    for note in _sent_bot_notes(result, outgoing_replies):
        db.save_message(psid, "bot", note)

    if p["reserve_stock"]:
        print(f"ORDER WAITING FOR TELEGRAM APPROVAL | psid={psid} | {o['name']} | {o['phone']} | {o['address']} | {o['bag_name']} | ჯამი {o['total']}")

    # შეხსენების ტაიმერი
    f = followups.setdefault(psid, Followup())
    if p["skipped_question"]:
        # კლიენტის ყოველი ახალი, ძველ კითხვაზე პასუხად არ ჩათვლილი მესიჯი
        # შეხსენების ათვლას თავიდან იწყებს.
        schedule_followup(psid, "remind")
    else:
        f.reminded = False
        cancel_followup(psid)


# ---------------------------------------------------------------
# ლოდინი პასუხამდე: კლიენტს ვაცლით, რომ რამდენიმე მესიჯი ზედიზედ დაწეროს.
# ყოველი ახალი მესიჯი ათვლას თავიდან იწყებს, ზედა ლიმიტი არ არის.
# ---------------------------------------------------------------
class Pending:
    def __init__(self):
        self.texts: list[str] = []
        self.images: list[str] = []
        self.ad_id: str | None = None
        self.task: asyncio.Task | None = None
        self.busy = False


pending: dict[str, Pending] = {}


def delay_info(joined: str, has_images: bool, ad_id: str | None, get_hist) -> tuple[float, str]:
    """აბრუნებს (ლოდინის წამები, ახსნა)."""
    # ფასი იკითხა და ფოტო ჯერ არ ჩაუგდია (არც რეკლამიდან მოსულა): უფრო დიდხანს ველოდებით
    if not has_images and not ad_id and PRICE_RE.search(joined):
        try:
            hist = get_hist()
        except Exception:
            hist = []
        if not any("ფოტო გამოაგზავნა" in (m.get("content") or "") for m in hist):
            if PRICE_NO_PHOTO_DELAY <= 0:
                return 0, "დამატებითი ლოდინი გამორთულია; პასუხი დაუყოვნებლივ იგზავნება."
            return PRICE_NO_PHOTO_DELAY, (
                "კლიენტმა ფასი იკითხა, მაგრამ ფოტო ჯერ არ გამოუგზავნია და რეკლამიდანაც არ მოსულა, "
                "ამიტომ უფრო დიდხანს ველოდებით, რომ ფოტო ჩააგდოს. ახალი მესიჯი ათვლას თავიდან იწყებს."
            )
    if REPLY_DELAY <= 0:
        return 0, "დამატებითი ლოდინი გამორთულია; პასუხი დაუყოვნებლივ იგზავნება."
    return REPLY_DELAY, (
        "ჩვეულებრივი ლოდინი: კლიენტს ვაცლით, რომ ყველაფერი დაწეროს. "
        "ყოველი ახალი მესიჯი ათვლას თავიდან იწყებს და ზედა ლიმიტი არ არის."
    )


def compute_delay(psid: str, p: Pending) -> float:
    return delay_info(" ".join(p.texts), bool(p.images), p.ad_id, lambda: db.get_history(psid, 40))[0]


async def _delayed(psid: str, p: Pending, delay: float):
    try:
        await asyncio.sleep(delay)
    except asyncio.CancelledError:
        return
    p.busy = True
    texts, images, ad_id = p.texts, p.images, p.ad_id
    p.texts, p.images = [], []
    try:
        await process_batch(psid, texts, images, ad_id)
    except Exception as e:
        print("PROCESS ERROR:", repr(e))
        try:
            escalate(psid, f"სისტემური შეცდომა: {e}", " ".join(texts), bool(images))
        except Exception:
            pass
    finally:
        p.busy = False
        if p.texts or p.images:  # დამუშავების დროს ახალი მესიჯები მოვიდა
            p.task = asyncio.create_task(_delayed(psid, p, compute_delay(psid, p)))


def enqueue(psid: str, text: str | None, image_url: str | None, ad_id: str | None):
    cancel_followup(psid)  # კლიენტმა დაწერა: შეხსენების ტაიმერი უქმდება
    p = pending.setdefault(psid, Pending())
    if text:
        p.texts.append(text)
    if image_url:
        p.images.append(image_url)
    if ad_id:
        p.ad_id = ad_id
    if p.busy:
        return  # მიმდინარე დამუშავების შემდეგ ავტომატურად გაგრძელდება
    if p.task and not p.task.done():
        p.task.cancel()  # ახალი მესიჯი: ლოდინი თავიდან იწყება
    p.task = asyncio.create_task(_delayed(psid, p, compute_delay(psid, p)))


# ---------------------------------------------------------------
# Messenger-იდან შემოსული შეტყობინებები
# ---------------------------------------------------------------
AUTO_GREETING_CONTEXT = "გამარჯობა, [სახელი]👋 რით შეგვიძლია დაგეხმაროთ? 💛"
AUTO_PURCHASE_STARTER = "ჩანთის შეძენა მსურს"
AUTO_PURCHASE_PROMPT = "რომელი ჩანთის შეძენით ხართ დაინტერესებული? 💛"


def _normalized_messenger_text(text: str | None) -> str:
    text = re.sub(r"[^\w\s]", " ", (text or "").casefold())
    return re.sub(r"\s+", " ", text).strip()


def _literal_messenger_text(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").casefold()).strip()


def _automatic_reply_kind(text: str | None) -> str | None:
    normalized = _literal_messenger_text(text)
    # Meta greeting-ში [სახელი] მომხმარებლის ნამდვილ სახელით იცვლება;
    # დანარჩენი ტექსტი, სასვენი ნიშნებისა და emoji-ების ჩათვლით, ზუსტად ემთხვევა.
    if re.fullmatch(r"გამარჯობა, .+?👋 რით შეგვიძლია დაგეხმაროთ\? 💛", normalized):
        return "ad_greeting"
    if normalized == _literal_messenger_text(AUTO_PURCHASE_PROMPT):
        return "purchase_prompt"
    return None


def _save_automatic_reply_context(psid: str, text: str):
    kind = _automatic_reply_kind(text)
    if not kind:
        return
    recent = db.get_history(psid, limit=8)
    if any(
        message.get("role") == "bot"
        and _automatic_reply_kind(message.get("content")) == kind
        for message in recent
    ):
        return
    # Page-ის ავტომატური ტექსტია: ისტორიაში ვინახავთ, მაგრამ human რეჟიმს არ ვრთავთ.
    db.save_message(psid, "bot", text.strip())


@app.post("/webhook")
async def receive(request: Request):
    body = await request.body()
    if not signature_ok(body, request.headers.get("x-hub-signature-256")):
        raise HTTPException(status_code=403, detail="Bad signature")

    data = await request.json()

    for entry in data.get("entry", []):
        for event in entry.get("messaging", []):
            message = event.get("message")
            postback = event.get("postback") or {}

            # echo: ფეიჯიდან გაგზავნილი შეტყობინება
            if message and message.get("is_echo"):
                recipient = event.get("recipient", {}).get("id")
                app_id = message.get("app_id")
                echo_text = (message.get("text") or "").strip()
                print(f"ECHO | app_id={app_id} | text={echo_text[:100]}")
                if recipient and _automatic_reply_kind(echo_text):
                    try:
                        db.get_or_create_conversation(recipient)
                        _save_automatic_reply_context(recipient, echo_text)
                    except Exception as e:
                        print("AUTOMATIC ECHO SAVE ERROR:", repr(e))
                    continue
                if OUR_APP_ID:
                    sent_by_bot = str(app_id) == OUR_APP_ID
                else:
                    sent_by_bot = app_id is not None
                if sent_by_bot and is_order_confirmation(echo_text):
                    print("ORDER CONFIRMATION IGNORED | Messenger marked this echo as sent by the bot")
                if recipient and not sent_by_bot:
                    # შენ (პატრონმა) ხელით დაწერე: ვინახავთ ისტორიაში და ბოტი ჩერდება
                    try:
                        db.get_or_create_conversation(recipient)
                        expires_at = int(time.time()) + 60 * 60
                        owner_text = echo_text
                        marker = f"[[OWNER_PAUSE_UNTIL:{expires_at}]]"
                        db.save_message(recipient, "owner", f"{owner_text}\n{marker}".strip())
                        db.set_mode(recipient, "human")
                        pause_for_manual_reply(recipient)
                        cancel_followup(recipient)
                        if is_order_confirmation(owner_text):
                            print(f"ORDER CONFIRMATION PHRASE DETECTED | psid={recipient}")
                            await confirm_transfer_order(recipient)
                    except Exception as e:
                        print("ECHO ERROR:", repr(e))
                        if is_order_confirmation(echo_text):
                            notify_owner(f"შეკვეთის დადასტურების დამუშავება შეცდომით შეწყდა | psid={recipient} | {e!r}")
                continue

            # ამ კონკრეტული წინასწარ გამზადებული ღილაკის postback-საც ვამუშავებთ;
            # სხვა postback-ების არსებული ქცევა უცვლელი რჩება.
            postback_starter = bool(
                not message
                and _literal_messenger_text(postback.get("title"))
                == _literal_messenger_text(AUTO_PURCHASE_STARTER)
            )
            if not message and not postback_starter:
                continue

            psid = event["sender"]["id"]
            text = (
                (message.get("text") or (message.get("quick_reply") or {}).get("title"))
                if message else postback.get("title") or postback.get("payload")
            )
            attachments = (message.get("attachments") or []) if message else []

            referral = event.get("referral") or postback.get("referral") or (message or {}).get("referral") or {}
            ad_id = referral.get("ad_id")

            conv = db.get_or_create_conversation(psid, ad_id)

            image_url = None
            for a in attachments:
                if a.get("type") == "image":
                    image_url = a.get("payload", {}).get("url")
                    break

            if not text and not image_url:
                continue  # უცნობი ტიპი (ხმოვანი, ფაილი...) ჯერ გამოტოვებულია

            is_purchase_starter = (
                _literal_messenger_text(text)
                == _literal_messenger_text(AUTO_PURCHASE_STARTER)
            )
            previous_history = None
            if ad_id or is_purchase_starter:
                previous_history = db.get_history(psid)

            # Click-to-Messenger რეკლამის მისალმება შეიძლება მხოლოდ მომხმარებელს უჩანდეს
            # და webhook echo-დ არ მოვიდეს; პირველ რეკლამის შეტყობინებაზე კონტექსტში ვამატებთ.
            if ad_id and not previous_history:
                _save_automatic_reply_context(psid, AUTO_GREETING_CONTEXT)
                previous_history = db.get_history(psid)

            if is_purchase_starter:
                if previous_history is None:
                    previous_history = db.get_history(psid)
                is_quick_reply = bool(message and message.get("quick_reply"))
                is_ad_starter = bool(ad_id or is_quick_reply or postback_starter)
                if is_ad_starter:
                    already_recorded = (
                        len(previous_history) >= 2
                        and previous_history[-2].get("role") == "client"
                        and _literal_messenger_text(previous_history[-2].get("content"))
                        == _literal_messenger_text(AUTO_PURCHASE_STARTER)
                        and previous_history[-1].get("role") == "bot"
                        and _automatic_reply_kind(previous_history[-1].get("content")) == "purchase_prompt"
                    )
                    if not already_recorded:
                        db.save_message(psid, "client", text)
                        _save_automatic_reply_context(psid, AUTO_PURCHASE_PROMPT)
                    print(f"AD PURCHASE STARTER STORED WITHOUT AI REPLY | psid={psid}")
                    continue

            if conv["mode"] == "human":
                expires_at = manual_pause_until(psid)
                if expires_at is not None and time.time() >= expires_at:
                    db.set_mode(psid, "bot")
                    conv["mode"] = "bot"
                else:
                    db.save_message(psid, "client", text or "[კლიენტმა ფოტო გამოაგზავნა]", image_url)
                    continue  # ხელით პასუხის პაუზაში ან მუდმივ human რეჟიმშია

            enqueue(psid, text, image_url, conv.get("ad_id"))

    return {"status": "ok"}


# ---------------------------------------------------------------
# სატესტო ჩატი ბრაუზერში: http://localhost:8000/test
# საუბარს ცალკე browser-test psid აქვს და Messenger-ს არ ეხება. Telegram-ში
# დადასტურება საერთო შეკვეთის ნაკადს იყენებს: ბაზაში ინახავს, მარაგს ამცირებს
# და Day Delivery-ზე ატვირთვის მცდელობას აკეთებს. ლოდინი მხოლოდ UI-ში ჩანს.
# ---------------------------------------------------------------
def _local_only(request: Request):
    if "x-forwarded-for" in request.headers:  # ngrok-ით მოსული
        raise HTTPException(status_code=404)
    if request.client and request.client.host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=404)


@app.get("/telegram/setup")
async def telegram_setup(request: Request):
    """ადგილობრივად იღებს chat_id-ს მას შემდეგ, რაც მფლობელი ბოტს /start-ს გაუგზავნის."""
    _local_only(request)
    if not TELEGRAM_BOT_TOKEN:
        raise HTTPException(status_code=400, detail="Set TELEGRAM_BOT_TOKEN in .env and restart the app first.")
    if TELEGRAM_CHAT_ID:
        return {"chat_id": TELEGRAM_CHAT_ID, "configured": True}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates",
                params={"limit": 20, "timeout": 0},
            )
        response.raise_for_status()
        payload = response.json()
        if not payload.get("ok"):
            raise HTTPException(status_code=502, detail=payload.get("description") or "Telegram getUpdates failed")
        private_chats = [
            update.get("message", {}).get("chat", {})
            for update in payload.get("result", [])
            if update.get("message", {}).get("chat", {}).get("type") == "private"
        ]
        if not private_chats:
            raise HTTPException(status_code=404, detail="Send /start to your Telegram bot, then try again.")
        chat = private_chats[-1]
        return {"chat_id": str(chat["id"]), "username": chat.get("username")}
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        try:
            description = e.response.json().get("description", "")
        except ValueError:
            description = ""
        print(f"TELEGRAM SETUP ERROR | HTTP {status} | {description}")
        raise HTTPException(
            status_code=502,
            detail=f"Telegram API returned HTTP {status}. {description or 'Check the bot token and Telegram setup.'}",
        ) from None
    except httpx.RequestError as e:
        print("TELEGRAM SETUP NETWORK ERROR:", type(e).__name__)
        raise HTTPException(
            status_code=502,
            detail="Could not reach Telegram API. Check the network connection and try again.",
        ) from None


@app.post("/telegram/test")
async def telegram_test(request: Request):
    """ადგილობრივი Telegram შეტყობინების სატესტო გაგზავნა."""
    _local_only(request)
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise HTTPException(status_code=400, detail="Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env, then restart the app.")
    try:
        await _send_telegram("✅ Telegram კავშირი გამართულია. ბოტის მფლობელის შეტყობინებები აქ მოვა.")
    except Exception:
        raise HTTPException(status_code=502, detail="Telegram test message failed. Check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.") from None
    return {"status": "sent"}


def _tp(**kw) -> dict:
    """სატესტო პასუხის ნაგულისხმევი ველები."""
    base = {
        "replies": [], "photos": [], "needs_human": False, "reason": "", "matched_bag_ids": [],
        "confidence": 0, "order_status": "—", "stage": None, "client_note": "", "bot_notes": [],
        "info": "", "thinking": "", "wait": "", "followup": "", "followup_pending": False,
        "followup_delay_ms": int(FOLLOWUP_DELAY * 1000), "owner_notify": "",
    }
    base.update(kw)
    return base


def _followup_info(p: dict, needs_human: bool) -> str:
    if needs_human:
        return "ხელახალი კითხვა: არა, ბოტი ჩუმდება და შენ უნდა უპასუხო."
    if p["skipped_question"]:
        return (
            f"კლიენტმა ბოტის ძველ კითხვას არ უპასუხა. ბოტი ახლა ახალ მესიჯს პასუხობს. "
            f"თუ კლიენტი {FOLLOWUP_DELAY:.0f} წმ-ში ძველ კითხვას არ უპასუხებს, ბოტი მას სხვა სიტყვებით გაიმეორებს. "
            f"თუ მანამდე სხვა რამეს დაწერს, ბოტი ჯერ მას უპასუხებს და ათვლას თავიდან დაიწყებს. "
            f"შეხსენებიდან კიდევ {FOLLOWUP_DELAY:.0f} წმ-ში უპასუხოდ დარჩენისას შენ მიიღებ გაფრთხილებას."
        )
    if p["awaiting_answer"]:
        return "ბოტი კითხვაზე პასუხს ელოდება. თუ კლიენტი არაფერს დაწერს, ბოტი არ დაწერს და უბრალოდ დაელოდება."
    return "ხელახალი კითხვა არ არის საჭირო."


def _test_psid(data: dict) -> str:
    """ბრაუზერის თითოეულ სატესტო საუბარს ბაზაში ცალკე იდენტიფიკატორს აძლევს."""
    test_id = str(data.get("test_id") or "")
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", test_id):
        raise HTTPException(status_code=400, detail="სატესტო საუბრის იდენტიფიკატორი არასწორია. განაახლე სატესტო გვერდი.")
    return f"browser-test:{test_id.lower()}"


def _chat_access(request):
    if request.url.path.startswith("/demo/"):
        return visitor_prefix(request)
    _local_only(request)
    return None


def _chat_psid(request, data):
    ident = _test_psid(data)
    prefix = _chat_access(request)
    return prefix + ident.split(":", 1)[1] if prefix else ident


@app.post("/demo/telegram")
async def guest_telegram(request: Request):
    visitor = visitor_prefix(request)
    action = (await request.json()).get("action")
    if action == "disconnect":
        telegram_link(visitor, disconnect=True)
        return {"connected": False}
    code, _, chat_id = telegram_link(visitor, renew=action == "link")
    if action != "link" or chat_id:
        if chat_id:
            await _notify_linked_guest_reviews(visitor, str(chat_id))
        return {"connected": bool(chat_id)}
    try:
        profile = await _telegram_api("getMe", {})
        username = profile["result"]["username"]
    except Exception:
        raise HTTPException(503, "Telegram დროებით მიუწვდომელია.") from None
    return {"connected": False, "url": f"https://t.me/{username}?start=hyena_{code}"}


@app.post("/demo/approve")
async def guest_approve(request: Request):
    psid = _chat_psid(request, await request.json())
    if receipt := guest_receipt(psid):
        if not str(receipt.get("id", "")).startswith("H-"):
            return receipt
    review = pending_order_reviews.get(pending_review_by_psid.get(psid))
    receipt = _approve_guest_review(review)
    chat_id = telegram_link(visitor_prefix(request))[2]
    _schedule_guest_approval_notice(receipt, review, str(chat_id) if chat_id else None)
    return receipt


@app.get("/demo/order-status")
@app.get("/test/order-status")
async def test_order_status(request: Request):
    _chat_access(request)
    psid = _chat_psid(request, {"test_id": request.query_params.get("test_id")})
    if request.url.path.startswith("/demo/"):
        if receipt := guest_receipt(psid):
            actual_order = not str(receipt.get("id", "")).startswith("H-")
            message = (
                f"✅ შეკვეთა {receipt['id']} დაემატა დეშბორდს."
                if actual_order else
                f"✅ ძველი სატესტო ჩანაწერი {receipt['id']} შენახულია."
            )
            return {"state": "saved", "order_id": receipt["id"], "status": "confirmed", "message": message}
        review = pending_order_reviews.get(pending_review_by_psid.get(psid)) or {}
        if review.get("source") == "guest":
            return {"state": "waiting", "ready": bool(review.get("guest_ready"))}
    conversation = db.get_or_create_conversation(psid)
    review_id = pending_review_by_psid.get(psid)
    if review_id:
        review = pending_order_reviews.get(review_id) or {}
        return {
            "state": "waiting", "review_id": review_id, "status": review.get("state"),
            "mode": conversation.get("mode"),
        }
    order = db.get_latest_order(psid)
    if not order:
        return {"state": "none", "mode": conversation.get("mode")}
    return {
        "state": "saved",
        "order_id": order.get("id"),
        "status": order.get("status"),
        "payment_method": order.get("payment_method"),
        "payment_received_at": order.get("payment_received_at"),
        "mode": conversation.get("mode"),
        "customer_replies": flow.COURIER_CONFIRM if order.get("status") == "confirmed" else [],
        "total": order.get("total"),
        "message": f"✅ Telegram-ში თანხმობის შემდეგ შეკვეთა შენახულია. ნომერი: {order.get('id')} | მდგომარეობა: {order.get('status')} | ჯამი: {order.get('total')} ლარი",
    }


@app.get("/test", response_class=HTMLResponse)
@app.get("/test/private", response_class=HTMLResponse)
def test_page(request: Request):
    _local_only(request)
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_ui.html")
    with open(path, encoding="utf-8") as f:
        return f.read()


@app.post("/demo/chat")
@app.post("/test/chat")
async def test_chat(request: Request):
    _chat_access(request)
    d = await request.json()
    test_psid = _chat_psid(request, d)
    image_data = d.get("image")
    if image_data and (not isinstance(image_data, str) or not re.fullmatch(r"data:image/(?:jpeg|png|webp);base64,[A-Za-z0-9+/]+=*", image_data)):
        raise HTTPException(422, "Upload an image file")
    conversation = db.get_or_create_conversation(test_psid)
    history = d.get("history") or []
    text = (d.get("text") or "").strip()
    image = d.get("image")  # data URL ან None
    stage = d.get("stage")
    requested_order_id = d.get("order_id")

    delay, why = delay_info(text, bool(image), None, lambda: history)
    wait = f"{delay:.0f} წმ. {why}"

    guest = request.url.path.startswith("/demo/")
    source = "guest" if guest else "test"
    guest_telegram_connected = bool(telegram_link(visitor_prefix(request))[2]) if guest else False
    if guest and guest_receipt(test_psid):
        return _tp(stage="done", replies=["ახალი შეკვეთისთვის დააჭირე „თავიდან დაწყება“."], client_note=text)
    if guest and stage == "awaiting_screenshot" and image:
        review = pending_order_reviews.get(pending_review_by_psid.get(test_psid))
        if not review or review.get("source") != "guest" or review["order"].get("payment_method") != "transfer":
            raise HTTPException(409, "გადარიცხვის შეკვეთა ვერ მოიძებნა.")
        if _review_missing_field(review):
            raise HTTPException(409, "შეკვეთის მონაცემები არასრულია.")
        review["guest_screenshot"] = True
        review["guest_ready"] = True
        guest_screenshot_images[review["review_id"]] = image
        _review_state_save(review)
        await _send_guest_review(review, image=image)
        return _tp(stage=stage, approval_ready=True, client_note="[გადახდის სქრინი]",
                   info=("სატესტო სქრინი Telegram-ზე გადაიგზავნა შეკვეთის დასადასტურებლად."
                         if guest_telegram_connected else
                         "სატესტო სქრინი მიღებულია. დაადასტურე გვერდიდან ან მიბმული Telegram-იდან."))
    if not guest and stage in ("awaiting_screenshot", "awaiting_owner_approval") and image:
        review = pending_order_reviews.get(pending_review_by_psid.get(test_psid))
        if review and review.get("source") == "test" and review["order"].get("payment_method") == "transfer":
            review["transfer_receipt_received"] = True
            review["reason"] = "სატესტო გადარიცხვის სქრინი მიღებულია."
            _review_state_save(review)
            await _send_order_review(review, force=True)
            return _tp(stage=stage, client_note="[კლიენტმა გადახდის სქრინი გამოგზავნა]",
                       info="სქრინი მიღებულია. შეკვეთა Telegram-ში დადასტურებას ელოდება.")
        try:
            db.set_mode(test_psid, "human")
            cancel_followup(test_psid)
            order_id = requested_order_id
            order = db.get_order(order_id, test_psid) if order_id else None
            if not order:
                order = db.get_pending_order(test_psid)
            if not order:
                order = db.get_latest_order(test_psid)
            if (
                not order
                or order.get("status") not in ("draft", "confirmed")
                or order.get("payment_method") != "transfer"
            ):
                db.save_message(test_psid, "client", "[სატესტო ჩატში გადახდის სქრინი გამოგზავნილია]")
                review_id = pending_review_by_psid.get(test_psid)
                if review_id:
                    notify_owner(f"🧪 სატესტო ჩატი | 💳 სქრინი მოვიდა, შეკვეთა კოდი {review_id} Telegram-ში დასამტკიცებლად ელოდება.")
                    return _tp(
                        stage=stage,
                        client_note="[კლიენტმა გადახდის სქრინი გამოგზავნა]",
                        info=f"💳 სქრინი მოვიდა. შეკვეთა ჯერ Telegram-ში დასამტკიცებელია. კოდი: {review_id}",
                        thinking="შეკვეთა დასამტკიცებლად გამოგზავნილია; orders ცხრილში ჯერ არ შენახულა.",
                        wait=wait,
                        followup="ხელახალი კითხვა არ არის საჭირო.",
                    )
                return _tp(
                    stage=stage,
                    client_note="[კლიენტმა გადახდის სქრინი გამოგზავნა]",
                    info="❌ გადარიცხვის შეკვეთა ვერ მოიძებნა ან მისი მდგომარეობა სქრინს არ შეესაბამება.",
                    thinking="სატესტო შეკვეთის ჩანაწერის შემოწმებისას პრობლემა აღმოჩნდა.",
                    wait=wait,
                    followup="ხელახალი კითხვა არ არის საჭირო.",
                    order_status=order.get("status") if order else "ვერ მოიძებნა",
                )
            db.save_message(test_psid, "client", "[სატესტო ჩატში გადახდის სქრინი გამოგზავნილია]")
            db.save_message(test_psid, "bot", "[სატესტო სქრინი მიღებულია]")
            db.set_stage(test_psid, "awaiting_screenshot")
        except Exception as e:
            print("TEST SCREENSHOT SAVE ERROR:", repr(e))
            return _tp(
                stage=stage,
                client_note="[კლიენტმა გადახდის სქრინი გამოგზავნა]",
                info=f"❌ სქრინის ეტაპის ბაზაში შენახვა ვერ მოხერხდა: {e}",
                thinking="ბაზასთან დაკავშირებისას შეცდომა მოხდა.",
                wait=wait,
                followup="ხელახალი კითხვა არ არის საჭირო.",
            )
        already_confirmed = order.get("status") == "confirmed"
        notify_owner(
            f"🧪 სატესტო ჩატი | 💳 გადახდის სქრინი მოვიდა | შეკვეთის ნომერი: {order['id']}"
            + (" | Telegram-ში უკვე დადასტურებული იყო; კურიერზე ხელახლა არ იგზავნება." if already_confirmed else "")
        )
        return _tp(
            stage="awaiting_screenshot",
            client_note="[კლიენტმა გადახდის სქრინი გამოაგზავნა]",
            info=(
                f"✅ სქრინი მიღებულია. შეკვეთა უკვე Telegram-ში დადასტურდა და კურიერზე გაგზავნის მცდელობა შესრულებულია. ნომერი: {order['id']}."
                if already_confirmed else
                f"✅ შეკვეთა შენახულია ბაზაში. ნომერი: {order['id']}. სქრინის შენახვა ან შემოწმება საჭირო არ არის."
            ),
            thinking="გადახდის სქრინი სატესტო საუბარს მიება.",
            wait=wait,
            followup="ხელახალი კითხვა არ არის საჭირო.",
            owner_notify=f"💳 სატესტო სქრინი მიღებულია. შეკვეთის ნომერი: {order['id']}",
            order_status=order.get("status", "draft"),
            order_id=order.get("id"),
        )

    if conversation.get("mode") == "human":
        expires_at = manual_pause_until(test_psid)
        if expires_at is not None and time.time() >= expires_at:
            db.set_mode(test_psid, "bot")
            conversation["mode"] = "bot"
        else:
            return _tp(
                needs_human=True,
                reason="სატესტო საუბარი Human რეჟიმშია.",
                stage=stage,
                client_note=text or "[ფოტო]",
                order_status="Human რეჟიმი",
                info="ბოტი პასუხს არ აგზავნის, რადგან საუბარი Human რეჟიმშია.",
                thinking="სატესტო რეჟიმში გამოყენებულია იგივე Human რეჟიმის წესი, რაც Messenger-ში.",
                wait=wait,
                followup="ხელახალი კითხვა საჭირო არ არის.",
            )

    media_reason = _owner_media_request_reason(text)
    if media_reason:
        db.set_mode(test_psid, "human")
        cancel_followup(test_psid)
        if not guest:
            notify_owner("🧪 სატესტო ჩატი | " + media_reason + "\nკლიენტის ტექსტი: " + text)
        elif chat_id := telegram_link(visitor_prefix(request))[2]:
            try:
                await _telegram_api("sendMessage", {"chat_id": chat_id, "text": "Hyena · ხელით უპასუხე ფოტოს ან ვიდეოს მოთხოვნას.\n" + text[:1000]})
            except Exception:
                print("Guest media handoff Telegram delivery failed")
        return _tp(
            needs_human=True,
            reason=media_reason,
            stage=stage,
            client_note=text or "[ფოტო]",
            order_status="Human რეჟიმი",
            info="ბოტი პასუხს არ აგზავნის; რეალური ფოტო/ვიდეოს მოთხოვნა შენთან გადმოვიდა.",
            thinking="კლიენტმა რეალური ფოტოს ან ვიდეოს ნახვა მოითხოვა; პასუხი მფლობელმა უნდა გასცეს.",
            wait=wait,
            followup="ხელახალი კითხვა საჭირო არ არის.",
            owner_notify=media_reason,
        )

    if GLOBAL_BOT_PAUSED:
        return _tp(
            stage=stage,
            client_note=text or "[ფოტო]",
            order_status="AI შეჩერებულია",
            info="გლობალური AI პაუზა ჩართულია; პასუხი არ გაიგზავნა.",
            thinking="მფლობელმა Telegram-იდან AI დროებით შეაჩერა.",
            wait=wait,
            followup="ხელახალი კითხვა საჭირო არ არის.",
        )

    if not image and _literal_messenger_text(text).rstrip(".") == _literal_messenger_text(AUTO_PURCHASE_STARTER):
        if guest:
            await _notify_guest_telegram(test_psid, "Hyena · მომხმარებელს ჩანთის შეძენა სურს.")
        return _tp(
            replies=[AUTO_PURCHASE_PROMPT],
            purchase_requested=guest,
            stage=stage,
            client_note=text,
            bot_notes=[AUTO_PURCHASE_PROMPT],
            thinking="სატესტო ჩატში ეს ტექსტი Messenger-ის მზა პასუხს სიმულირებს; AI არ გამოძახებულა.",
            wait=wait,
            followup="ხელახალი კითხვა საჭირო არ არის.",
        )

    if stage in ("awaiting_screenshot", "done") and not image and flow.is_thanks(text):
        return _tp(
            replies=[flow.THANKS_REPLY], stage=stage, client_note=text, bot_notes=[flow.THANKS_REPLY],
            thinking="კლიენტმა მხოლოდ მადლობა თქვა. კოდმა ამოიცნო და ფიქსირებული პასუხი გასცა (AI არ გამოიძახება, ამიტომ ძველი ინფორმაციის გამეორება შეუძლებელია).",
            wait=wait,
            followup="ხელახალი კითხვა არ არის საჭირო.",
        )

    result = await run_ai(None, history, text, [image] if image else [], stage, test_psid)
    if result.get("ai_unavailable"):
        return _tp(retryable=True, stage=stage, reason=result["reason"])
    purchase_requested = guest and bool(
        result.get("purchase_intent")
        or _explicit_purchase_intent(text)
        or re.search(r"(?:შეძენა|ყიდვა|შეკვეთა|შეკვეთის გაკეთება).{0,18}(?:მინდა|მსურს|მსურდა)", text)
    )
    if purchase_requested:
        await _notify_guest_telegram(test_psid, "Hyena · მომხმარებელს ჩანთის შეძენა სურს.")
    if result["needs_human"]:
        db.set_mode(test_psid, "human")
        cancel_followup(test_psid)
    info = ""
    order_review_id = None
    order_review_saved = False
    if result.get("wrong_bag_correction"):
        _clear_unconfirmed_bag_selection(test_psid)
    candidate = _candidate_or_clarify(result, text, test_psid, stage)
    p = result["plan"]
    if candidate and not p["order"] and not result["needs_human"] and result["order"]["status"] == "collecting":
        await _queue_order_review(test_psid, candidate, source=source, collecting_only=True)
    elif candidate and (p["order"] or result["needs_human"]):
        try:
            if guest or result["needs_human"]:
                order_review = await _queue_order_review(
                    test_psid,
                    candidate,
                    final_status=_review_final_status(candidate.get("payment_method")),
                    source=source,
                    reason=result.get("reason") or "შეკვეთის მონაცემები გადასამოწმებელია.",
                )
            else:
                order_review = await _review_or_update_order(
                    test_psid,
                    result,
                    source,
                    customer_replies=flow.COURIER_CONFIRM if p.get("reserve_stock") else None,
                )
            if order_review and order_review.get("review_id"):
                order_review_id = order_review["review_id"]
                info = "შეკვეთის დასადასტურებელი ინფორმაცია მიღებულია." if guest else f"\n⏳ შეკვეთა Telegram-ში შენს გადამოწმებას ელოდება. კოდი: {order_review_id}. orders ცხრილში ჯერ არ შენახულა."
            elif order_review and order_review.get("saved"):
                order_review_saved = True
                info = f"\n✅ დამტკიცებული შეკვეთის მონაცემები განახლდა. ნომერი: {order_review['order_id']}"
        except Exception as e:
            print("TEST ORDER REVIEW ERROR:", repr(e))
            info = f"\n❌ Telegram-ში შეკვეთის გადამოწმების გაგზავნა ვერ მოხერხდა; orders ცხრილში არ შენახულა: {e}"
    effective_stage = p.get("stage")
    if candidate and p.get("reserve_stock") and not order_review_saved:
        effective_stage = "awaiting_owner_approval"
    if (candidate or result.get("reselect_bag")) and effective_stage != stage:
        try:
            db.set_stage(test_psid, effective_stage)
        except Exception as e:
            print("TEST ORDER STAGE SAVE ERROR:", repr(e))
            info += f"\n⚠️ საუბრის ეტაპის განახლება ვერ მოხერხდა: {e}"
    owner_alerts = []
    if result.get("purchase_intent"):
        owner_alerts.append("კლიენტს ჩანთის ყიდვა უნდა")
    if result.get("bag_reference_uncertain"):
        owner_alerts.append("ჩანთის სახელის/აღწერის შესაბამისობაში დარწმუნებული არ ვარ")
    if result.get("wrong_bag_correction"):
        owner_alerts.append("კლიენტმა უარყო ჩანთის ამოცნობა; სთხოვე/ელოდე ფოტოს")
    if result["needs_human"]:
        owner_alerts.append("ბოტს შენი დახმარება სჭირდება: " + (result["reason"] or "—"))
    if owner_alerts and not order_review_id:
        if guest:
            if result["needs_human"]:
                await _notify_guest_telegram(test_psid, "Hyena · კლიენტს შენი პასუხი სჭირდება.\n" + text[:1000])
        else:
            notify_owner("🧪 სატესტო ჩატი | " + "\n".join(owner_alerts) + "\nკლიენტის ტექსტი: " + text)
    visible_replies = [
        reply for reply in result["replies"]
        if not (p.get("reserve_stock") and not order_review_saved and reply in flow.COURIER_CONFIRM)
    ]
    if (p.get("save_draft") or p.get("reserve_stock") or p.get("payment_method")) and not (order_review_id or order_review_saved):
        visible_replies = []
    screenshot_requested = guest and flow.TRANSFER_ASK_SCREENSHOT in visible_replies
    if guest:
        visible_replies = [reply.replace(flow.BANK_DETAILS, "სატესტო გადარიცხვა — გამოიყენე მხოლოდ მაგალითის სურათი.") for reply in visible_replies]
    if screenshot_requested:
        screenshot_hint = (
            "სატესტო შეკვეთაზე სქრინის ატვირთვა აუცილებელი არ არის. შეკვეთის დასადასტურებელი შეტყობინება Telegram-ზე მიიღე."
            if guest_telegram_connected else
            "შეგიძლია ატვირთო სატესტო სქრინი ან პირდაპირ დააჭირო „სატესტო შეკვეთის დადასტურება“."
        )
        visible_replies = [
            reply if reply != flow.TRANSFER_ASK_SCREENSHOT else
            screenshot_hint
            for reply in visible_replies
        ]
    visible_bot_notes = _sent_bot_notes(result, visible_replies)
    return _tp(
        replies=visible_replies,
        approval_ready=bool(guest and order_review_id and order_review.get("guest_ready")),
        screenshot_requested=screenshot_requested,
        purchase_requested=purchase_requested,
        photos=[ph["url"] for ph in result["photos"]],
        needs_human=result["needs_human"],
        reason=result["reason"],
        matched_bag_ids=result["matched_bag_ids"],
        confidence=result["confidence"],
        order_status="მოლოდინშია" if order_review_id else result["order"]["status"],
        order_id=None,
        stage=stage if result["needs_human"] else effective_stage if candidate else p["stage"],
        client_note=result["client_note"],
        bot_notes=visible_bot_notes,
        info=info,
        thinking=result.get("thinking") or "",
        wait=wait,
        followup=_followup_info(p, result["needs_human"]),
        followup_pending=bool(p["skipped_question"] and not result["needs_human"]),
        owner_notify="\n".join(owner_alerts),
    )


@app.post("/demo/followup")
@app.post("/test/followup")
async def test_followup(request: Request):
    """ბრაუზერის სატესტო ჩატში გამოტოვებული კითხვის ხელახლა დასმა."""
    _chat_access(request)
    d = await request.json()
    history = d.get("history") or []
    stage = d.get("stage")
    res = await ask_followup(history, stage)
    if not res or res["needs_human"] or not res["reply"]:
        return {"reply": "", "error": "შეხსენების შედგენა ვერ მოხერხდა."}
    return {"reply": res["reply"]}


@app.post("/demo/owner")
@app.post("/test/owner")
async def test_owner_reply(request: Request):
    """სატესტო ჩატში მფლობელის პასუხს ბაზაში ინახავს და შეკვეთის დადასტურებას ამუშავებს."""
    _chat_access(request)
    data = await request.json()
    test_psid = _chat_psid(request, data)
    text = (data.get("text") or "").strip()
    history = data.get("history") or []
    if not text:
        raise HTTPException(status_code=400, detail="პასუხი ცარიელია.")
    try:
        db.get_or_create_conversation(test_psid)
        expires_at = int(time.time()) + 60 * 60
        marker = f"[[OWNER_PAUSE_UNTIL:{expires_at}]]"
        db.save_message(test_psid, "owner", f"{text}\n{marker}")
        db.set_mode(test_psid, "human")
        pause_for_manual_reply(test_psid)
        cancel_followup(test_psid)
        if is_order_confirmation(text):
            if request.url.path.startswith("/demo/"):
                return {"order_result": {"status": "owner_required", "message": "სატესტო შეკვეთა დაადასტურე გვერდის შესაბამისი ღილაკით."}}
            order_id = data.get("order_id")
            if request.url.path.startswith("/demo/") and db.get_latest_order(test_psid):
                return {"order_result": {"status": "owner_required", "message": "შენახული შეკვეთის გადახდას მფლობელი ადასტურებს მართვის პანელიდან."}}
            result = await confirm_transfer_order(
                test_psid,
                notify=False,
                order_id=order_id,
                history_override=history,
            )
            return {"order_result": result}
        return {
            "order_result": {
                "ok": True,
                "status": "not_confirmation",
                "message": "შენი პასუხი სატესტო საუბარში ჩაიწერა. ტექსტი შეკვეთის დადასტურებად არ ჩაითვალა.",
            }
        }
    except Exception as e:
        print("TEST OWNER REPLY ERROR:", repr(e))
        return {
            "order_result": {
                "ok": False,
                "status": "error",
                "message": f"❌ პასუხი ან შეკვეთის დადასტურება ბაზაში ვერ დამუშავდა: {e}",
            }
        }


async def recover_order_from_history(psid: str, history: list[dict]) -> dict:
    """ჩატის ისტორიიდან Telegram-ში შესამოწმებელ დროებით შეკვეთის მონაცემებს ადგენს."""
    conversation = list(history or [])
    if conversation and conversation[-1].get("role") == "owner" and is_order_confirmation(conversation[-1].get("content") or ""):
        conversation.pop()
    if not conversation:
        raise RuntimeError("ჩატის ისტორია ცარიელია.")
    last_client_index = next((i for i in range(len(conversation) - 1, -1, -1) if conversation[i].get("role") == "client"), None)
    if last_client_index is None:
        raise RuntimeError("კლიენტის შეტყობინებები ვერ მოიძებნა.")
    latest_client_text = conversation[last_client_index].get("content") or ""
    prior_history = conversation[:last_client_index] + conversation[last_client_index + 1:]
    recovered = await run_ai(None, prior_history, latest_client_text, [], None)
    candidate = _order_candidate_from_result(recovered, force=True, psid=psid)
    if not candidate:
        raise RuntimeError("ჩატის ისტორიიდან შეკვეთის მონახაზის შედგენა ვერ მოხერხდა.")
    return candidate


@app.post("/admin/reset")
async def admin_reset(request: Request):
    _local_only(request)
    d = await request.json()
    psid = str(d.get("psid") or "").strip()
    if not psid:
        raise HTTPException(status_code=400, detail="psid ცარიელია")
    db.sb.table("messages").delete().eq("psid", psid).execute()
    db.sb.table("orders").delete().eq("psid", psid).eq("status", "draft").execute()
    db.sb.table("conversations").update({"order_stage": None, "mode": "bot"}).eq("psid", psid).execute()
    review_id = pending_review_by_psid.pop(psid, None)
    if review_id:
        pending_order_reviews.pop(review_id, None)
    cancel_followup(psid)
    task = manual_pause_tasks.pop(psid, None)
    if task and not task.done():
        task.cancel()
    pending.pop(psid, None)
    return {"status": "reset", "psid": psid}

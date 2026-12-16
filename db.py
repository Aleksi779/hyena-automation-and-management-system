import os
import json
import httpx
from dotenv import load_dotenv
from supabase import create_client
from supabase.lib.client_options import SyncClientOptions

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")


def _remove_api_key_bearer(request: httpx.Request):
    """New Supabase API keys belong in `apikey`, never in `Authorization: Bearer`."""
    request.headers.pop("Authorization", None)


if (SUPABASE_KEY or "").startswith(("sb_secret_", "sb_publishable_")):
    # supabase-py 2.x still mirrors the API key into Authorization by default.
    # The new sb_* key formats are not JWTs, so Supabase rejects that header.
    # Keep the key server-side and send it only as `apikey` on SDK requests.
    _supabase_http = httpx.Client(
        timeout=30,
        event_hooks={"request": [_remove_api_key_bearer]},
    )
    sb = create_client(
        SUPABASE_URL,
        SUPABASE_KEY,
        SyncClientOptions(httpx_client=_supabase_http),
    )
else:
    sb = create_client(SUPABASE_URL, SUPABASE_KEY)
ORDER_REVIEW_STATE_PREFIX = "[[ORDER_REVIEW_STATE]]"
PUBLIC_BAG_COLUMNS = "id,name,brand,model,description,price,material,size,dimensions,color,photos,stock,status,created_at"


# ---------------- ჩატები ----------------
def get_or_create_conversation(psid: str, ad_id: str | None = None) -> dict:
    res = sb.table("conversations").select("*").eq("psid", psid).execute()
    if res.data:
        conv = res.data[0]
        if ad_id and conv.get("ad_id") != ad_id:
            sb.table("conversations").update({"ad_id": ad_id}).eq("psid", psid).execute()
            conv["ad_id"] = ad_id
        return conv
    new = {"psid": psid, "ad_id": ad_id}
    return sb.table("conversations").insert(new).execute().data[0]


def set_mode(psid: str, mode: str):
    sb.table("conversations").update({"mode": mode}).eq("psid", psid).execute()


def set_stage(psid: str, stage: str | None):
    sb.table("conversations").update({"order_stage": stage}).eq("psid", psid).execute()


# ---------------- შეტყობინებები ----------------
def save_message(psid: str, role: str, content: str | None, image_url: str | None = None):
    sb.table("messages").insert(
        {"psid": psid, "role": role, "content": content, "image_url": image_url}
    ).execute()


def get_history(psid: str, limit: int = 150) -> list[dict]:
    """ჩატის ისტორია (ბოლო `limit` შეტყობინება), ძველიდან ახლისკენ."""
    res = (
        sb.table("messages")
        .select("role,content,created_at")
        .eq("psid", psid)
        .order("id", desc=True)
        .limit(limit + 200)
        .execute()
    )
    messages = [
        row for row in res.data
        if not (row.get("content") or "").startswith(ORDER_REVIEW_STATE_PREFIX)
    ][:limit]
    return list(reversed(messages))


def save_order_review_state(psid: str, review: dict):
    """Telegram-ში დასადასტურებელი დროებითი მონახაზია; orders ცხრილში ჯერ არ იწერება."""
    content = ORDER_REVIEW_STATE_PREFIX + json.dumps(review, ensure_ascii=False)
    sb.table("messages").insert({"psid": psid, "role": "owner", "content": content}).execute()


def get_order_review_states(limit: int = 3000) -> list[dict]:
    """აბრუნებს თითოეული Telegram review-ის ბოლო მდგომარეობას."""
    rows = (
        sb.table("messages")
        .select("content")
        .eq("role", "owner")
        .order("id", desc=True)
        .limit(limit)
        .execute()
        .data
    )
    latest = {}
    for row in rows:
        content = row.get("content") or ""
        if not content.startswith(ORDER_REVIEW_STATE_PREFIX):
            continue
        try:
            review = json.loads(content[len(ORDER_REVIEW_STATE_PREFIX):])
        except (TypeError, ValueError):
            continue
        review_id = review.get("review_id")
        if review_id and review_id not in latest:
            latest[review_id] = review
    return list(latest.values())


# ---------------- ჩანთები ----------------
def get_bags_for_ad(ad_id: str) -> list[dict]:
    links = sb.table("ad_bags").select("bag_id").eq("ad_id", ad_id).execute().data
    ids = [l["bag_id"] for l in links]
    if not ids:
        return []
    return sb.table("bags").select(PUBLIC_BAG_COLUMNS).in_("id", ids).is_("archived_at", "null").execute().data


def get_all_bags() -> list[dict]:
    # AI receives an explicit customer-facing projection. Never change this to
    # `*` or add private inventory/procurement fields to the public bags table.
    return sb.table("bags").select(PUBLIC_BAG_COLUMNS).order("created_at").execute().data


def get_ai_catalog_bags() -> list[dict]:
    """Return customer-facing catalog rows, omitting bags archived by the owner."""
    return (
        sb.table("bags")
        .select(PUBLIC_BAG_COLUMNS)
        .is_("archived_at", "null")
        .order("created_at", desc=True)
        .execute()
        .data
    )


def get_bags_by_ids(bag_ids: list[str]) -> list[dict]:
    """აბრუნებს ჩანთებს იმავე თანმიმდევრობით, როგორც bag_ids."""
    if not bag_ids:
        return []
    rows = sb.table("bags").select("id,name,photos").in_("id", bag_ids).execute().data
    by_id = {r["id"]: r for r in rows}
    return [by_id[i] for i in bag_ids if i in by_id]


def sell_bag(bag_id: str):
    """მარაგს ატომურად ამცირებს 1-ით. აბრუნებს დარჩენილ მარაგს, ან None-ს თუ მარაგი აღარ იყო."""
    res = sb.rpc("sell_bag", {"p_bag_id": bag_id}).execute()
    data = res.data
    if isinstance(data, list):
        data = data[0] if data else None
        if isinstance(data, dict):
            data = next(iter(data.values()), None)
    return data


def bags_to_text(bags: list[dict]) -> str:
    if not bags:
        return "(ჩანთები ვერ მოიძებნა)"
    lines = []
    for b in bags:
        if b.get("status") == "in_transit":
            stock_txt = "გზაშია"
        elif b["stock"] <= 0 or b["status"] == "sold_out":
            stock_txt = "გაყიდულია"
        else:
            stock_txt = f"მარაგშია ({b['stock']} ცალი)"
        lines.append(
            f"- id: {b['id']} | {b['name']} | ბრენდი: {b.get('brand') or '?'} | მოდელი: {b.get('model') or '?'} | "
            f"ფასი: {b['price']} ლარი | ფერი: {b.get('color') or '?'} | "
            f"ზომა: {b.get('size') or '?'} | ზომები: {b.get('dimensions') or '?'} | მასალა: {b.get('material') or '?'} | "
            f"აღწერა: {b.get('description') or ''} | სტატუსი: {stock_txt} | "
            f"ფოტოები: {len(b.get('photos') or [])}"
        )
    return "\n".join(lines)


# ---------------- შეკვეთები ----------------
def create_order(psid: str, o: dict, payment_method: str | None, status: str = "draft"):
    res = sb.table("orders").insert(
        {
            "psid": psid,
            "bag_id": o["bag_id"],
            "client_name": o["name"],
            "address": o["address"],
            "phone": o["phone"],
            "delivery_fee": o["fee"],
            "total": o["total"],
            "payment_method": payment_method,
            "status": status,
        }
    ).select("*").execute()
    return res.data[0] if res.data else None


def create_confirmed_chat_order(psid: str, o: dict, payment_method: str) -> dict:
    """Create a confirmed chat order and decrement stock through the existing DB RPC."""
    result = sb.rpc("create_dashboard_order", {
        "p_bag_id": o["bag_id"],
        "p_client_name": o["name"],
        "p_phone": o["phone"],
        "p_address": o["address"],
        "p_payment_method": payment_method,
        "p_item_price": o["price"],
        "p_delivery_fee": o["fee"],
        "p_is_paid": payment_method == "transfer",
    }).execute().data
    if isinstance(result, list):
        result = result[0] if result else None
    if isinstance(result, str):
        result = json.loads(result)
    if not isinstance(result, dict) or result.get("id") is None:
        raise RuntimeError("შეკვეთის ბაზაში დამატება ვერ მოხერხდა.")

    changes = {"psid": psid}
    if payment_method == "transfer":
        changes["payment_received_by"] = "telegram_guest_approval"
    saved = sb.table("orders").update(changes).eq("id", result["id"]).select("*").execute().data
    if not saved:
        raise RuntimeError("შეკვეთა შეიქმნა, მაგრამ ჩატის მონაცემზე მიბმა ვერ მოხერხდა.")
    return saved[0]


def get_latest_order(psid: str) -> dict | None:
    res = sb.table("orders").select("*").eq("psid", psid).order("id", desc=True).limit(1).execute()
    return res.data[0] if res.data else None


def get_pending_order(psid: str) -> dict | None:
    res = sb.table("orders").select("*").eq("psid", psid).eq("status", "draft").order("id", desc=True).limit(1).execute()
    return res.data[0] if res.data else None


def get_order(order_id: str, psid: str | None = None) -> dict | None:
    query = sb.table("orders").select("*").eq("id", order_id)
    if psid:
        query = query.eq("psid", psid)
    res = query.limit(1).execute()
    return res.data[0] if res.data else None


def update_latest_order(psid: str, **fields):
    order = get_latest_order(psid)
    if order and fields:
        sb.table("orders").update(fields).eq("id", order["id"]).execute()


def update_order(order_id, **fields):
    """განაახლებს კონკრეტულ შეკვეთას და ამოწმებს, რომ ჩანაწერი შეიცვალა."""
    if not fields:
        return
    res = sb.table("orders").update(fields).eq("id", order_id).select("id").execute()
    if not res.data:
        raise RuntimeError(f"Order update returned no row for id={order_id}")

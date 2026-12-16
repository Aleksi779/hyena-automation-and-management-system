"""Main dashboard API.

Private costs, supplier details, and inventory photos live in the dashboard-only
tables/bucket. AI code continues to read only the allow-listed public bags table.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import db


router = APIRouter()
PRIVATE_IMAGE_BUCKET = "bag-business-private"
PUBLIC_IMAGE_BUCKET = "bag-ai-public"
IMAGE_LIMIT_BYTES = 5 * 1024 * 1024
ALLOWED_IMAGES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
_ready_buckets: set[str] = set()
_UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
_ORDER_ID_RE = re.compile(r"^[1-9][0-9]{0,18}$")


def _local_dashboard(request: Request):
    """Accept requests forwarded locally by the configured reverse proxy."""
    if any(name in request.headers for name in ("x-forwarded-for", "forwarded", "x-real-ip")):
        raise HTTPException(status_code=404)
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=404)
    host = (request.headers.get("host") or "").split(":", 1)[0].strip("[]").lower()
    if host not in ("localhost", "127.0.0.1", "::1"):
        raise HTTPException(status_code=404)
    origin = request.headers.get("origin")
    if origin:
        origin_host = (urlsplit(origin).hostname or "").lower()
        if origin_host not in ("localhost", "127.0.0.1", "::1"):
            raise HTTPException(status_code=403, detail="Dashboard-ის მოთხოვნა ლოკალური უნდა იყოს.")


def _database_error(exc: Exception):
    print("DASHBOARD DATABASE ERROR:", repr(exc))
    detail = getattr(exc, "message", None) or str(exc)
    detail = " ".join(str(detail).split()) or "უცნობი მონაცემთა ბაზის შეცდომა"
    raise HTTPException(
        status_code=503,
        detail=f"ბაზის ოპერაცია ვერ შესრულდა: {detail[:350]}",
    ) from None


def _fetch_all(table: str, columns: str = "*", order_by: str | None = None, descending: bool = False) -> list[dict]:
    rows: list[dict] = []
    for start in range(0, 100_000, 1000):
        query = db.sb.table(table).select(columns)
        if order_by:
            query = query.order(order_by, desc=descending)
        batch = query.range(start, start + 999).execute().data or []
        rows.extend(batch)
        if len(batch) < 1000:
            break
    return rows


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(data: dict, key: str, *, required: bool = False, limit: int = 500) -> str | None:
    raw = data.get(key)
    value = "" if raw is None else str(raw).strip()
    if required and not value:
        raise HTTPException(status_code=400, detail=f"ველი სავალდებულოა: {key}")
    if len(value) > limit:
        raise HTTPException(status_code=400, detail=f"ველი ძალიან გრძელია: {key}")
    return value or None


def _money(data: dict, key: str, *, required: bool = False, positive: bool = False) -> float:
    raw = data.get(key)
    if raw in (None, ""):
        if required:
            raise HTTPException(status_code=400, detail=f"ველი სავალდებულოა: {key}")
        return 0.0
    try:
        value = Decimal(str(raw)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        raise HTTPException(status_code=400, detail=f"თანხა არასწორია: {key}") from None
    if not value.is_finite() or value < 0 or (positive and value == 0):
        raise HTTPException(status_code=400, detail=f"თანხა არასწორია: {key}")
    return float(value)


def _integer(data: dict, key: str, default: int = 1) -> int:
    raw = data.get(key, default)
    try:
        value = int(raw)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail=f"რაოდენობა არასწორია: {key}") from None
    if value < 1 or value > 100_000:
        raise HTTPException(status_code=400, detail="რაოდენობა უნდა იყოს 1-დან 100000-მდე.")
    return value


def _iso_date(data: dict, key: str, default: date | None = None) -> str:
    raw = data.get(key)
    if not raw and default:
        return default.isoformat()
    try:
        return date.fromisoformat(str(raw)).isoformat()
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"თარიღი არასწორია: {key}") from None


def _inventory_fields(data: dict, *, arrival_status: str) -> dict:
    product_url = _text(data, "product_url", limit=1000)
    if product_url and urlsplit(product_url).scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="ჩანთის ბმული უნდა იწყებოდეს http:// ან https://-ით.")
    return {
        "sku": _text(data, "sku", limit=100),
        "name": _text(data, "name", required=True, limit=180),
        "brand": _text(data, "brand", limit=100),
        "model": _text(data, "model", limit=140),
        "color": _text(data, "color", limit=100),
        "material": _text(data, "material", limit=140),
        "size": _text(data, "size", limit=100),
        "dimensions": _text(data, "dimensions", limit=140),
        "weight_grams": _money(data, "weight_grams") if data.get("weight_grams") not in (None, "") else None,
        "description": _text(data, "description", limit=1500),
        "price": _money(data, "price", required=True),
        "purchase_cost": _money(data, "purchase_cost", required=True),
        "shipping_cost": _money(data, "shipping_cost"),
        "customs_cost": _money(data, "customs_cost"),
        "other_unit_cost": _money(data, "other_unit_cost"),
        "quantity": _integer(data, "quantity"),
        "arrival_status": arrival_status,
        "purchase_date": _iso_date(data, "purchase_date", date.today()),
        "product_url": product_url,
        "private_notes": _text(data, "private_notes", limit=3000),
        "updated_at": _now(),
    }


def _unit_cost(item: dict) -> float:
    return round(sum(float(item.get(field) or 0) for field in (
        "purchase_cost", "shipping_cost", "customs_cost", "other_unit_cost"
    )), 2)


def _bag_by_id(bag_id: str | None) -> dict | None:
    if not bag_id:
        return None
    rows = db.sb.table("bags").select("*").eq("id", bag_id).limit(1).execute().data or []
    return rows[0] if rows else None


def _public_bag_fields(
    item: dict,
    *,
    photos: list[str],
    stock: int,
    arrival_status: str,
) -> dict:
    return {
        "name": item["name"],
        "brand": item.get("brand"),
        "model": item.get("model"),
        "description": item.get("description"),
        "price": item["price"],
        "material": item.get("material"),
        "size": item.get("size"),
        "dimensions": item.get("dimensions"),
        "color": item.get("color"),
        "photos": photos,
        "stock": stock,
        "status": "active" if stock > 0 else "in_transit" if arrival_status == "in_transit" else "sold_out",
    }


def _get_inventory_row(item_id: str) -> dict:
    if not _UUID_RE.fullmatch(item_id):
        raise HTTPException(status_code=400, detail="ჩანთის ნომერი არასწორია.")
    rows = db.sb.table("business_inventory").select("*").eq("id", item_id).limit(1).execute().data or []
    if not rows:
        raise HTTPException(status_code=404, detail="ჩანთა ვერ მოიძებნა.")
    return rows[0]


def _bucket_ready(bucket_id: str, public: bool):
    if bucket_id in _ready_buckets:
        return
    buckets = db.sb.storage.list_buckets()
    bucket = next((b for b in buckets if getattr(b, "id", None) == bucket_id), None)
    options = {
        "public": public,
        "file_size_limit": IMAGE_LIMIT_BYTES,
        "allowed_mime_types": list(ALLOWED_IMAGES),
    }
    if bucket is None:
        db.sb.storage.create_bucket(bucket_id, options=options)
    else:
        current_public = bool(getattr(bucket, "public", False))
        if current_public != public:
            if not public and current_public:
                raise HTTPException(
                    status_code=503,
                    detail="კერძო მარაგის ფოტოების bucket საჯაროა; უსაფრთხოების გამო მასში ატვირთვა შეჩერდა.",
                )
            db.sb.storage.update_bucket(bucket_id, options)
    _ready_buckets.add(bucket_id)


def _decode_image(data: dict) -> tuple[bytes, str, str]:
    value = data.get("data_url") or data.get("data")
    if not isinstance(value, str):
        raise HTTPException(status_code=400, detail="ფოტო ვერ წავიკითხე.")
    mime = str(data.get("mime_type") or "").lower()
    encoded = value
    if value.startswith("data:"):
        try:
            header, encoded = value.split(",", 1)
            mime = header[5:].split(";", 1)[0].lower()
        except ValueError:
            raise HTTPException(status_code=400, detail="ფოტოს ფორმატი არასწორია.") from None
    extension = ALLOWED_IMAGES.get(mime)
    if not extension:
        raise HTTPException(status_code=400, detail="დაშვებულია JPG, PNG და WEBP ფოტო.")
    try:
        content = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail="ფოტოს მონაცემები არასწორია.") from None
    if not content or len(content) > IMAGE_LIMIT_BYTES:
        raise HTTPException(status_code=413, detail="ფოტოს ზომა უნდა იყოს 5 მბ-ზე ნაკლები.")
    valid = (
        (mime == "image/jpeg" and content.startswith(b"\xff\xd8\xff"))
        or (mime == "image/png" and content.startswith(b"\x89PNG\r\n\x1a\n"))
        or (mime == "image/webp" and content[:4] == b"RIFF" and content[8:12] == b"WEBP")
    )
    if not valid:
        raise HTTPException(status_code=400, detail="ფაილის რეალური ფორმატი არ ემთხვევა ფოტოს ტიპს.")
    return content, mime, extension


def _signed_private_photo(path: str | None) -> str | None:
    if not path:
        return None
    result = db.sb.storage.from_(PRIVATE_IMAGE_BUCKET).create_signed_url(path, 300)
    if isinstance(result, dict):
        return result.get("signedURL") or result.get("signedUrl")
    return getattr(result, "signedURL", None) or getattr(result, "signedUrl", None)


def _public_storage_path(url: str) -> str | None:
    project_host = (urlsplit(db.SUPABASE_URL).hostname or "").lower()
    parsed = urlsplit(url)
    prefix = f"/storage/v1/object/public/{PUBLIC_IMAGE_BUCKET}/"
    if (parsed.hostname or "").lower() != project_host or not parsed.path.startswith(prefix):
        return None
    return unquote(parsed.path[len(prefix):]) or None


def _remove_storage(bucket_id: str, path: str | None):
    if path:
        try:
            db.sb.storage.from_(bucket_id).remove([path])
        except Exception as exc:
            print("DASHBOARD STORAGE CLEANUP ERROR:", repr(exc))


def _expense_fields(data: dict) -> dict:
    return {
        "expense_date": _iso_date(data, "expense_date", date.today()),
        "category": _text(data, "category", required=True, limit=100),
        "description": _text(data, "description", required=True, limit=300),
        "amount": _money(data, "amount", required=True, positive=True),
        "vendor": _text(data, "vendor", limit=180),
        "notes": _text(data, "notes", limit=1500),
        "updated_at": _now(),
    }


def _range_dates(start: str | None, end: str | None) -> tuple[date | None, date | None]:
    try:
        start_date = date.fromisoformat(start) if start else None
        end_date = date.fromisoformat(end) if end else None
    except ValueError:
        raise HTTPException(status_code=400, detail="თარიღის ფილტრი არასწორია.") from None
    if start_date and end_date and start_date > end_date:
        raise HTTPException(status_code=400, detail="საწყისი თარიღი საბოლოო თარიღზე გვიანაა.")
    return start_date, end_date


def _date_in_range(value: str | None, start: date | None, end: date | None) -> bool:
    if not value:
        return False
    try:
        item_day = date.fromisoformat(str(value)[:10])
    except ValueError:
        return False
    return (start is None or item_day >= start) and (end is None or item_day <= end)


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard_page(request: Request):
    _local_dashboard(request)
    page = Path(__file__).with_name("dashboard.html")
    return HTMLResponse(page.read_text(encoding="utf-8"))


@router.get("/dashboard/private")
def dashboard_legacy_redirect(request: Request):
    _local_dashboard(request)
    return RedirectResponse(url="/dashboard", status_code=308)


@router.get("/dashboard/api/inventory")
def inventory_list(request: Request, archived: bool = False):
    _local_dashboard(request)
    try:
        rows = _fetch_all("business_inventory", order_by="updated_at", descending=True)
        bags = db.get_all_bags()
        bag_by_id = {str(b["id"]): b for b in bags}
        result = []
        for row in rows:
            deleted = bool(row.get("deleted_at"))
            if deleted and not archived:
                continue
            item = dict(row)
            bag = bag_by_id.get(str(row.get("public_bag_id")))
            item["current_stock"] = int((bag or {}).get("stock") or 0)
            item["ad_photo_url"] = ((bag or {}).get("photos") or [None])[0]
            item["unit_cost_total"] = _unit_cost(row)
            item["line_cost_total"] = round(_unit_cost(row) * int(row.get("quantity") or 0), 2)
            item["inventory_photo_url"] = _signed_private_photo(row.get("inventory_photo_path"))
            result.append(item)
        return {"items": result}
    except HTTPException:
        raise
    except Exception as exc:
        _database_error(exc)


@router.post("/dashboard/api/inventory")
async def inventory_create(request: Request):
    _local_dashboard(request)
    try:
        payload = await request.json()
        arrival_status = payload.get("arrival_status", "in_transit")
        if arrival_status not in ("in_transit", "arrived"):
            raise HTTPException(status_code=400, detail="ჩამოსვლის სტატუსი არასწორია.")
        item = _inventory_fields(payload, arrival_status=arrival_status)
        if arrival_status == "arrived":
            item["arrived_at"] = _now()
        saved = db.sb.table("business_inventory").insert(item).execute().data[0]
        try:
            stock = item["quantity"] if arrival_status == "arrived" else 0
            created = db.sb.table("bags").insert(
                _public_bag_fields(item, photos=[], stock=stock, arrival_status=arrival_status)
            ).select("id").execute().data
            if not created:
                raise RuntimeError("Public catalog row was not returned")
            public_bag_id = created[0]["id"]
            db.sb.table("business_inventory").update({"public_bag_id": public_bag_id, "updated_at": _now()}).eq("id", saved["id"]).execute()
            saved["public_bag_id"] = public_bag_id
        except Exception:
            db.sb.table("business_inventory").delete().eq("id", saved["id"]).execute()
            raise
        return {"item": saved, "message": "ჩანთა მარაგშიც დაემატა და AI-ის კატალოგშიც შეიქმნა საჯარო ვერსია."}
    except HTTPException:
        raise
    except Exception as exc:
        _database_error(exc)


@router.put("/dashboard/api/inventory/{item_id}")
async def inventory_update(item_id: str, request: Request):
    _local_dashboard(request)
    try:
        old = _get_inventory_row(item_id)
        if old.get("deleted_at"):
            raise HTTPException(status_code=409, detail="არქივში გადატანილი ჩანთის რედაქტირება შეუძლებელია.")
        payload = await request.json()
        edits_stock = "available_stock" in payload
        if edits_stock:
            target = payload["available_stock"]
            if old["arrival_status"] != "arrived" or type(target) is not int or not 0 <= target <= 100000:
                raise HTTPException(400, "მარაგის რაოდენობა არასწორია.")
            payload["quantity"] = old["quantity"]
        item = _inventory_fields(payload, arrival_status=old["arrival_status"])
        item.pop("arrival_status", None)
        bag = _bag_by_id(old.get("public_bag_id"))
        if not bag:
            raise HTTPException(status_code=409, detail="AI-ის საჯარო ჩანთა ვერ მოიძებნა.")
        old_quantity = int(old.get("quantity") or 0)
        old_stock = int(bag.get("stock") or 0)
        sold_quantity = max(0, old_quantity - old_stock) if old.get("arrival_status") == "arrived" else 0
        new_stock = max(0, int(item["quantity"]) - sold_quantity) if old.get("arrival_status") == "arrived" else 0
        if edits_stock:
            if payload.get("expected_stock") != old_stock:
                raise HTTPException(409, "მარაგი შეიცვალა. განაახლე გვერდი და სცადე ხელახლა.")
            new_stock = target
            # Keep the purchased quantity for historical cost reporting.
            item["quantity"] = max(old_quantity, sold_quantity + new_stock)
        public_fields = _public_bag_fields(
            item,
            photos=list(bag.get("photos") or []),
            stock=new_stock,
            arrival_status=old["arrival_status"],
        )
        # Keep the two projections in sync; restore the public row if the private write fails.
        if not db.sb.table("bags").update(public_fields).eq("id", bag["id"]).eq("stock", old_stock).execute().data:
            raise HTTPException(409, "მარაგი შეიცვალა. განაახლე გვერდი და სცადე ხელახლა.")
        try:
            result = db.sb.table("business_inventory").update(item).eq("id", item_id).select("*").execute().data
            if not result:
                raise RuntimeError("Inventory update returned no row")
        except Exception:
            restore = {key: bag.get(key) for key in public_fields}
            db.sb.table("bags").update(restore).eq("id", bag["id"]).eq("stock", new_stock).execute()
            raise
        return {"item": result[0], "message": "მარაგის ჩანთა და AI-ის საჯარო კატალოგი განახლდა."}
    except HTTPException:
        raise
    except Exception as exc:
        _database_error(exc)


@router.post("/dashboard/api/inventory/{item_id}/arrive")
def inventory_mark_arrived(item_id: str, request: Request):
    _local_dashboard(request)
    try:
        row = _get_inventory_row(item_id)
        if row.get("deleted_at"):
            raise HTTPException(status_code=409, detail="არქივში გადატანილი ჩანთა ჩამოსულად ვერ მოინიშნება.")
        if row.get("arrival_status") == "arrived":
            return {"message": "ეს ჩანთა უკვე ჩამოსულად არის მონიშნული."}
        bag = _bag_by_id(row.get("public_bag_id"))
        if not bag:
            raise HTTPException(status_code=409, detail="AI-ის საჯარო ჩანთა ვერ მოიძებნა.")
        try:
            db.sb.table("business_inventory").update({"arrival_status": "arrived", "arrived_at": _now(), "updated_at": _now()}).eq("id", item_id).execute()
            db.sb.table("bags").update({"stock": int(row["quantity"]), "status": "active"}).eq("id", bag["id"]).execute()
        except Exception:
            db.sb.table("business_inventory").update({"arrival_status": "in_transit", "arrived_at": None, "updated_at": _now()}).eq("id", item_id).execute()
            raise
        return {"message": "ჩანთა ჩამოსულად მოინიშნა და შესაბამისი მარაგი AI-ის კატალოგშიც განახლდა."}
    except HTTPException:
        raise
    except Exception as exc:
        _database_error(exc)


@router.delete("/dashboard/api/inventory/{item_id}")
def inventory_archive(item_id: str, request: Request):
    _local_dashboard(request)
    try:
        row = _get_inventory_row(item_id)
        bag = _bag_by_id(row.get("public_bag_id"))
        old_public_photos = list((bag or {}).get("photos") or [])
        result = db.sb.rpc("delete_dashboard_inventory", {"p_inventory_id": item_id}).execute().data
        if isinstance(result, list):
            result = result[0] if result else {}
        if isinstance(result, str):
            result = json.loads(result)
        _remove_storage(PRIVATE_IMAGE_BUCKET, row.get("inventory_photo_path"))
        if not (result or {}).get("preserve_public_photos"):
            for url in old_public_photos:
                _remove_storage(PUBLIC_IMAGE_BUCKET, _public_storage_path(url))
        message = "ჩანთა სრულად წაიშალა მარაგისა და AI კატალოგის ჩანაწერებიდან."
        if int((result or {}).get("orders_preserved") or 0):
            message += " მასთან დაკავშირებული ორდერების ისტორიული დეტალები შენარჩუნდა."
        return {"message": message}
    except HTTPException:
        raise
    except Exception as exc:
        _database_error(exc)


@router.post("/dashboard/api/inventory/{item_id}/photo")
async def inventory_upload_photo(item_id: str, request: Request):
    _local_dashboard(request)
    try:
        row = _get_inventory_row(item_id)
        if row.get("deleted_at"):
            raise HTTPException(status_code=409, detail="არქივში მყოფ ჩანთას ფოტოს ვერ დაუმატებ.")
        payload = await request.json()
        content, mime, extension = _decode_image(payload)
        bag = _bag_by_id(row.get("public_bag_id"))
        if not bag:
            raise HTTPException(status_code=409, detail="AI კატალოგის ჩანთა ვერ მოიძებნა.")
        _bucket_ready(PRIVATE_IMAGE_BUCKET, public=False)
        _bucket_ready(PUBLIC_IMAGE_BUCKET, public=True)
        private_path = f"{item_id}/{uuid.uuid4().hex}{extension}"
        public_path = f"{bag['id']}/stock/{uuid.uuid4().hex}{extension}"
        uploaded_private = False
        uploaded_public = False
        public_row_updated = False
        old_public_photos = list(bag.get("photos") or [])
        try:
            db.sb.storage.from_(PRIVATE_IMAGE_BUCKET).upload(
                private_path, content, {"content-type": mime, "cache-control": "3600"}
            )
            uploaded_private = True
            db.sb.storage.from_(PUBLIC_IMAGE_BUCKET).upload(
                public_path, content, {"content-type": mime, "cache-control": "3600"}
            )
            uploaded_public = True
            public_url = db.sb.storage.from_(PUBLIC_IMAGE_BUCKET).get_public_url(public_path)
            db.sb.table("bags").update({"photos": [public_url]}).eq("id", bag["id"]).execute()
            public_row_updated = True
            updated = (
                db.sb.table("business_inventory")
                .update({"inventory_photo_path": private_path, "updated_at": _now()})
                .eq("id", item_id)
                .select("id")
                .execute()
                .data
            )
            if not updated:
                raise RuntimeError("Inventory photo path was not saved")
        except Exception:
            if public_row_updated:
                db.sb.table("bags").update({"photos": old_public_photos}).eq("id", bag["id"]).execute()
            if uploaded_public:
                _remove_storage(PUBLIC_IMAGE_BUCKET, public_path)
            if uploaded_private:
                _remove_storage(PRIVATE_IMAGE_BUCKET, private_path)
            raise
        _remove_storage(PRIVATE_IMAGE_BUCKET, row.get("inventory_photo_path"))
        for old_url in old_public_photos:
            _remove_storage(PUBLIC_IMAGE_BUCKET, _public_storage_path(old_url))
        return {
            "photo_url": _signed_private_photo(private_path),
            "ad_photo_url": public_url,
            "message": "მარაგის ფოტო დაცულ bucket-ში შეინახა და AI კატალოგშიც აისახა.",
        }
    except HTTPException:
        raise
    except Exception as exc:
        _database_error(exc)


@router.post("/dashboard/api/catalog/sync-inventory-photos")
def catalog_sync_inventory_photos(request: Request):
    """Project existing owner inventory photos into the AI catalog if no ad photo exists yet."""
    _local_dashboard(request)
    try:
        inventory = [row for row in _fetch_all("business_inventory") if not row.get("deleted_at")]
        bags = db.get_ai_catalog_bags()
        bag_by_id = {str(b["id"]): b for b in bags}
        photo_copies = 0
        status_updates = 0
        for row in inventory:
            bag = bag_by_id.get(str(row.get("public_bag_id")))
            if not bag:
                continue
            expected_status = (
                "active" if int(bag.get("stock") or 0) > 0
                else "in_transit" if row.get("arrival_status") == "in_transit"
                else "sold_out"
            )
            if bag.get("status") != expected_status:
                db.sb.table("bags").update({"status": expected_status}).eq("id", bag["id"]).execute()
                bag["status"] = expected_status
                status_updates += 1
            if bag.get("photos") or not row.get("inventory_photo_path"):
                continue
            try:
                _bucket_ready(PRIVATE_IMAGE_BUCKET, public=False)
                _bucket_ready(PUBLIC_IMAGE_BUCKET, public=True)
                content = db.sb.storage.from_(PRIVATE_IMAGE_BUCKET).download(row["inventory_photo_path"])
                if not isinstance(content, bytes):
                    content = bytes(content)
                suffix = Path(row["inventory_photo_path"]).suffix.lower()
                extension = suffix if suffix in ALLOWED_IMAGES.values() else ".jpg"
                mime = next((key for key, value in ALLOWED_IMAGES.items() if value == extension), "image/jpeg")
                public_path = f"{bag['id']}/stock/{uuid.uuid4().hex}{extension}"
                db.sb.storage.from_(PUBLIC_IMAGE_BUCKET).upload(
                    public_path, content, {"content-type": mime, "cache-control": "3600"}
                )
                public_url = db.sb.storage.from_(PUBLIC_IMAGE_BUCKET).get_public_url(public_path)
                db.sb.table("bags").update({"photos": [public_url]}).eq("id", bag["id"]).execute()
                bag["photos"] = [public_url]
                photo_copies += 1
            except Exception as exc:
                print("DASHBOARD INVENTORY PHOTO SYNC ERROR:", repr(exc))
        return {"photo_copies": photo_copies, "status_updates": status_updates}
    except HTTPException:
        raise
    except Exception as exc:
        _database_error(exc)


@router.get("/dashboard/api/catalog")
def catalog_list(request: Request):
    _local_dashboard(request)
    try:
        bags = db.get_ai_catalog_bags()
        return {"items": [
            {
                **{key: bag.get(key) for key in (
                "id", "name", "brand", "model", "description", "price", "material",
                "size", "dimensions", "color", "photos", "stock", "status", "created_at",
                )},
                "photo_replaced": bool(bag.get("photos")) and not any(
                    (_public_storage_path(url) or "").startswith(f"{bag['id']}/stock/")
                    for url in bag.get("photos") or []
                ),
            }
            for bag in bags
        ]}
    except Exception as exc:
        _database_error(exc)


@router.post("/dashboard/api/catalog/{bag_id}/photo")
async def catalog_upload_photo(bag_id: str, request: Request):
    _local_dashboard(request)
    try:
        bag = _bag_by_id(bag_id)
        if not bag or bag.get("archived_at"):
            raise HTTPException(status_code=404, detail="AI-ის კატალოგში ჩანთა ვერ მოიძებნა.")
        payload = await request.json()
        content, mime, extension = _decode_image(payload)
        _bucket_ready(PUBLIC_IMAGE_BUCKET, public=True)
        path = f"{bag_id}/ad/{uuid.uuid4().hex}{extension}"
        db.sb.storage.from_(PUBLIC_IMAGE_BUCKET).upload(
            path, content, {"content-type": mime, "cache-control": "3600"}
        )
        public_url = db.sb.storage.from_(PUBLIC_IMAGE_BUCKET).get_public_url(path)
        try:
            db.sb.table("bags").update({"photos": [public_url]}).eq("id", bag_id).execute()
        except Exception:
            _remove_storage(PUBLIC_IMAGE_BUCKET, path)
            raise
        for old_url in bag.get("photos") or []:
            _remove_storage(PUBLIC_IMAGE_BUCKET, _public_storage_path(old_url))
        return {"photo_url": public_url, "message": "სარეკლამო ფოტო შეიცვალა; AI-ის კატალოგში მხოლოდ ახალი ფოტოა."}
    except HTTPException:
        raise
    except Exception as exc:
        _database_error(exc)


@router.get("/dashboard/api/orders")
def orders_list(request: Request):
    _local_dashboard(request)
    try:
        orders = _fetch_all("orders", order_by="created_at", descending=True)
        bag_ids = list(dict.fromkeys(str(o["bag_id"]) for o in orders if o.get("bag_id")))
        bag_rows = db.get_bags_by_ids(bag_ids)
        bag_names = {str(row["id"]): row.get("name") for row in bag_rows}
        for order in orders:
            order["bag_name"] = bag_names.get(str(order.get("bag_id"))) or order.get("bag_name_snapshot") or "ჩანთა წაშლილია"
            order["delivery_status"] = order.get("delivery_status") or (
                "delivered" if order.get("status") == "delivered" or order.get("delivered_at") else "pending"
            )
            order["is_paid"] = bool(order.get("payment_received_at"))
            payable_order = order.get("status") in ("confirmed", "delivered")
            order["courier_due"] = bool(
                payable_order and order.get("payment_method") == "courier" and not order["is_paid"]
            )
            if order["is_paid"]:
                order["payment_status"] = "paid"
            elif order["courier_due"]:
                order["payment_status"] = "courier_due"
            elif payable_order and order.get("payment_method") == "transfer":
                order["payment_status"] = "transfer_review"
            else:
                order["payment_status"] = "pending_order"
            order["amount_due"] = (
                max(0.0, round(float(order.get("total") or 0) - float(order.get("payment_received_amount") or 0), 2))
                if order["courier_due"] else 0.0
            )
        return {"items": orders}
    except Exception as exc:
        _database_error(exc)


@router.delete("/dashboard/api/orders/{order_id}")
def order_delete(order_id: str, request: Request):
    _local_dashboard(request)
    if not _ORDER_ID_RE.fullmatch(order_id):
        raise HTTPException(status_code=400, detail="შეკვეთის ნომერი არასწორია.")
    try:
        deleted = db.sb.table("orders").delete().eq("id", order_id).execute().data
    except Exception as exc:
        _database_error(exc)
    if not deleted:
        raise HTTPException(status_code=404, detail="შეკვეთა ვერ მოიძებნა.")
    return {"message": "შეკვეთა მონაცემთა ბაზიდან წაიშალა."}


@router.patch("/dashboard/api/orders/{order_id}")
async def order_update(order_id: str, request: Request):
    _local_dashboard(request)
    try:
        if not _ORDER_ID_RE.fullmatch(order_id):
            raise HTTPException(status_code=400, detail="შეკვეთის ნომერი არასწორია.")
        payload = await request.json()
        rows = db.sb.table("orders").select("*").eq("id", order_id).limit(1).execute().data or []
        if not rows:
            raise HTTPException(status_code=404, detail="შეკვეთა ვერ მოიძებნა.")
        order = rows[0]
        action = payload.get("action")
        if action == "mark_paid":
            if order.get("status") not in ("confirmed", "delivered"):
                raise HTTPException(status_code=409, detail="გადასახდელად მხოლოდ დადასტურებული/გაყიდული შეკვეთა მოინიშნება.")
            amount = round(float(order.get("total") or 0), 2)
            changes = {
                "payment_received_at": _now(),
                "payment_received_amount": amount,
                "payment_received_by": "dashboard",
            }
            # Older orders predate the database snapshot trigger. Capture their
            # product cost when the owner confirms payment, if inventory exists.
            if order.get("item_cost_snapshot") is None and order.get("bag_id"):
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
                    changes["item_cost_snapshot"] = _unit_cost(inventory_rows[0])
            if order.get("item_price_snapshot") is None:
                changes["item_price_snapshot"] = round(
                    max(0.0, amount - float(order.get("delivery_fee") or 0)), 2
                )
        elif action == "mark_unpaid":
            changes = {"payment_received_at": None, "payment_received_amount": 0, "payment_received_by": None}
        elif action in ("mark_delivered", "set_delivery_status"):
            if action == "mark_delivered" and order.get("status") not in ("confirmed", "delivered"):
                raise HTTPException(status_code=409, detail="მიწოდებულად მხოლოდ დადასტურებული შეკვეთა მოინიშნება.")
            delivery_status = "delivered" if action == "mark_delivered" else payload.get("delivery_status")
            if delivery_status not in ("pending", "shipped", "delivered"):
                raise HTTPException(status_code=400, detail="მიწოდების სტატუსი არასწორია.")
            changes = {"delivery_status": delivery_status}
            if delivery_status == "pending":
                changes.update({"shipped_at": None, "delivered_at": None})
            elif delivery_status == "shipped":
                changes.update({"shipped_at": order.get("shipped_at") or _now(), "delivered_at": None})
            else:
                changes.update({
                    "shipped_at": order.get("shipped_at") or _now(),
                    "delivered_at": order.get("delivered_at") or _now(),
                })
        else:
            raise HTTPException(status_code=400, detail="შეკვეთის მოქმედება არასწორია.")
        updated = db.sb.table("orders").update(changes).eq("id", order_id).select("*").execute().data
        if not updated:
            raise HTTPException(status_code=404, detail="შეკვეთა ვერ განახლდა.")
        message = "მიწოდების სტატუსი განახლდა." if action in ("mark_delivered", "set_delivery_status") else "შეკვეთის მონაცემები განახლდა."
        return {"item": updated[0], "message": message}
    except HTTPException:
        raise
    except Exception as exc:
        _database_error(exc)


@router.post("/dashboard/api/orders")
async def order_create(request: Request):
    _local_dashboard(request)
    try:
        payload = await request.json()
        bag_id = _text(payload, "bag_id", required=True, limit=36)
        if not _UUID_RE.fullmatch(bag_id or ""):
            raise HTTPException(status_code=400, detail="ჩანთა არასწორად არის არჩეული.")
        bag = _bag_by_id(bag_id)
        if not bag:
            raise HTTPException(status_code=404, detail="AI კატალოგში ჩანთა ვერ მოიძებნა.")
        if int(bag.get("stock") or 0) < 1:
            raise HTTPException(status_code=409, detail="ხელით ორდერისთვის ჩამოსული, ხელმისაწვდომი მარაგი უნდა იყოს.")
        client_name = _text(payload, "client_name", required=True, limit=180)
        phone = _text(payload, "phone", required=True, limit=80)
        address = _text(payload, "address", required=True, limit=500)
        payment_method = payload.get("payment_method")
        if payment_method not in ("courier", "transfer"):
            raise HTTPException(status_code=400, detail="აირჩიე გადახდის მეთოდი.")
        item_price = _money(payload, "item_price", required=True)
        delivery_fee = _money(payload, "delivery_fee")
        paid = payment_method == "transfer" or payload.get("is_paid") is True
        result = db.sb.rpc("create_dashboard_order", {
            "p_bag_id": bag_id,
            "p_client_name": client_name,
            "p_phone": phone,
            "p_address": address,
            "p_payment_method": payment_method,
            "p_item_price": item_price,
            "p_delivery_fee": delivery_fee,
            "p_is_paid": paid,
        }).execute().data
        if isinstance(result, list):
            result = result[0] if result else None
        if isinstance(result, str):
            import json
            result = json.loads(result)
        if not isinstance(result, dict):
            raise RuntimeError("Manual order RPC returned no order")
        return {"item": result, "message": "ხელით დამატებული შეკვეთა ჩაიწერა და მარაგი განახლდა."}
    except HTTPException:
        raise
    except Exception as exc:
        if "NO_STOCK" in str(exc):
            raise HTTPException(status_code=409, detail="ჩანთა ამოიწურა; ორდერი არ დამატებულა.") from None
        _database_error(exc)


@router.get("/dashboard/api/expenses")
def expenses_list(request: Request, archived: bool = False):
    _local_dashboard(request)
    try:
        rows = _fetch_all("business_expenses", order_by="expense_date", descending=True)
        return {"items": [row for row in rows if archived or not row.get("deleted_at")]}
    except Exception as exc:
        _database_error(exc)


@router.post("/dashboard/api/expenses")
async def expense_create(request: Request):
    _local_dashboard(request)
    try:
        payload = await request.json()
        saved = db.sb.table("business_expenses").insert(_expense_fields(payload)).execute().data
        return {"item": saved[0] if saved else None, "message": "ხარჯი დაემატა."}
    except HTTPException:
        raise
    except Exception as exc:
        _database_error(exc)


@router.put("/dashboard/api/expenses/{expense_id}")
async def expense_update(expense_id: str, request: Request):
    _local_dashboard(request)
    try:
        if not _UUID_RE.fullmatch(expense_id):
            raise HTTPException(status_code=400, detail="ხარჯის ნომერი არასწორია.")
        payload = await request.json()
        changes = _expense_fields(payload)
        rows = db.sb.table("business_expenses").update(changes).eq("id", expense_id).is_("deleted_at", "null").select("*").execute().data
        if not rows:
            raise HTTPException(status_code=404, detail="ხარჯი ვერ მოიძებნა.")
        return {"item": rows[0], "message": "ხარჯი განახლდა."}
    except HTTPException:
        raise
    except Exception as exc:
        _database_error(exc)


@router.delete("/dashboard/api/expenses/{expense_id}")
def expense_archive(expense_id: str, request: Request):
    _local_dashboard(request)
    try:
        if not _UUID_RE.fullmatch(expense_id):
            raise HTTPException(status_code=400, detail="ხარჯის ნომერი არასწორია.")
        rows = db.sb.table("business_expenses").update({"deleted_at": _now(), "updated_at": _now()}).eq("id", expense_id).is_("deleted_at", "null").select("id").execute().data
        if not rows:
            raise HTTPException(status_code=404, detail="ხარჯი ვერ მოიძებნა.")
        return {"message": "ხარჯი წაიშალა აქტიური ხარჯებიდან."}
    except HTTPException:
        raise
    except Exception as exc:
        _database_error(exc)


@router.get("/dashboard/api/overview")
def overview(request: Request, start: str | None = None, end: str | None = None):
    _local_dashboard(request)
    start_date, end_date = _range_dates(start, end)
    try:
        inventory = _fetch_all("business_inventory")
        expenses = [e for e in _fetch_all("business_expenses") if not e.get("deleted_at")]
        orders = _fetch_all("orders")
        bags = db.get_all_bags()
        stock_by_bag = {str(b["id"]): int(b.get("stock") or 0) for b in bags}
        active_inventory = [i for i in inventory if not i.get("deleted_at")]
        in_transit_units = sum(int(i.get("quantity") or 0) for i in active_inventory if i.get("arrival_status") == "in_transit")
        arrived_units = sum(stock_by_bag.get(str(i.get("public_bag_id")), 0) for i in active_inventory if i.get("arrival_status") == "arrived")
        in_transit_value = sum(_unit_cost(i) * int(i.get("quantity") or 0) for i in active_inventory if i.get("arrival_status") == "in_transit")
        remaining_stock_value = sum(_unit_cost(i) * stock_by_bag.get(str(i.get("public_bag_id")), 0) for i in active_inventory if i.get("arrival_status") == "arrived")
        inventory_purchase = sum(
            _unit_cost(i) * int(i.get("quantity") or 0)
            for i in inventory
            if _date_in_range(i.get("purchase_date"), start_date, end_date)
        )
        period_expenses = [e for e in expenses if _date_in_range(e.get("expense_date"), start_date, end_date)]
        operating_expenses = sum(float(e.get("amount") or 0) for e in period_expenses)
        paid_orders = [o for o in orders if o.get("payment_received_at") and _date_in_range(o.get("payment_received_at"), start_date, end_date)]
        unpaid_orders = [
            o for o in orders
            if o.get("status") in ("confirmed", "delivered")
            and o.get("payment_method") == "courier"
            and not o.get("payment_received_at")
        ]
        paid_income = sum(float(o.get("payment_received_amount") or o.get("total") or 0) for o in paid_orders)
        delivery_collected = sum(min(float(o.get("delivery_fee") or 0), float(o.get("payment_received_amount") or o.get("total") or 0)) for o in paid_orders)
        product_income = sum(
            max(0.0, float(
                o.get("item_price_snapshot")
                if o.get("item_price_snapshot") is not None
                else max(0.0, float(o.get("total") or 0) - float(o.get("delivery_fee") or 0))
            ))
            for o in paid_orders
        )
        cogs_known = sum(float(o.get("item_cost_snapshot") or 0) for o in paid_orders if o.get("item_cost_snapshot") is not None)
        cogs_unknown = sum(1 for o in paid_orders if o.get("item_cost_snapshot") is None)
        net_profit = paid_income - cogs_known - operating_expenses
        cash_costs = inventory_purchase + operating_expenses
        unpaid_amount = sum(max(0.0, float(o.get("total") or 0) - float(o.get("payment_received_amount") or 0)) for o in unpaid_orders)
        category_totals: dict[str, float] = {}
        for expense in period_expenses:
            category = str(expense.get("category") or "სხვა")
            category_totals[category] = category_totals.get(category, 0.0) + float(expense.get("amount") or 0)
        return {
            "period": {"start": start, "end": end},
            "inventory": {
                "active_items": len(active_inventory),
                "in_transit_units": in_transit_units,
                "arrived_stock_units": arrived_units,
                "in_transit_value": round(in_transit_value, 2),
                "remaining_stock_value": round(remaining_stock_value, 2),
            },
            "payments_due": {"count": len(unpaid_orders), "amount": round(unpaid_amount, 2)},
            "finance": {
                "paid_income": round(paid_income, 2),
                "product_income": round(product_income, 2),
                "delivery_collected": round(delivery_collected, 2),
                "cogs": round(cogs_known, 2),
                "cogs_unknown_orders": cogs_unknown,
                "gross_profit": round(product_income - cogs_known, 2),
                "gross_profit_margin_percent": round((product_income - cogs_known) / paid_income * 100, 2) if paid_income > 0 else None,
                "operating_expenses": round(operating_expenses, 2),
                "net_profit": round(net_profit, 2),
                "net_profit_margin_percent": round(net_profit / paid_income * 100, 2) if paid_income > 0 else None,
                "inventory_purchases": round(inventory_purchase, 2),
                "total_cash_costs": round(cash_costs, 2),
                "cash_balance_change": round(paid_income - cash_costs, 2),
                "expense_categories": category_totals,
            },
        }
    except HTTPException:
        raise
    except Exception as exc:
        _database_error(exc)

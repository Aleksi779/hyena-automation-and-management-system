"""შეკვეთის ლოგიკა (ჩამოთვლილი ტექსტები, საკურიერო, ჯამი). გარე ბიბლიოთეკები არ სჭირდება."""
import re

# საკურიერო (ლარი): თბილისი / სხვა ქალაქი / სოფელი და მაღალმთიანი რაიონი
FEES = {"tbilisi": 7, "city": 8, "village": 10}

ORDER_PROCESSING = "თქვენს შეკვეთას ახლავე გავაფორმებთ 💛"
PAYMENT_QUESTION = "თანხას კურიერთან გადაიხდით თუ ანგარიშზე ჩარიცხავთ? 💛"
COURIER_CONFIRM = ["თქვენი შეკვეთა დადასტურებულია ✅", "გმადლობთ რომ აგვირჩიეთ 💛"]
TRANSFER_ASK_SCREENSHOT = "გთხოვთ ჩააგდოთ ჩარიცხვის სქრინი 💛"
SCREENSHOT_THANKS = "გმადლობთ 💛 გადახდას გადავამოწმებთ და დაგიდასტურებთ."  # ახლა აღარ იგზავნება (სქრინის მერე ბოტი ჩუმდება)
THANKS_REPLY = "მადლობა თქვენ 💛"

# !!! ყალბი სატესტო რეკვიზიტები. ჩაანაცვლე ნამდვილით.
BANK_DETAILS = (
    "მიმღები: ტესტ ტესტაძე\n"
    "ბანკი: ტესტ ბანკი\n"
    "IBAN: GE00TB0000000000000000"
)

_THANKS_RE = re.compile(r"\S*(?:მადლ|madlob|thank|მერსი)\S*", re.IGNORECASE)


def is_thanks(text: str) -> bool:
    """მხოლოდ მადლობაა? (მადლობის სიტყვის გარდა მაქსიმუმ 2 სიტყვა და კითხვის ნიშანი არ არის)"""
    t = (text or "").strip()
    if not t or "?" in t:
        return False
    if not _THANKS_RE.search(t):
        return False
    rest = _THANKS_RE.sub(" ", t)
    words = re.findall(r"[^\W\d_]+", rest)
    return len(words) <= 2


def money(x) -> str:
    x = float(x)
    return str(int(x)) if x == int(x) else f"{x:.2f}".rstrip("0").rstrip(".")


def summary_text(price: float, fee: float, total: float) -> str:
    return (
        f"ჩანთის ფასი: {money(price)} ლარი\n"
        f"საკურიერო: {money(fee)} ლარი\n\n"
        f"💚 ჯამი გადასახდელი: {money(total)} ლარი"
    )


def transfer_messages(total: float) -> list[str]:
    return [
        f"საბანკო რეკვიზიტები:\n{BANK_DETAILS}\n\nგადასარიცხი თანხა: {money(total)} ლარი",
        TRANSFER_ASK_SCREENSHOT,
    ]


_CONTACT_LABELS = {"name": "სახელი და გვარი", "address": "ზუსტი მისამართი", "phone": "ტელეფონის ნომერი"}


def recipient_prompt(order: dict) -> str | None:
    missing = [label for key, label in _CONTACT_LABELS.items() if not order.get(key)]
    if not missing:
        return None
    fields = ", ".join(missing[:-1]) + " და " + missing[-1] if len(missing) > 1 else missing[0]
    return f"შეკვეთის გასაფორმებლად გთხოვთ, მოგვწეროთ {fields} 💛"


_PHONE = re.compile(r"(?<!\d)(?:\+?995[ -]*)?5(?:[ -]*\d){8}(?!\d)")


def payment_reply(text: str, review: dict) -> dict | None:
    """Resolve a plain payment choice from the already quoted order."""
    choice = text.strip().lower().rstrip(".! ")
    if choice in ("ჩარიცხვით", "გადარიცხვით", "ჩავრიცხავ", "გადავრიცხავ", "ანგარიშზე ჩარიცხვით"):
        method = "transfer"
    elif choice in ("კურიერთან", "კურიერთან გადახდა", "კურიერთან გადავიხდი", "ნაღდით კურიერთან"):
        method = "courier"
    else:
        return None
    saved = review.get("order") or {}
    if not review.get("bag_selection_verified") or not saved.get("bag_id") or saved.get("zone") not in FEES:
        return None
    if not all(saved.get(field) for field in _CONTACT_LABELS):
        return None
    return {
        "order": {"status": "info_complete", "bag_id": saved["bag_id"],
                  "delivery_zone": saved["zone"], "payment_method": method,
                  **{key: saved[key] for key in _CONTACT_LABELS}},
        "needs_human": False, "reason": "", "replies": [], "send_photos_of": [],
        "matched_bag_ids": [], "confidence": 0.0,
    }


def _literal_contact(field: str, proposed: str, messages: list[str]) -> str | None:
    """Return the customer's actual spelling, spacing and phone formatting."""
    if not proposed:
        return None
    if field == "phone":
        digits = re.sub(r"\D", "", proposed)
        if len(digits) < 9:
            return None
        pattern = r"(?<!\d)\+?" + r"[\s().-]*".join(digits) + r"(?!\d)"
    else:
        pattern = r"(?<!\w)" + r"\s+".join(map(re.escape, proposed.split())) + r"(?!\w)"
    for message in messages:
        match = re.search(pattern, message, re.IGNORECASE)
        if match:
            return match.group()
    return None


def _contact_line(text: str) -> dict:
    """Recognize an unambiguous name, street address and mobile number in one message."""
    parts = [part.strip() for part in re.split(r"[,;\n]+", text) if part.strip()]
    if len(parts) != 3:
        return {}
    phones = [part for part in parts if _PHONE.fullmatch(part)]
    if len(phones) != 1:
        return {}
    parts.remove(phones[0])
    names = [part for part in parts if re.fullmatch(r"[^\W\d_]+(?:[- ][^\W\d_]+){1,2}", part)]
    if len(names) != 1:
        return {}
    parts.remove(names[0])
    address = parts[0]
    if not re.search(r"[^\W\d_]", address) or not re.search(r"\d", address):
        return {}
    return {"name": names[0], "address": address, "phone": phones[0]}


def is_recipient_reply(text: str, order: dict) -> bool:
    """A contact-only message supplies no new evidence for choosing a bag."""
    if _contact_line(text):
        return True
    remaining = text
    for field in _CONTACT_LABELS:
        value = _literal_contact(field, (order.get(field) or "").strip(), [remaining])
        if value:
            remaining = remaining.replace(value, "", 1)
    return remaining != text and not remaining.strip(" \n\t,;.")


def preserve_recipient(result: dict, review: dict, stage: str | None, history: list[dict], text: str):
    order = result["order"]
    saved = review.get("order") or {}
    if order.get("status") not in ("collecting", "info_complete") and not result.get("needs_human"):
        return
    # A payment answer may only set the method. Never re-transcribe a quoted recipient.
    if stage == "summary_sent" and all(saved.get(key) for key in _CONTACT_LABELS):
        for key in _CONTACT_LABELS:
            order[key] = saved[key]
        order["delivery_zone"] = saved.get("zone")
        return

    messages = [text] + [
        (m.get("content") or "").split("[კლიენტმა ", 1)[0]
        for m in reversed(history) if m.get("role") == "client"
    ]
    fields = _contact_line(text) if order["status"] == "info_complete" else {}
    missing = []
    for key, label in _CONTACT_LABELS.items():
        proposed = (fields.get(key) or order.get(key) or "").strip()
        previous = saved.get(key)
        if previous:
            # A correction must occur in the new message, never just in AI output.
            current = _literal_contact(key, proposed, [text])
            if key in review.get("locked_fields", []) or not current:
                order[key] = previous
                if key == "address" and saved.get("zone") in FEES:
                    order["delivery_zone"] = saved["zone"]
                continue
        value = _literal_contact(key, proposed, messages)
        if not value and key == "phone":
            phones = _PHONE.findall(text)
            if len(phones) == 1:
                value = phones[0]
        order[key] = value
        if not value and (proposed or order["status"] == "info_complete"):
            missing.append(label)

    if missing and not result.get("needs_human"):
        order.update(status="collecting", payment_method=None)
        result.update(replies=["გთხოვთ, კიდევ ერთხელ მოგვწეროთ " + ", ".join(missing) + " 💛"],
                      awaiting_answer=True, skipped_question=False)


def plan(result: dict, stage: str | None, bags_by_id: dict) -> dict:
    """
    AI-ს პასუხიდან და შეკვეთის ეტაპიდან გადაწყვეტს რა გაიგზავნოს და რა შეინახოს.
    stage: None | "summary_sent" | "awaiting_screenshot" | "done"
    გვერდითი ეფექტები არ აქვს, ბაზას და Messenger-ს არ ეხება.
    """
    out = {
        "replies": [], "stage": stage, "needs_human": False, "reason": "", "order": None,
        "save_draft": False, "payment_method": None, "reserve_stock": False, "overrode": False,
        "awaiting_answer": False, "skipped_question": False,
    }

    def escalate(reason: str) -> dict:
        out.update(needs_human=True, reason=reason, replies=[], save_draft=False,
                   payment_method=None, reserve_stock=False,
                   awaiting_answer=False, skipped_question=False)
        return out

    if result["needs_human"]:
        return escalate(result["reason"])

    order = result["order"]
    replies = [r for r in result["replies"] if r and r.strip()]

    if order["status"] == "info_complete" and stage in (None, "summary_sent"):
        bag = bags_by_id.get(order["bag_id"])
        digits = re.sub(r"\D", "", order["phone"] or "")
        if not (order["name"] and order["address"] and order["phone"]):
            return escalate("შეკვეთის მონაცემები არასრულია")
        if len(digits) < 9:
            return escalate(f"ტელეფონის ნომერი საეჭვოა: {order['phone']}")
        if not bag:
            return escalate("შეკვეთაში ჩანთა ვერ დადგინდა")
        if bag["stock"] <= 0 or bag["status"] == "sold_out":
            return escalate(f"ჩანთა '{bag['name']}' გაყიდულია, მაგრამ კლიენტი შეკვეთას აფორმებს")

        zone = order.get("delivery_zone")
        if zone == "no_city":
            return escalate("მისამართში ქალაქი/სოფელი არ წერია, სავარაუდოდ თბილისია. გადაამოწმე: " + str(order["address"]))
        if zone not in FEES:
            return escalate("მისამართიდან საკურიერო ზონა ვერ დადგინდა: " + str(order["address"]))

        price = float(bag["price"])
        fee = FEES[zone]
        total = price + fee
        method = order.get("payment_method")
        out["order"] = {
            "bag_id": order["bag_id"], "bag_name": bag["name"], "name": order["name"],
            "address": order["address"], "phone": order["phone"], "zone": zone,
            "price": price, "fee": fee, "total": total,
        }

        if stage is None:
            out["overrode"] = True
            out["save_draft"] = True
            summary = summary_text(price, fee, total)
            if method == "courier":
                out["overrode"] = True
                replies = [ORDER_PROCESSING] + list(COURIER_CONFIRM)
                out.update(stage="done", payment_method="courier", reserve_stock=True)
            elif method == "transfer":
                replies = [summary] + transfer_messages(total)
                out.update(stage="awaiting_screenshot", payment_method="transfer")
            else:
                replies = [summary, PAYMENT_QUESTION]
                out["stage"] = "summary_sent"
        else:  # summary_sent: ველოდებით გადახდის მეთოდს
            if method == "courier":
                out["overrode"] = True
                replies = list(COURIER_CONFIRM)
                out.update(stage="done", payment_method="courier", reserve_stock=True)
            elif method == "transfer":
                out["overrode"] = True
                replies = transfer_messages(total)
                out.update(stage="awaiting_screenshot", payment_method="transfer")
            # სხვა შემთხვევაში AI-ს ჩვეულებრივი პასუხი რჩება

    if not replies:
        return escalate("AI-მ ცარიელი პასუხი დააბრუნა")
    out["replies"] = replies

    # ხელახალი კითხვის ლოგიკისთვის: ელოდება თუ არა ბოტი პასუხს და გამოტოვა თუ არა კლიენტმა ძველი კითხვა
    if out["stage"] in ("done", "awaiting_screenshot"):
        pass
    elif out["overrode"]:
        out["awaiting_answer"] = out["stage"] == "summary_sent"  # გადახდის კითხვა
    else:
        out["awaiting_answer"] = bool(result.get("awaiting_answer"))
        out["skipped_question"] = out["awaiting_answer"] and bool(result.get("skipped_question"))
    return out

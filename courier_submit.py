import sys, json, re
from playwright.sync_api import sync_playwright
import os
from dotenv import load_dotenv

load_dotenv()

BASE = os.getenv("BOT_DATA_DIR") or os.path.dirname(os.path.abspath(__file__))
SESSION = os.path.join(BASE, "courier_session.json")
LOGIN_URL = "https://daydelivery.ge/company/login"
ADD_URL = "https://daydelivery.ge/company/add"
TEMP_TRANSFERS_URL = "https://daydelivery.ge/company/temptransfers"

DRY_RUN = "--dry-run" in sys.argv


def finish(ok, **kw):
    print(json.dumps({"ok": ok, **kw}))   # ensure_ascii სტანდარტულად True, მხოლოდ ASCII იბეჭდება
    sys.exit(0 if ok else 1)


def login(page, ctx):
    user, pwd = os.getenv("DAYDELIVERY_USER"), os.getenv("DAYDELIVERY_PASS")
    if not user or not pwd:
        return False
    page.goto(LOGIN_URL)
    page.get_by_placeholder("შესასვლელი სახელი").fill(user)
    page.get_by_placeholder("პაროლი").fill(pwd)
    page.get_by_role("link", name="შესვლა").click()
    page.wait_for_load_state("networkidle")
    if "login" in page.url.lower():
        return False
    ctx.storage_state(path=SESSION)
    return True


def norm_phone(phone: str) -> str:
    d = re.sub(r"\D", "", phone or "")
    if d.startswith("995") and len(d) > 9:
        d = d[3:]
    if len(d) == 10 and d.startswith("0"):
        d = d[1:]
    return d


CITY_SUFFIXES = ("ი", "ში", "ის", "ს", "თან", "დან", "იდან", "ზე", "ით", "მდე", "ამდე")


def _normalized_words(text: str) -> list[str]:
    return [
        word for word in (re.sub(r"[^\w]", "", part.casefold()) for part in re.split(r"[\s,;/]+", text or ""))
        if word
    ]


def _city_word_matches(word: str, city_word: str) -> bool:
    city_word = city_word.casefold()
    root = city_word[:-1] if city_word.endswith("ი") else city_word
    forms = {city_word, root, *(root + suffix for suffix in CITY_SUFFIXES)}
    return word.casefold() in forms


def _city_match_size(words: list[str], start: int, option: str) -> int | None:
    city_words = _normalized_words(option)
    if not city_words or start + len(city_words) > len(words):
        return None
    if words[start:start + len(city_words) - 1] != city_words[:-1]:
        return None
    if not _city_word_matches(words[start + len(city_words) - 1], city_words[-1]):
        return None
    return len(city_words)


def pick_city(address: str, zone: str, options: list[str]):
    """ქალაქს ჯერ მისამართის დასაწყისში ეძებს; აბრუნებს (ოფცია, ნაპოვნი ტექსტი)."""
    raw_words = [
        word for word in re.split(r"[\s,;/]+", (address or "").strip())
        if re.sub(r"[^\w]", "", word.casefold())
    ]
    words = _normalized_words(address or "")
    ranked_options = sorted(
        (option.strip() for option in options if option.strip()),
        key=lambda option: (len(_normalized_words(option)), len(option)),
        reverse=True,
    )

    if zone == "tbilisi" or "tbilisi" in (address or "").casefold():
        for option in ranked_options:
            if option.casefold().startswith("თბილის"):
                for index in range(len(words)):
                    size = _city_match_size(words, index, option)
                    if size:
                        return option, " ".join(raw_words[index:index + size])
                for index, word in enumerate(words):
                    if word == "tbilisi":
                        return option, raw_words[index]
                return option, None

    # მისამართის პირველი სიტყვა უმეტესად ქალაქია; ეს თავიდან აცილებს
    # „რუსთაველის“-ში „რუსთავი“-ს შეცდომით ამოცნობას.
    for option in ranked_options:
        size = _city_match_size(words, 0, option)
        if size:
            return option, " ".join(raw_words[:size])

    # თუ ქალაქი მისამართის სხვა ნაწილში წერია, მთელი სიტყვით/ქალაქის
    # გავრცელებული ბრუნვის დაბოლოებებით მოძებნე და არა ქვესტრიქონით.
    for index in range(1, len(words)):
        for option in ranked_options:
            size = _city_match_size(words, index, option)
            if size:
                return option, " ".join(raw_words[index:index + size])
    return None, None


def strip_city(address: str, matched_city: str | None) -> str:
    if not matched_city:
        return address.strip()
    raw_words = [
        word for word in re.split(r"[\s,;/]+", address.strip())
        if re.sub(r"[^\w]", "", word.casefold())
    ]
    words = _normalized_words(address)
    target = _normalized_words(matched_city)
    for index in range(len(words) - len(target) + 1):
        if words[index:index + len(target)] == target:
            del raw_words[index:index + len(target)]
            break
    return " ".join(raw_words).strip() or address.strip()


order = json.loads(sys.argv[1])
courier_pays = order["payment_method"] == "courier"   # კურიერთან გადახდა
amount = order["total"] if courier_pays else 0
amount = int(amount) if float(amount) == int(amount) else amount
parts = order["name"].split()
first, last = parts[0], " ".join(parts[1:])
submission_attempted = False
form_shot = os.path.join(BASE, "order_form.png")
result_shot = os.path.join(BASE, "order_result.png")

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    VIEWPORT = {"width": 1920, "height": 1200}
    ctx = browser.new_context(storage_state=SESSION, viewport=VIEWPORT) if os.path.exists(SESSION) else browser.new_context(viewport=VIEWPORT)
    page = ctx.new_page()
    try:
        page.goto(ADD_URL)
        page.wait_for_load_state("networkidle")
        if "login" in page.url.lower():
            if not login(page, ctx):
                page.screenshot(path=os.path.join(BASE, "last_order.png"))
                finish(False, error="login_failed")
            page.goto(ADD_URL)
            page.wait_for_load_state("networkidle")
            if "login" in page.url.lower():
                page.screenshot(path=os.path.join(BASE, "last_order.png"))
                finish(False, error="session_expired")

        # გადახდის ტიპი: ყოველთვის ბარათი (ამ საიტზე id არის payer_type_id)
        page.locator("#select2-payer_type_id-container").click()
        page.get_by_role("option", name="ბარათი", exact=True).click()

        # გადამხდელი: კურიერთან გადახდა = მიმღები, ჩარიცხვა = გამომგზავნი (id: payment_type_id)
        page.locator("#select2-payment_type_id-container").click()
        page.get_by_role("option", name="მიმღები" if courier_pays else "გამომგზავნი", exact=True).click()

        page.locator("#weight").fill("1")
        page.locator("#amount").fill(str(amount))

        # ქალაქი
        page.get_by_role("textbox", name="---").click()
        options = page.get_by_role("option").all_inner_texts()
        city, matched_city = pick_city(order["address"], order.get("zone"), options)
        if not city:
            page.screenshot(path=os.path.join(BASE, "last_order.png"))
            finish(False, error="city_not_found", address=order["address"])
        page.get_by_role("option", name=city, exact=True).click()

        page.locator("#address").fill(strip_city(order["address"], matched_city))
        page.locator("#firstname").fill(first)
        page.locator("#lastname").fill(last)
        page.locator("#phone").fill(norm_phone(order["phone"]))
        page.locator("#info").fill(".")

        page.screenshot(path=form_shot, full_page=True)
        if DRY_RUN:
            finish(True, dry_run=True, city=city, screenshot=form_shot)

        submission_attempted = True
        page.get_by_role("button", name="დამატება").click()
        ok_button = page.get_by_role("button", name="OK")
        ok_button.wait_for(timeout=15000)
        response_text = ok_button.evaluate("""button => {
            let node = button;
            for (let i = 0; node && i < 8; i++, node = node.parentElement) {
                const role = node.getAttribute?.("role") || "";
                const cls = typeof node.className === "string" ? node.className : "";
                if (role === "dialog" || /modal|swal|dialog|alert/i.test(cls)) {
                    return (node.innerText || "").trim();
                }
            }
            return (button.parentElement?.parentElement?.innerText || "").trim();
        }""")
        ok_button.click()
        page.wait_for_load_state("networkidle")
        page.goto(TEMP_TRANSFERS_URL)
        page.wait_for_load_state("networkidle")

        # OK დიალოგი თავისთავად წარმატებას არ ადასტურებს. მოძებნე შეკვეთა
        # DayDelivery-ის „ატვირთული გზავნილების“ სიაში ტელეფონის ნომრით.
        phone_search = norm_phone(order["phone"])
        search_box = page.locator("#search-text")
        search_box.wait_for(timeout=15000)
        search_box.fill(phone_search)
        search_box.press("Enter")
        expected_phone = re.sub(r"\D", "", phone_search)
        verified = False
        for _ in range(15):
            page.wait_for_timeout(1000)
            rows = page.locator("table tbody tr").all_inner_texts()
            if expected_phone and any(
                expected_phone in re.sub(r"\D", "", row)
                for row in rows
            ):
                verified = True
                break

        page.screenshot(path=result_shot, full_page=True)
        if verified:
            finish(True, city=city, screenshot=result_shot, verified=True)
        finish(
            False,
            uncertain=True,
            error=(
                "შეკვეთის დამატების შემდეგ ტელეფონის ნომერი „ატვირთული გზავნილების“ სიაში ვერ მოიძებნა. "
                f"DayDelivery-ის პასუხი: {response_text or 'ცარიელი'}"
            ),
            screenshot=result_shot,
        )
    except SystemExit:
        raise
    except Exception as e:
        try:
            page.screenshot(path=os.path.join(BASE, "last_order.png"))
        except Exception:
            pass
        if submission_attempted:
            finish(False, uncertain=True, error=repr(e), screenshot=os.path.join(BASE, "last_order.png"))
        finish(False, error=repr(e))
    finally:
        browser.close()

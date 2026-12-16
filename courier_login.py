from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(headless=False)
    ctx = browser.new_context()
    page = ctx.new_page()
    page.goto("https://daydelivery.ge/company/login")
    input("შედი ანგარიშში ხელით (ახალი პაროლით), მერე აქ დააჭირე Enter...")
    ctx.storage_state(path="courier_session.json")
    browser.close()
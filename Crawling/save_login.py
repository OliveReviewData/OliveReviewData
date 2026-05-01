"""올리브영 로그인 세션을 파일로 저장하는 단독 스크립트.

브라우저가 열리면 올리브영에 로그인하세요.
로그인이 감지되면 자동으로 세션을 저장합니다.

Usage:
    python save_login.py
"""

import asyncio
import json
import sys
from playwright.async_api import async_playwright

LOGIN_TIMEOUT_SEC = 180


async def main() -> None:
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=False)
        context = await browser.new_context(
            locale="ko-KR",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = await context.new_page()
        await page.goto("https://www.oliveyoung.co.kr/", wait_until="domcontentloaded")

        print("\n[1] browser opened - oliveyoung main page")
        print("[2] please log in on the browser")
        print(f"[3] waiting up to {LOGIN_TIMEOUT_SEC}s for login detection...\n")

        logged_in = False
        for elapsed in range(LOGIN_TIMEOUT_SEC):
            await asyncio.sleep(1)
            try:
                cookies = await context.cookies()
                has_auth = any(
                    c["name"] in ("oy_token", "oy_at", "JSESSIONID", "OY_MEMID")
                    and c["value"]
                    for c in cookies
                )
                if has_auth:
                    logged_in = True
                    print(f"  -> login detected! ({elapsed+1}s)")
                    break
            except Exception:
                continue

            if elapsed % 10 == 9:
                print(f"  ... waiting ({elapsed+1}s)")

        if not logged_in:
            await asyncio.sleep(3)
            cookies = await context.cookies()
            if len(cookies) > 5:
                logged_in = True
                print("  -> cookies found, assuming logged in")

        if not logged_in:
            print("\n[TIMEOUT] login not detected. please run again.")
            await browser.close()
            sys.exit(1)

        await asyncio.sleep(2)
        state = await context.storage_state()
        await browser.close()

    with open("login_state.json", "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)

    cookie_count = len(state.get("cookies", []))
    print(f"\nlogin session saved ({cookie_count} cookies) -> login_state.json")


if __name__ == "__main__":
    asyncio.run(main())

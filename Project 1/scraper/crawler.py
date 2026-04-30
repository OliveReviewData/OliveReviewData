from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from playwright.async_api import Browser, BrowserContext, Page, Response, async_playwright

from .parser import ReviewParser

logger = logging.getLogger(__name__)

REVIEW_SORT_OPTIONS = {
    "유용한순": "BEST",
    "최신순": "RECENT",
    "평점높은순": "HIGH_SCORE",
    "평점낮은순": "LOW_SCORE",
}

REVIEW_SORT_LABELS = {
    "BEST": "유용한순",
    "RECENT": "최신순",
    "HIGH_SCORE": "평점높은순",
    "LOW_SCORE": "평점낮은순",
}


@dataclass
class CrawlResult:
    """크롤링 결과를 담는 데이터 클래스."""

    goods_no: str
    product_name: str
    raw_responses: list[dict[str, Any]] = field(default_factory=list)
    reviews: list[dict[str, Any]] = field(default_factory=list)
    login_required_hit: bool = False


class OliveYoungReviewCrawler:
    """올리브영 상품 리뷰 크롤러.

    Playwright로 브라우저를 제어하여 리뷰 탭의 무한스크롤을 자동화하고,
    cursor 기반 API 응답을 인터셉트해서 리뷰 데이터를 수집한다.
    """

    REVIEW_TAB_PARAM = "tab=review"
    BASE_URL = "https://www.oliveyoung.co.kr/store/goods/getGoodsDetail.do"
    SCROLL_PAUSE = 1.5
    NO_NEW_DATA_TIMEOUT = 20.0
    SCROLL_STEP = 1200

    LOGIN_URL = "https://www.oliveyoung.co.kr/"

    def __init__(
        self,
        headless: bool = True,
        save_raw: bool = True,
        raw_output_dir: str | Path = "output/raw",
        storage_state: dict | None = None,
    ) -> None:
        self.headless = headless
        self.save_raw = save_raw
        self.raw_output_dir = Path(raw_output_dir)
        self._parser = ReviewParser()
        self._storage_state = storage_state

    # -- public: 단일 상품 --

    async def crawl(
        self,
        url: str,
        max_reviews: int = 0,
        review_sort: str = "BEST",
    ) -> CrawlResult:
        """주어진 올리브영 상품 URL에서 리뷰를 크롤링한다.

        Args:
            url: 올리브영 상품 페이지 URL
            max_reviews: 최대 리뷰 수 (0이면 제한 없음)
            review_sort: 리뷰 정렬 (BEST, RECENT, HIGH_SCORE, LOW_SCORE)
        """
        url = self._ensure_review_tab(url)
        goods_no = self._extract_goods_no(url)

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=self.headless)
            result = await self._crawl_single(
                browser, url, goods_no, max_reviews, review_sort
            )
            await browser.close()

        return result

    # -- public: 다중 상품 (브라우저 재사용) --

    async def crawl_multiple(
        self,
        urls: list[str],
        max_reviews: int = 0,
        review_sort: str = "BEST",
        progress_callback: Any = None,
    ) -> list[CrawlResult]:
        """여러 상품의 리뷰를 브라우저 하나로 순차 크롤링."""
        results: list[CrawlResult] = []

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=self.headless)

            for i, url in enumerate(urls):
                url = self._ensure_review_tab(url)
                goods_no = self._extract_goods_no(url)

                if progress_callback:
                    progress_callback(i, len(urls), goods_no, "시작")

                result = await self._crawl_single(
                    browser, url, goods_no, max_reviews, review_sort
                )
                results.append(result)

                if progress_callback:
                    progress_callback(
                        i, len(urls), goods_no,
                        f"완료 ({len(result.reviews)}건)"
                    )

            await browser.close()

        return results

    # -- internal: 단일 상품 크롤링 로직 --

    async def _crawl_single(
        self,
        browser: Browser,
        url: str,
        goods_no: str,
        max_reviews: int,
        review_sort: str,
    ) -> CrawlResult:
        logger.info("크롤링 시작: goodsNo=%s", goods_no)

        ctx_kwargs: dict[str, Any] = {
            "locale": "ko-KR",
            "user_agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        }
        if self._storage_state:
            ctx_kwargs["storage_state"] = self._storage_state

        context = await browser.new_context(**ctx_kwargs)
        page = await context.new_page()

        raw_responses: list[dict[str, Any]] = []
        review_count_so_far = 0
        login_required_hit = False
        has_next = True

        async def _on_response(response: Response) -> None:
            nonlocal review_count_so_far, login_required_hit, has_next
            if not self._is_review_api_response(response):
                return
            try:
                body = await response.json()
                raw_responses.append(body)

                data = body.get("data", {})
                if isinstance(data, dict):
                    review_list = data.get("goodsReviewList", [])
                    if isinstance(review_list, list):
                        review_count_so_far += len(review_list)
                    # loginRequired는 cursor 응답에서만 확인한다.
                    # stats/photo/count 엔드포인트는 번들 상품 등에서
                    # 로그인 상태와 무관하게 loginRequired를 반환하는 경우가 있어
                    # 잘못된 조기 중단을 유발한다.
                    if "cursor" in response.url.lower() and data.get("loginRequired"):
                        login_required_hit = True
                        logger.warning(
                            "loginRequired 감지 (현재 %d건)", review_count_so_far
                        )
                    if "hasNext" in data:
                        has_next = data["hasNext"]

                logger.debug(
                    "API 응답 (#%d, 누적 %d건, hasNext=%s): %s",
                    len(raw_responses), review_count_so_far, has_next,
                    response.url[:120],
                )
            except Exception:
                logger.warning("API 응답 파싱 실패: %s", response.url)

        page.on("response", _on_response)

        await page.goto(url, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)

        product_name = await self._extract_product_name(page)

        if review_sort != "BEST":
            await self._click_review_sort(page, review_sort)

        await self._scroll_until_done(
            page, raw_responses,
            max_reviews=max_reviews,
            count_fn=lambda: review_count_so_far,
            login_hit_fn=lambda: login_required_hit,
            has_next_fn=lambda: has_next,
        )

        await context.close()

        if self.save_raw:
            self._dump_raw(goods_no, raw_responses)

        product_info = self._parser.extract_product_info(raw_responses)
        if product_name == "unknown_product" and product_info.get("goods_name"):
            product_name = product_info["goods_name"]

        reviews = self._parser.parse_all(raw_responses, target_goods_no=goods_no)
        if max_reviews > 0:
            reviews = reviews[:max_reviews]

        logger.info("총 %d개 리뷰 수집 완료 (goodsNo=%s)", len(reviews), goods_no)

        return CrawlResult(
            goods_no=goods_no,
            product_name=product_name,
            raw_responses=raw_responses,
            reviews=reviews,
            login_required_hit=login_required_hit,
        )

    # -- scrolling --

    async def _scroll_until_done(
        self,
        page: Page,
        raw_responses: list,
        max_reviews: int,
        count_fn: Any,
        login_hit_fn: Any,
        has_next_fn: Any = lambda: True,
    ) -> None:
        """스크롤하며 리뷰 수집. 제한 도달/로그인 필요/타임아웃 시 종료."""
        prev_count = len(raw_responses)
        idle_seconds = 0.0
        last_log_count = 0

        while idle_seconds < self.NO_NEW_DATA_TIMEOUT:
            if login_hit_fn():
                logger.info("loginRequired 감지로 스크롤 중단")
                break

            if max_reviews > 0 and count_fn() >= max_reviews:
                logger.info("목표 리뷰 수 도달 (%d건), 스크롤 중단", count_fn())
                break

            if not has_next_fn() and len(raw_responses) > 0:
                logger.info("hasNext=false, 모든 리뷰 수집 완료 (%d건)", count_fn())
                break

            # 더보기 버튼이 있으면 클릭
            await self._try_click_more_button(page)

            # 페이지 하단으로 스크롤
            await page.evaluate(f"window.scrollBy(0, {self.SCROLL_STEP})")
            await page.wait_for_timeout(int(self.SCROLL_PAUSE * 1000))

            if len(raw_responses) > prev_count:
                prev_count = len(raw_responses)
                idle_seconds = 0.0

                current = count_fn()
                if current - last_log_count >= 100:
                    print(f"      수집 중... {current}건", flush=True)
                    last_log_count = current
            else:
                idle_seconds += self.SCROLL_PAUSE

                # idle 중이면 바닥까지 강제 스크롤 시도
                if idle_seconds >= 5.0:
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    await page.wait_for_timeout(2000)
                    await self._try_click_more_button(page)

        logger.info(
            "스크롤 종료 (총 %d 응답, 누적 리뷰 ~%d건)",
            len(raw_responses), count_fn(),
        )

    async def _try_click_more_button(self, page: Page) -> None:
        """리뷰 더보기 버튼이 있으면 클릭."""
        more_selectors = [
            "button.more_btn",
            "a.more_btn",
            "button:has-text('더보기')",
            "button:has-text('더 보기')",
            "button:has-text('리뷰 더보기')",
            ".review_more button",
            ".review_more a",
        ]
        for selector in more_selectors:
            try:
                el = await page.query_selector(selector)
                if el and await el.is_visible():
                    await el.click()
                    logger.debug("더보기 버튼 클릭: %s", selector)
                    await page.wait_for_timeout(2000)
                    return
            except Exception:
                continue

    # -- review sort --

    async def _click_review_sort(self, page: Page, sort_code: str) -> None:
        """리뷰 정렬 탭을 클릭하여 정렬 변경."""
        label = REVIEW_SORT_LABELS.get(sort_code, sort_code)
        logger.info("리뷰 정렬 변경: %s (%s)", label, sort_code)

        sort_selectors = [
            f"button:has-text('{label}')",
            f"a:has-text('{label}')",
            f"[data-sort='{sort_code}']",
            f"span:has-text('{label}')",
        ]

        clicked = False
        for selector in sort_selectors:
            try:
                el = await page.wait_for_selector(selector, timeout=5000)
                if el:
                    await el.click()
                    clicked = True
                    logger.info("정렬 버튼 클릭 성공: %s", selector)
                    break
            except Exception:
                continue

        if not clicked:
            logger.warning(
                "정렬 버튼을 찾지 못했습니다 (%s). 기본 정렬로 진행합니다.", label
            )
            return

        await page.wait_for_timeout(2000)

    # -- helpers --

    @staticmethod
    def _is_review_api_response(response: Response) -> bool:
        """리뷰 관련 API 응답인지 판별."""
        url = response.url.lower()
        content_type = response.headers.get("content-type", "")
        if response.status != 200:
            return False
        if "json" not in content_type and "javascript" not in content_type:
            return False
        return "review" in url and ("cursor" in url or "stats" in url or "photo" in url or "count" in url)

    @staticmethod
    def _extract_goods_no(url: str) -> str:
        parsed = urlparse(url)
        params = parse_qs(parsed.query)
        goods_no_list = params.get("goodsNo", [])
        if not goods_no_list:
            raise ValueError(f"URL에서 goodsNo를 찾을 수 없습니다: {url}")
        return goods_no_list[0]

    @staticmethod
    def _ensure_review_tab(url: str) -> str:
        if "tab=review" not in url:
            separator = "&" if "?" in url else "?"
            url = f"{url}{separator}tab=review"
        return url

    @staticmethod
    async def _extract_product_name(page: Page) -> str:
        try:
            el = await page.query_selector("p.prd_name")
            if el:
                return (await el.inner_text()).strip()
        except Exception:
            pass
        return "unknown_product"

    def _dump_raw(self, goods_no: str, responses: list[dict]) -> None:
        self.raw_output_dir.mkdir(parents=True, exist_ok=True)
        path = self.raw_output_dir / f"{goods_no}_raw.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(responses, f, ensure_ascii=False, indent=2)
        logger.info("Raw 응답 저장: %s", path)

    @staticmethod
    async def manual_login() -> dict:
        """브라우저를 열어 사용자가 직접 로그인하게 하고, 세션 쿠키를 반환."""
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
            await page.goto(
                "https://www.oliveyoung.co.kr/",
                wait_until="domcontentloaded",
            )

            print("\n  브라우저에서 올리브영 메인 페이지가 열렸습니다.")
            print("  오른쪽 상단 '로그인' 버튼을 눌러 로그인해 주세요.")
            print("  로그인 완료 후 여기로 돌아와서 Enter를 눌러주세요.")

            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, input, "  → 로그인 완료 후 Enter: ")

            storage_state = await context.storage_state()
            await browser.close()

        logger.info("로그인 세션 저장 완료 (쿠키 %d개)", len(storage_state.get("cookies", [])))
        return storage_state

    @staticmethod
    async def auto_detect_login(timeout_sec: int = 300) -> dict:
        """브라우저를 열고 로그인 쿠키가 감지되면 세션을 자동 저장하고 반환한다.

        save_login.py와 동일한 방식이나 파일 저장 없이 state dict를 반환한다.
        로그인이 감지되면 브라우저가 자동으로 닫힌다.
        """
        _AUTH_COOKIES = {"oy_token", "oy_at", "JSESSIONID", "OY_MEMID"}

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

            print(f"\n  브라우저가 열렸습니다. 올리브영에 로그인해 주세요.")
            print(f"  로그인 감지 시 자동으로 크롤링이 재개됩니다. (최대 {timeout_sec}초 대기)")

            logged_in = False
            for elapsed in range(timeout_sec):
                await asyncio.sleep(1)
                try:
                    cookies = await context.cookies()
                    if any(c["name"] in _AUTH_COOKIES and c["value"] for c in cookies):
                        logged_in = True
                        print(f"  → 로그인 감지! ({elapsed + 1}초)")
                        break
                except Exception:
                    continue
                if elapsed % 30 == 29:
                    print(f"  ... 대기 중 ({elapsed + 1}초 / {timeout_sec}초)")

            if not logged_in:
                cookies = await context.cookies()
                if len(cookies) > 5:
                    logged_in = True
                    logger.info("쿠키 다수 감지, 로그인으로 간주")

            if not logged_in:
                await browser.close()
                raise RuntimeError(f"로그인 감지 실패 ({timeout_sec}초 초과)")

            await asyncio.sleep(2)
            storage_state = await context.storage_state()
            await browser.close()

        logger.info("재로그인 세션 저장 완료 (쿠키 %d개)", len(storage_state.get("cookies", [])))
        return storage_state

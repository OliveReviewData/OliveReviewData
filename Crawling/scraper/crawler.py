from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Response,
    async_playwright,
)

from .parser import (
    ReviewParser,
    filter_reviews_by_date_range,
    parse_oliveyoung_review_date,
    review_date_range_with_min_floor,
)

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

    속도 관련:
    - Phase 3·crawl_multiple: 브라우저당 컨텍스트 1개만 생성하고 상품마다 페이지만 갈아끼운다
      (기존: 상품마다 new_context → 오버헤드 큼).
    - 리뷰 이미지 등 무거운 리소스 로딩 차단(block_heavy_assets).
    - 직접 httpx 로 리뷰 cursor API만 호출하는 방식은 WAF·쿠키·cursor에 강하게 묶여
      기본 경로로 두지 않는다.

    CORS:
    - PC 상세(www.oliveyoung.co.kr)가 리뷰 API를 m.oliveyoung.co.kr 로 호출한다.
      기본 Chromium에서는 XHR이 CORS로 막혀 리뷰 위젯·정렬 UI가 안 뜨고 수집 0건이 될 수 있다.
      chromium_launch_kwargs()로 웹 보안 비활성화 플래그를 켠 브라우저를 쓴다.
    """

    REVIEW_TAB_PARAM = "tab=review"
    BASE_URL = "https://www.oliveyoung.co.kr/store/goods/getGoodsDetail.do"
    # 스크롤 루프: 짧을수록 빠르지만 너무 짧으면 API 응답이 누락될 수 있음
    SCROLL_PAUSE = 0.85
    NO_NEW_DATA_TIMEOUT = 15.0
    SCROLL_STEP = 2200
    # 상세 진입 직후 리뷰 탭·정렬 UI가 붙을 때까지 (이미지 등은 route로 차단)
    POST_GOTO_WAIT_MS = 2400

    LOGIN_URL = "https://www.oliveyoung.co.kr/"

    @staticmethod
    def chromium_launch_kwargs(headless: bool) -> dict[str, Any]:
        """리뷰 크롤링 시 사용할 Chromium launch 인자 (www→m 리뷰 API CORS 회피)."""
        return {
            "headless": headless,
            "args": [
                "--disable-web-security",
                "--disable-features=IsolateOrigins,site-per-process",
            ],
        }

    @staticmethod
    async def safe_close_context(context: BrowserContext | None) -> None:
        """이미 닫힌 컨텍스트에서 close 재호출 시 발생하는 오류를 무시한다."""
        if context is None:
            return
        try:
            await context.close()
        except Exception as exc:
            msg = str(exc)
            if "has been closed" in msg or "TargetClosed" in type(exc).__name__:
                return
            raise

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

    def _browser_context_kwargs(self) -> dict[str, Any]:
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
        return ctx_kwargs

    async def new_review_context(self, browser: Browser) -> BrowserContext:
        """Phase 3·다건 크롤링용: 브라우저당 컨텍스트 하나만 만들고 상품마다 재사용한다."""
        return await browser.new_context(**self._browser_context_kwargs())

    # -- public: 단일 상품 --

    async def crawl(
        self,
        url: str,
        max_reviews: int = 0,
        review_sort: str = "BEST",
        *,
        review_date_start: date | None = None,
        review_date_end: date | None = None,
        scroll_stop_if_oldest_before: date | None = None,
        min_reviews_after_filter: int = 0,
        block_heavy_assets: bool = True,
    ) -> CrawlResult:
        """주어진 올리브영 상품 URL에서 리뷰를 크롤링한다.

        Args:
            url: 올리브영 상품 페이지 URL
            max_reviews: 최대 리뷰 수 (0이면 제한 없음)
            review_sort: 리뷰 정렬 (BEST, RECENT, HIGH_SCORE, LOW_SCORE)
            review_date_start/end: 지정 시 파싱 후 해당 작성일 구간만 유지
            scroll_stop_if_oldest_before: 최신순(RECENT)일 때, 배치 내 가장 오래된 리뷰 날짜가
                이 값보다 이전이면 추가 스크롤을 중단한다(과거 리뷤만 남은 경우).
                min_reviews_after_filter>0 이고 아직 하한 미달이면 이 조기 종료를 적용하지 않는다.
            min_reviews_after_filter: 기간 필터 후 건수가 이보다 적으면, start 이전 리뷰를 채워
                최소 이 개수까지 맞춘다(가능한 경우). 0이면 기존과 같이 기간만 적용.
            block_heavy_assets: 이미지 등 로딩을 막아 속도를 높인다.
        """
        url = self._ensure_review_tab(url)
        goods_no = self._extract_goods_no(url)

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                **self.chromium_launch_kwargs(self.headless)
            )
            result = await self._crawl_single(
                browser,
                url,
                goods_no,
                max_reviews,
                review_sort,
                review_date_start=review_date_start,
                review_date_end=review_date_end,
                scroll_stop_if_oldest_before=scroll_stop_if_oldest_before,
                min_reviews_after_filter=min_reviews_after_filter,
                block_heavy_assets=block_heavy_assets,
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
        *,
        review_date_start: date | None = None,
        review_date_end: date | None = None,
        scroll_stop_if_oldest_before: date | None = None,
        min_reviews_after_filter: int = 0,
        block_heavy_assets: bool = True,
    ) -> list[CrawlResult]:
        """여러 상품의 리뷰를 브라우저 하나로 순차 크롤링."""
        results: list[CrawlResult] = []

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                **self.chromium_launch_kwargs(self.headless)
            )
            shared_ctx = await self.new_review_context(browser)
            try:
                for i, url in enumerate(urls):
                    url = self._ensure_review_tab(url)
                    goods_no = self._extract_goods_no(url)

                    if progress_callback:
                        progress_callback(i, len(urls), goods_no, "시작")

                    result = await self._crawl_single(
                        browser,
                        url,
                        goods_no,
                        max_reviews,
                        review_sort,
                        review_date_start=review_date_start,
                        review_date_end=review_date_end,
                        scroll_stop_if_oldest_before=scroll_stop_if_oldest_before,
                        min_reviews_after_filter=min_reviews_after_filter,
                        block_heavy_assets=block_heavy_assets,
                        existing_context=shared_ctx,
                    )
                    results.append(result)

                    if progress_callback:
                        progress_callback(
                            i, len(urls), goods_no,
                            f"완료 ({len(result.reviews)}건)"
                        )
            finally:
                await shared_ctx.close()
            await browser.close()

        return results

    async def crawl_in_browser(
        self,
        browser: Browser,
        url: str,
        max_reviews: int = 0,
        review_sort: str = "BEST",
        *,
        review_date_start: date | None = None,
        review_date_end: date | None = None,
        scroll_stop_if_oldest_before: date | None = None,
        min_reviews_after_filter: int = 0,
        block_heavy_assets: bool = True,
        existing_context: BrowserContext | None = None,
    ) -> CrawlResult:
        """이미 실행 중인 브라우저로 한 상품만 크롤링한다 (Phase 3 다건 처리 시 재사용).

        existing_context: 지정 시 해당 컨텍스트만 재사용하고 닫지 않는다(상품 N개당 컨텍스트 1개).
        """
        url = self._ensure_review_tab(url)
        goods_no = self._extract_goods_no(url)
        return await self._crawl_single(
            browser,
            url,
            goods_no,
            max_reviews,
            review_sort,
            review_date_start=review_date_start,
            review_date_end=review_date_end,
            scroll_stop_if_oldest_before=scroll_stop_if_oldest_before,
            min_reviews_after_filter=min_reviews_after_filter,
            block_heavy_assets=block_heavy_assets,
            existing_context=existing_context,
        )

    # -- internal: 단일 상품 크롤링 로직 --

    async def _crawl_single(
        self,
        browser: Browser,
        url: str,
        goods_no: str,
        max_reviews: int,
        review_sort: str,
        *,
        review_date_start: date | None = None,
        review_date_end: date | None = None,
        scroll_stop_if_oldest_before: date | None = None,
        min_reviews_after_filter: int = 0,
        block_heavy_assets: bool = True,
        existing_context: BrowserContext | None = None,
    ) -> CrawlResult:
        logger.info("크롤링 시작: goodsNo=%s", goods_no)

        own_context = existing_context is None
        context = (
            await browser.new_context(**self._browser_context_kwargs())
            if own_context
            else existing_context
        )
        page = await context.new_page()

        if block_heavy_assets:
            await page.route(
                "**/*.{png,jpg,jpeg,gif,webp,svg}",
                lambda route: route.abort(),
            )
            # 폰트·미디어는 리뷰 수집에 불필요하며 로딩만 지연시킨다
            await page.route(
                "**/*.{woff,woff2,ttf,otf,eot,mp4,webm,avi}",
                lambda route: route.abort(),
            )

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
                    is_cursor = self._is_review_cursor_api_url(response.url)
                    if isinstance(review_list, list) and is_cursor:
                        # stats/photo/count 등은 goodsReviewList·hasNext 형태가 겹칠 수 있어
                        # 누적·hasNext·조기종료는 cursor 목록 API에만 맞춘다.
                        review_count_so_far += len(review_list)
                    # loginRequired는 cursor 응답에서만 확인한다.
                    # stats/photo/count 엔드포인트는 번들 상품 등에서
                    # 로그인 상태와 무관하게 loginRequired를 반환하는 경우가 있어
                    # 잘못된 조기 중단을 유발한다.
                    if is_cursor and data.get("loginRequired"):
                        login_required_hit = True
                        logger.warning(
                            "loginRequired 감지 (현재 %d건)", review_count_so_far
                        )
                    # stats/photo/count 등 비-cursor 응답에도 hasNext가 오면 스크롤이 즉시 끊겨
                    # 수집 0건이 되는 경우가 있어, cursor API에서만 has_next 를 갱신한다.
                    if is_cursor and "hasNext" in data:
                        has_next = data["hasNext"]
                    if (
                        scroll_stop_if_oldest_before is not None
                        and review_sort == "RECENT"
                        and is_cursor
                        and isinstance(review_list, list)
                        and review_list
                    ):
                        last = review_list[-1]
                        od = parse_oliveyoung_review_date(
                            last.get("createdDateTime") if isinstance(last, dict) else None
                        )
                        if od is not None and od < scroll_stop_if_oldest_before:
                            if (
                                min_reviews_after_filter > 0
                                and review_date_start is not None
                                and review_date_end is not None
                            ):
                                tentative = self._parser.parse_all(
                                    raw_responses, target_goods_no=goods_no
                                )
                                if max_reviews > 0:
                                    tentative = tentative[:max_reviews]
                                sel = review_date_range_with_min_floor(
                                    tentative,
                                    review_date_start,
                                    review_date_end,
                                    min_reviews_after_filter,
                                )
                                if len(sel) >= min_reviews_after_filter:
                                    has_next = False
                                    logger.info(
                                        "스크롤 조기 종료: 기간+하한 충족 (%d건 >= %d)",
                                        len(sel),
                                        min_reviews_after_filter,
                                    )
                                else:
                                    logger.info(
                                        "하한 미달 (%d < %d), start 이전 리뷰 추가 수집",
                                        len(sel),
                                        min_reviews_after_filter,
                                    )
                            else:
                                has_next = False
                                logger.info(
                                    "스크롤 조기 종료: 배치 최저일 %s < %s",
                                    od,
                                    scroll_stop_if_oldest_before,
                                )

                logger.debug(
                    "API 응답 (#%d, 누적 %d건, hasNext=%s): %s",
                    len(raw_responses), review_count_so_far, has_next,
                    response.url[:120],
                )
            except Exception:
                logger.warning("API 응답 파싱 실패: %s", response.url)

        page.on("response", _on_response)

        product_name = "unknown_product"
        try:
            # domcontentloaded 만 쓰면 리뷰 위젯(SPA·Shadow DOM)이 붙기 전에 정렬 클릭을 시도하는
            # 경우가 많다. load + 추가 대기로 정렬 탭이 실제로 붙을 시간을 준다.
            try:
                await page.goto(url, wait_until="load", timeout=90_000)
            except Exception:
                await page.goto(url, wait_until="domcontentloaded", timeout=90_000)
            await page.wait_for_timeout(self.POST_GOTO_WAIT_MS)

            product_name = await self._extract_product_name(page)

            if review_sort != "BEST":
                await self._wait_for_review_sort_ui(page)
                await self._click_review_sort(page, review_sort)

            await self._scroll_until_done(
                page, raw_responses,
                max_reviews=max_reviews,
                count_fn=lambda: review_count_so_far,
                login_hit_fn=lambda: login_required_hit,
                has_next_fn=lambda: has_next,
            )
        finally:
            await page.close()
            if own_context:
                await context.close()

        if self.save_raw:
            self._dump_raw(goods_no, raw_responses)

        product_info = self._parser.extract_product_info(raw_responses)
        if product_name == "unknown_product" and product_info.get("goods_name"):
            product_name = product_info["goods_name"]

        reviews = self._parser.parse_all(raw_responses, target_goods_no=goods_no)
        if max_reviews > 0:
            reviews = reviews[:max_reviews]
        if review_date_start is not None and review_date_end is not None:
            if min_reviews_after_filter > 0:
                reviews = review_date_range_with_min_floor(
                    reviews,
                    review_date_start,
                    review_date_end,
                    min_reviews_after_filter,
                )
            else:
                reviews = filter_reviews_by_date_range(
                    reviews, review_date_start, review_date_end
                )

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
                if idle_seconds >= 4.0:
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    await page.wait_for_timeout(1200)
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
                    await page.wait_for_timeout(1100)
                    return
            except Exception:
                continue

    # -- review sort --

    SORT_UI_WAIT_MS = 28_000
    SORT_SELECTOR_TIMEOUT_MS = 10_000

    async def _scroll_to_review_section(self, page: Page) -> None:
        """정렬 탭이 리뷰 블록 아래·뷰포트 밖에 있을 때 클릭 실패를 줄이기 위해 스크롤."""
        for sel in (
            "#gdas",
            ".review_wrap",
            "[class*='review']",
            "section:has-text('리뷰')",
        ):
            try:
                loc = page.locator(sel).first
                if await loc.count() == 0:
                    continue
                if await loc.is_visible():
                    await loc.scroll_into_view_if_needed()
                    await page.wait_for_timeout(400)
                    return
            except Exception:
                continue
        await page.evaluate(
            "window.scrollTo(0, Math.min(2000, document.body.scrollHeight * 0.4))"
        )
        await page.wait_for_timeout(400)

    async def _wait_for_review_sort_ui(self, page: Page) -> None:
        """리뷰 정렬 탭이 그려질 때까지 대기. 지연 로딩이면 정렬 클릭이 곧바로 실패한다."""
        await self._scroll_to_review_section(page)
        try:
            combo = (
                page.locator("button:has-text('유용한순')")
                .or_(page.locator("button:has-text('최신순')"))
                .or_(page.locator("a:has-text('최신순')"))
                .or_(page.get_by_role("tab", name="유용한순", exact=False))
                .or_(page.get_by_role("tab", name="최신순", exact=False))
            )
            await combo.first.wait_for(
                state="visible", timeout=self.SORT_UI_WAIT_MS
            )
        except Exception as exc:
            logger.warning(
                "리뷰 정렬 UI가 %dms 안에 보이지 않음: %s",
                self.SORT_UI_WAIT_MS,
                exc,
            )

    @staticmethod
    def _review_sort_click_js() -> str:
        """open shadow root + 메인 문서에서 보이는 정렬 탭을 찾아 클릭 (label 정확 일치)."""
        return """
        (label) => {
            const norm = (s) => (s || '').replace(/\\u00a0/g, ' ').replace(/\\s+/g, ' ').trim();
            const want = norm(label);

            function visible(el) {
                if (!el || el.getAttribute('aria-hidden') === 'true') return false;
                const st = window.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden') return false;
                if (parseFloat(st.opacity || '1') === 0) return false;
                const r = el.getBoundingClientRect();
                if (r.width < 2 || r.height < 2) return false;
                return true;
            }

            function directText(el) {
                let t = '';
                for (const ch of el.childNodes) {
                    if (ch.nodeType === Node.TEXT_NODE) t += ch.textContent || '';
                }
                return norm(t);
            }

            function rowText(el) {
                const t = norm(el.innerText || el.textContent || '');
                if (t === want) return true;
                if (directText(el) === want) return true;
                if (t.length <= want.length + 6 && t.startsWith(want)) return true;
                return false;
            }

            const tags = 'button, a, [role="tab"], [role="button"], li, span, div';
            function tryClickIn(root) {
                const nodes = root.querySelectorAll(tags);
                const candidates = [];
                for (const el of nodes) {
                    if (!visible(el)) continue;
                    if (!rowText(el)) continue;
                    candidates.push(el);
                }
                candidates.sort((a, b) => {
                    const ar = a.getBoundingClientRect();
                    const br = b.getBoundingClientRect();
                    return (ar.width * ar.height) - (br.width * br.height);
                });
                const pick = candidates[0];
                if (!pick) return false;
                pick.scrollIntoView({ block: 'center', inline: 'nearest' });
                pick.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window }));
                return true;
            }

            function walkShadow(root) {
                if (tryClickIn(root)) return true;
                for (const host of root.querySelectorAll('*')) {
                    if (host.shadowRoot && walkShadow(host.shadowRoot)) return true;
                }
                return false;
            }

            return walkShadow(document);
        }
        """

    async def _click_review_sort_in_frames(self, page: Page, label: str) -> bool:
        """iframe·메인 프레임 모두에서 Shadow DOM 포함 클릭 시도."""
        js = self._review_sort_click_js()
        for frame in page.frames:
            try:
                if await frame.evaluate(js, label):
                    return True
            except Exception:
                continue
        return False

    async def _click_review_sort(self, page: Page, sort_code: str) -> None:
        """리뷰 정렬 탭을 클릭하여 정렬 변경."""
        label = REVIEW_SORT_LABELS.get(sort_code, sort_code)
        logger.info("리뷰 정렬 변경: %s (%s)", label, sort_code)

        await self._scroll_to_review_section(page)
        # 정렬 탭이 뷰포트 밖이면 클릭 탐지가 실패하는 경우가 있어 앵커로 한 번 더 맞춤
        for anchor in (
            "button:has-text('유용한순')",
            "button:has-text('최신순')",
            "#gdas",
            ".review_wrap",
        ):
            try:
                el = await page.query_selector(anchor)
                if el and await el.is_visible():
                    await el.scroll_into_view_if_needed()
                    await page.wait_for_timeout(350)
                    break
            except Exception:
                continue

        sort_selectors = [
            f"button:has-text('{label}')",
            f"a:has-text('{label}')",
            f"[data-sort='{sort_code}']",
            f"span:has-text('{label}')",
        ]

        clicked = False
        tab_timeout = self.SORT_SELECTOR_TIMEOUT_MS
        for exact in (True, False):
            if clicked:
                break
            try:
                tab_loc = page.get_by_role("tab", name=label, exact=exact)
                n_tabs = await tab_loc.count()
                for ti in range(n_tabs):
                    loc = tab_loc.nth(ti)
                    try:
                        if await loc.is_visible():
                            await loc.scroll_into_view_if_needed()
                            await loc.click(timeout=tab_timeout, force=True)
                            clicked = True
                            logger.info(
                                "정렬 탭(role=tab, exact=%s) 클릭 성공: %s",
                                exact,
                                label,
                            )
                            break
                    except Exception:
                        continue
            except Exception:
                continue

        for selector in sort_selectors:
            if clicked:
                break
            try:
                loc = page.locator(selector).first
                await loc.wait_for(
                    state="visible", timeout=self.SORT_SELECTOR_TIMEOUT_MS
                )
                if await loc.is_visible():
                    await loc.scroll_into_view_if_needed()
                    await loc.click(
                        timeout=self.SORT_SELECTOR_TIMEOUT_MS, force=True
                    )
                    clicked = True
                    logger.info("정렬 버튼 클릭 성공: %s", selector)
                    break
            except Exception:
                continue

        if not clicked:
            if await self._click_review_sort_in_frames(page, label):
                clicked = True
                logger.info("정렬 클릭 성공 (Shadow/iframe JS): %s", label)

        if not clicked:
            logger.warning(
                "정렬 버튼을 찾지 못했습니다 (%s). 기본 정렬로 진행합니다.", label
            )
            return

        await page.wait_for_timeout(1100)


    # -- helpers --

    @staticmethod
    def _is_review_cursor_api_url(url: str) -> bool:
        """리뷰 무한스크롤 cursor 목록 API인지 (hasNext·누적 카운트 기준)."""
        u = url.lower()
        # 경로 기준: 단순 'review' 부분 문자열은 오탐을 줄이기 위해 '/review' 사용
        return "cursor" in u and "/review" in u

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

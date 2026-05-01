"""올리브영 카테고리 페이지 기반 상품 목록 수집.

URL 패턴:
  https://www.oliveyoung.co.kr/store/display/getMCategoryList.do?dispCatNo={code}

DOM 구조는 검색 결과 페이지와 동일 (.cate_prd_list > li) 하므로
search.py의 _parse_products 로직을 재사용한다.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import parse_qs, urlparse, urlencode

from playwright.async_api import Browser, Page, Response, async_playwright

from .categories_data import CATEGORIES, DERMO_LEAF_CATEGORIES
from .search import OliveYoungSearchCrawler, ProductInfo

logger = logging.getLogger(__name__)

# re-export (main_pipeline 등에서 scraper.category_crawler.CATEGORIES 사용)
__all__ = ["CATEGORIES", "DERMO_LEAF_CATEGORIES", "OliveYoungCategoryCrawler"]

CATEGORY_BASE_URL = (
    "https://www.oliveyoung.co.kr/store/display/getMCategoryList.do"
)

# 카테고리 목록은 기본 24개/페이지. pageIdx 로 페이지 순회.
MAX_CATEGORY_PAGES = 500
ROWS_PER_PAGE_HINT = 24


def _walk_json_collect_goods_nos(obj: Any, out: set[str]) -> None:
    """API JSON 안의 goodsNo / goodsNumber 등을 모은다."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            lk = str(k).lower()
            if lk in ("goodsno", "goods_no", "goodsnumber", "goodsid"):
                if v is not None and str(v).strip():
                    s = str(v).strip()
                    if re.match(r"^A\d+$", s):
                        out.add(s)
            else:
                _walk_json_collect_goods_nos(v, out)
    elif isinstance(obj, list):
        for it in obj:
            _walk_json_collect_goods_nos(it, out)


def _dedupe_products_by_goods_no(products: list[ProductInfo]) -> list[ProductInfo]:
    seen: set[str] = set()
    out: list[ProductInfo] = []
    for p in products:
        if p.goods_no in seen:
            continue
        seen.add(p.goods_no)
        out.append(p)
    return out


class OliveYoungCategoryCrawler:
    """올리브영 카테고리 페이지에서 상품 목록을 추출한다."""

    def __init__(self, headless: bool = True) -> None:
        self.headless = headless

    async def get_products(
        self,
        category_name: str,
        max_products: int = 0,
        sort: str = "SALE",
    ) -> list[ProductInfo]:
        """카테고리 페이지에서 상품 목록을 추출한다.

        Args:
            category_name: CATEGORIES 키 (예: "더모코스메틱 > 스킨케어 > 로션/크림/올인원")
            max_products: 수집할 최대 상품 수. 0 이하면 스크롤로 노출되는 전체 상품 수집.
            sort: 정렬 코드 (SALE, WEIGHT, REVIEW, LOW_PRICE, HIGH_PRICE)
        """
        disp_cat_no = CATEGORIES.get(category_name)
        if not disp_cat_no:
            raise ValueError(
                f"알 수 없는 카테고리: '{category_name}'\n"
                f"사용 가능한 카테고리: {list(CATEGORIES)}"
            )

        url = f"{CATEGORY_BASE_URL}?dispCatNo={disp_cat_no}&sort={sort}"
        logger.info("카테고리 크롤링: %s | %s", category_name, url)

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=self.headless)
            products = await self._fetch(browser, url, max_products, category_name)
            await browser.close()

        return products

    async def get_products_with_browser(
        self,
        browser: Browser,
        category_name: str,
        max_products: int = 0,
        sort: str = "SALE",
    ) -> list[ProductInfo]:
        """이미 열린 브라우저를 재사용해 상품 목록을 추출한다."""
        disp_cat_no = CATEGORIES.get(category_name)
        if not disp_cat_no:
            raise ValueError(f"알 수 없는 카테고리: '{category_name}'")
        url = f"{CATEGORY_BASE_URL}?dispCatNo={disp_cat_no}&sort={sort}"
        return await self._fetch(browser, url, max_products, category_name)

    @staticmethod
    def _parse_disp_cat_no_and_sort(category_url: str) -> tuple[str, str]:
        q = parse_qs(urlparse(category_url).query)
        disp = (q.get("dispCatNo") or [""])[0]
        sort = (q.get("sort") or ["SALE"])[0]
        return disp, sort

    @staticmethod
    def _build_category_page_url(disp_cat_no: str, sort: str, page_idx: int) -> str:
        q = {
            "dispCatNo": disp_cat_no,
            "sort": sort,
            "pageIdx": str(page_idx),
        }
        return f"{CATEGORY_BASE_URL}?{urlencode(q)}"

    async def _prep_category_list_page(self, page: Page) -> None:
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await page.wait_for_timeout(1200)

    async def _click_next_page_link(self, page: Page) -> bool:
        """페이지네이션: pageIdx+1 링크 또는 '다음' 클릭."""
        q = parse_qs(urlparse(page.url).query)
        cur = 1
        if "pageIdx" in q and q["pageIdx"]:
            try:
                cur = int(q["pageIdx"][0])
            except ValueError:
                cur = 1
        nxt = str(cur + 1)
        for sel in (
            f'a[href*="pageIdx={nxt}"]',
            f'a[href*="pageIdx%3D{nxt}"]',
            f'a[href*="pageIdx%3d{nxt}"]',
        ):
            try:
                loc = page.locator(sel).first
                if await loc.count() == 0:
                    continue
                if await loc.is_visible():
                    await loc.click(timeout=6000)
                    await page.wait_for_timeout(2800)
                    logger.debug("페이지 링크 클릭: pageIdx=%s", nxt)
                    return True
            except Exception:
                continue
        for sel in (
            "a.paging_next",
            ".paging .next a",
            ".paging a.next",
            "a[title='다음 페이지']",
            "a[title='다음']",
            ".pagination .next a",
            "a.pagination__next",
        ):
            try:
                loc = page.locator(sel).first
                if await loc.count() == 0:
                    continue
                if not await loc.is_visible():
                    continue
                cls = (await loc.get_attribute("class")) or ""
                if "disabled" in cls.lower():
                    continue
                await loc.click(timeout=6000)
                await page.wait_for_timeout(2800)
                logger.debug("페이지네이션 '다음' 클릭: %s", sel)
                return True
            except Exception:
                continue
        return False

    async def _fallback_collect_after_single_page(
        self,
        page: Page,
        first_url: str,
        seen: set[str],
        all_products: list[ProductInfo],
        *,
        max_products: int,
    ) -> None:
        """pageIdx URL이 동일 DOM만 반복할 때: 스크롤·더보기 + DOM 다음 페이지."""
        logger.info(
            "카테고리: pageIdx 순회가 첫 페이지만 반복된 것으로 보여 스크롤/페이지 클릭으로 보강합니다."
        )
        await page.goto(first_url, wait_until="domcontentloaded")
        await page.wait_for_timeout(3500)
        try:
            await page.wait_for_selector(".cate_prd_list li", timeout=15000)
        except Exception:
            pass

        await self._scroll_load_all_products(page)
        batch = await OliveYoungSearchCrawler._parse_products(page, None)
        for p in batch:
            if p.goods_no in seen:
                continue
            if max_products > 0 and len(all_products) >= max_products:
                return
            seen.add(p.goods_no)
            all_products.append(p)

        for _ in range(MAX_CATEGORY_PAGES):
            if max_products > 0 and len(all_products) >= max_products:
                return
            prev_n = len(seen)
            clicked = await self._click_next_page_link(page)
            if not clicked:
                break
            await self._prep_category_list_page(page)
            await self._scroll_load_all_products(page)
            batch = await OliveYoungSearchCrawler._parse_products(page, None)
            for p in batch:
                if p.goods_no in seen:
                    continue
                if max_products > 0 and len(all_products) >= max_products:
                    return
                seen.add(p.goods_no)
                all_products.append(p)
            if len(seen) == prev_n:
                break

    async def _fetch(
        self,
        browser: Browser,
        url: str,
        max_products: int,
        category_name: str,
    ) -> list[ProductInfo]:
        disp_cat_no, sort_param = self._parse_disp_cat_no_and_sort(url)

        context = await browser.new_context(
            locale="ko-KR",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = await context.new_page()

        goods_nos_from_api: set[str] = set()

        async def _on_response(resp: Response) -> None:
            if resp.status != 200:
                return
            ct = (resp.headers.get("content-type") or "").lower()
            if "json" not in ct:
                return
            if "oliveyoung.co.kr" not in resp.url:
                return
            u = resp.url.lower()
            if not any(
                k in u
                for k in (
                    "dispcatno",
                    "getmcategory",
                    "categorylist",
                    "getgoodslist",
                    "goodslist",
                    "getgoods",
                    "display",
                    "mcategory",
                )
            ):
                return
            try:
                body = await resp.json()
                _walk_json_collect_goods_nos(body, goods_nos_from_api)
            except (json.JSONDecodeError, Exception):
                return

        page.on("response", _on_response)

        all_products: list[ProductInfo] = []
        seen: set[str] = set()
        page_idx = 1
        stopped_duplicate = False

        while page_idx <= MAX_CATEGORY_PAGES:
            if max_products > 0 and len(all_products) >= max_products:
                break

            # 1페이지는 기존 URL( pageIdx 없음 ). 일부 전시에서 pageIdx=1 이 2페이지로 해석되는 경우 방지.
            list_url = (
                url
                if page_idx == 1
                else self._build_category_page_url(disp_cat_no, sort_param, page_idx)
            )
            await page.goto(list_url, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            try:
                await page.wait_for_selector(".cate_prd_list li", timeout=15000)
            except Exception:
                logger.warning(
                    "카테고리 '%s' pageIdx=%s: .cate_prd_list li 없음",
                    category_name,
                    page_idx,
                )

            await self._prep_category_list_page(page)
            batch = await OliveYoungSearchCrawler._parse_products(page, None)

            if max_products > 0:
                remain = max_products - len(all_products)
                if remain <= 0:
                    break
                batch = batch[:remain]

            new_items = [p for p in batch if p.goods_no not in seen]
            if not new_items and page_idx > 1:
                stopped_duplicate = True
                break
            if not batch and page_idx > 1:
                break

            for p in new_items:
                seen.add(p.goods_no)
                all_products.append(p)

            if not batch and page_idx == 1:
                break

            # 마지막 페이지(24개 미만)면 종료
            if len(batch) < ROWS_PER_PAGE_HINT:
                break

            page_idx += 1

        if stopped_duplicate:
            await self._fallback_collect_after_single_page(
                page,
                url,
                seen,
                all_products,
                max_products=max_products,
            )

        await context.close()

        products = all_products
        if products:
            products = _dedupe_products_by_goods_no(products)

        dom_ids = {p.goods_no for p in products}
        if goods_nos_from_api and len(goods_nos_from_api) > len(dom_ids):
            for gn in sorted(goods_nos_from_api):
                if gn in dom_ids:
                    continue
                if max_products > 0 and len(products) >= max_products:
                    break
                products.append(
                    ProductInfo(
                        goods_no=gn,
                        name="",
                        brand="",
                        price="",
                        review_count="",
                        url=(
                            "https://www.oliveyoung.co.kr/store/goods/getGoodsDetail.do"
                            f"?goodsNo={gn}"
                        ),
                        thumbnail_url="",
                    )
                )
            products = _dedupe_products_by_goods_no(products)

        if not products:
            logger.warning("카테고리 '%s' 상품 없음 (URL: %s)", category_name, url)
        else:
            logger.info("'%s': %d개 상품 추출 완료", category_name, len(products))

        if max_products > 0 and len(products) > max_products:
            products = products[:max_products]

        return products

    async def _click_category_more_if_present(self, page: Page) -> bool:
        """카테고리 목록 '더보기' 등으로 다음 상품을 불러온다 (스크롤만으로는 24건 전후에서 멈춤)."""
        selectors = [
            "button:has-text('더보기')",
            "a:has-text('더보기')",
            "button:has-text('상품 더보기')",
            "a:has-text('상품 더보기')",
            ".btn_goods_more",
            ".btn_more",
            "button.more_btn",
            "a.more_btn",
            "#btnGoodsMore",
        ]
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if await loc.count() == 0:
                    continue
                if not await loc.is_visible():
                    continue
                await loc.click(timeout=4000)
                await page.wait_for_timeout(2200)
                logger.debug("카테고리 더보기 클릭: %s", sel)
                return True
            except Exception:
                continue
        return False

    async def _scroll_load_all_products(self, page: Page, *, max_iterations: int = 200) -> None:
        """스크롤 + 더보기 클릭을 반복해 목록이 더 이상 늘지 않을 때까지 진행한다."""
        idle = 0
        for i in range(max_iterations):
            prev = len(await page.query_selector_all(".cate_prd_list > li"))
            clicked = await self._click_category_more_if_present(page)
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await page.wait_for_timeout(1800)
            curr = len(await page.query_selector_all(".cate_prd_list > li"))
            logger.debug(
                "카테고리 로딩 [%d]: li %d→%d, 더보기=%s",
                i, prev, curr, clicked,
            )
            if clicked or curr > prev:
                idle = 0
            else:
                idle += 1
            if idle >= 20:
                break

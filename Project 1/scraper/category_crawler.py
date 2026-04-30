"""올리브영 카테고리 페이지 기반 상품 목록 수집.

URL 패턴:
  https://www.oliveyoung.co.kr/store/display/getMCategoryList.do?dispCatNo={code}

DOM 구조는 검색 결과 페이지와 동일 (.cate_prd_list > li) 하므로
search.py의 _parse_products 로직을 재사용한다.
"""

from __future__ import annotations

import logging

from playwright.async_api import Browser, async_playwright

from .search import OliveYoungSearchCrawler, ProductInfo

logger = logging.getLogger(__name__)

# ── 카테고리 코드 (올리브영 클렌징 하위 카테고리) ─────────────────────────────
CATEGORIES: dict[str, str] = {
    "클렌징폼/젤":    "100000100100001",
    "오일/밤":        "100000100100004",
    "워터/밀크":      "100000100100005",
    "필링&스크럽":    "100000100100007",
    "립&아이리무버":  "100000100100006",
}

CATEGORY_BASE_URL = (
    "https://www.oliveyoung.co.kr/store/display/getMCategoryList.do"
)


class OliveYoungCategoryCrawler:
    """올리브영 카테고리 페이지에서 상품 목록을 추출한다."""

    def __init__(self, headless: bool = True) -> None:
        self.headless = headless

    async def get_products(
        self,
        category_name: str,
        max_products: int = 10,
        sort: str = "SALE",
    ) -> list[ProductInfo]:
        """카테고리 페이지에서 상품 목록을 추출한다.

        Args:
            category_name: CATEGORIES 키 (예: "클렌징폼/젤")
            max_products: 수집할 최대 상품 수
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
        max_products: int = 10,
        sort: str = "SALE",
    ) -> list[ProductInfo]:
        """이미 열린 브라우저를 재사용해 상품 목록을 추출한다."""
        disp_cat_no = CATEGORIES.get(category_name)
        if not disp_cat_no:
            raise ValueError(f"알 수 없는 카테고리: '{category_name}'")
        url = f"{CATEGORY_BASE_URL}?dispCatNo={disp_cat_no}&sort={sort}"
        return await self._fetch(browser, url, max_products, category_name)

    async def _fetch(
        self,
        browser: Browser,
        url: str,
        max_products: int,
        category_name: str,
    ) -> list[ProductInfo]:
        context = await browser.new_context(
            locale="ko-KR",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = await context.new_page()
        await page.goto(url, wait_until="domcontentloaded")
        await page.wait_for_timeout(4000)

        products = await OliveYoungSearchCrawler._parse_products(page, max_products)
        await context.close()

        if not products:
            logger.warning("카테고리 '%s' 상품 없음 (URL: %s)", category_name, url)
        else:
            logger.info("'%s': %d개 상품 추출 완료", category_name, len(products))

        return products

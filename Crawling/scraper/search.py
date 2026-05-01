from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import quote

from playwright.async_api import Browser, Page, async_playwright

logger = logging.getLogger(__name__)

SEARCH_SORT_OPTIONS = {
    "인기순": "WEIGHT",
    "판매순": "SALE",
    "낮은가격순": "LOW_PRICE",
    "높은가격순": "HIGH_PRICE",
    "리뷰많은순": "REVIEW",
}

SEARCH_BASE_URL = "https://www.oliveyoung.co.kr/store/search/getSearchMain.do"


@dataclass
class ProductInfo:
    """검색 결과에서 추출한 상품 정보."""

    goods_no: str
    name: str
    brand: str
    price: str
    review_count: str
    url: str
    thumbnail_url: str = ""


class OliveYoungSearchCrawler:
    """올리브영 검색 결과 페이지에서 상품 목록을 추출한다.

    실제 DOM 구조:
        ul.cate_prd_list > li
            a.prd_thumb[href*="goodsNo=..."]   → goodsNo 추출
            .tx_name                            → 상품명
            .tx_brand                           → 브랜드명
            .prd_price .tx_cur .tx_num          → 판매가
            .review_point                       → 리뷰 수
    """

    def __init__(self, headless: bool = True) -> None:
        self.headless = headless

    async def search(
        self,
        keyword: str,
        sort: str = "SALE",
        max_products: int = 3,
    ) -> list[ProductInfo]:
        """키워드로 검색하여 상위 N개 상품 정보를 반환."""
        url = f"{SEARCH_BASE_URL}?query={quote(keyword)}&sort={sort}"
        logger.info("검색 시작: keyword=%s, sort=%s", keyword, sort)

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=self.headless)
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

            products = await self._parse_products(page, max_products if max_products > 0 else None)
            await browser.close()

        logger.info("검색 완료: %d개 상품 추출", len(products))
        return products

    async def search_with_browser(
        self,
        browser: Browser,
        keyword: str,
        sort: str = "SALE",
        max_products: int = 3,
    ) -> list[ProductInfo]:
        """이미 열린 브라우저를 재사용하여 검색."""
        url = f"{SEARCH_BASE_URL}?query={quote(keyword)}&sort={sort}"
        logger.info("검색 시작: keyword=%s, sort=%s", keyword, sort)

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

        products = await self._parse_products(page, max_products if max_products > 0 else None)
        await context.close()

        logger.info("검색 완료: %d개 상품 추출", len(products))
        return products

    @staticmethod
    async def _parse_products(page: Page, max_products: int | None = None) -> list[ProductInfo]:
        """검색 결과 DOM에서 상품 정보를 추출.

        max_products가 None이면 페이지에 로드된 항목을 모두 추출한다.
        """
        products: list[ProductInfo] = []

        items = await page.query_selector_all(".cate_prd_list > li")
        if not items:
            logger.warning("검색 결과 목록을 찾지 못함 (.cate_prd_list > li)")
            return products

        logger.debug("검색 결과: %d개 항목 발견", len(items))

        for item in items:
            if max_products is not None and len(products) >= max_products:
                break
            try:
                product = await _extract_product(item)
                if product:
                    products.append(product)
            except Exception as e:
                logger.debug("상품 파싱 실패: %s", e)
                continue

        return products


async def _extract_product(item: object) -> ProductInfo | None:
    """개별 <li> 요소에서 상품 정보를 추출."""
    # goodsNo: a.prd_thumb href에서 추출
    goods_no = ""
    link_el = await item.query_selector("a.prd_thumb")
    if link_el:
        href = await link_el.get_attribute("href") or ""
        if "goodsNo=" in href:
            goods_no = href.split("goodsNo=")[1].split("&")[0]

    if not goods_no:
        return None

    name = await _text(item, ".tx_name")
    brand = await _text(item, ".tx_brand")
    price = await _text(item, ".prd_price .tx_cur .tx_num")
    review_count = await _text(item, ".review_point")

    # 썸네일 이미지 URL
    thumbnail_url = ""
    img_el = await item.query_selector("a.prd_thumb img")
    if img_el:
        src = await img_el.get_attribute("src") or await img_el.get_attribute("data-src") or ""
        if src.startswith("http"):
            thumbnail_url = src

    url = (
        f"https://www.oliveyoung.co.kr/store/goods/getGoodsDetail.do"
        f"?goodsNo={goods_no}"
    )

    return ProductInfo(
        goods_no=goods_no,
        name=name,
        brand=brand,
        price=price,
        review_count=review_count,
        url=url,
        thumbnail_url=thumbnail_url,
    )


async def _text(parent: object, selector: str) -> str:
    """요소 내 텍스트를 안전하게 추출."""
    el = await parent.query_selector(selector)
    if el:
        return (await el.inner_text()).strip()
    return ""

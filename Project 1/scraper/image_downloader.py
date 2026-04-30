"""올리브영 상품 이미지 수집 및 Supabase Storage 업로드.

수집 대상:
  - 썸네일: 상품 상세 페이지 대표 이미지 (image_type='thumbnail')
  - 상세 이미지: '상품 상세정보' 탭 내 이미지 (image_type='detail', OCR 대상)

반환 레코드 형식:
  {"image_url": str, "storage_path": str, "image_type": str}

storage_path 는 Supabase Storage 공개 URL 이므로
Google Cloud Vision OCR에 그대로 전달 가능:
  vision.Image(source=vision.ImageSource(image_uri=storage_path))
"""

from __future__ import annotations

import logging
import mimetypes
from typing import TYPE_CHECKING, Any

import httpx
from playwright.async_api import Browser, Page, async_playwright

if TYPE_CHECKING:
    from .db import SupabaseDB

logger = logging.getLogger(__name__)

MAX_DETAIL_IMAGES = 100

# 올리브영 Next.js 리뉴얼(2025~) 기준 URL 패턴 셀렉터
# 클래스명이 CSS Module로 해시되어 변경되므로 src URL 패턴을 사용한다.

# 대표 썸네일 셀렉터 (우선순위 순)
_THUMBNAIL_SELECTORS = [
    # Next.js 이후: cfimages/cf-goods 경로가 상품 갤러리 이미지
    'img[src*="cfimages/cf-goods/uploads/images/thumbnails"]',
    'img[src*="cfimages/cf-goods"]',
    # 구 올리브영 선택자 (fallback)
    "#mainImg",
    ".goods_thumb img",
    ".prd_img img",
    ".goods_img_area img",
]

# 상세 이미지 컨테이너 셀렉터 (우선순위 순)
_DETAIL_SELECTORS = [
    ".product-info-container img",
]


# 상세정보 탭 클릭 셀렉터
_DETAIL_TAB_SELECTORS = [
    "button[class*='GoodsDetailTabs_btn-more']",
]


class ProductImageDownloader:
    """올리브영 상품 페이지에서 이미지를 수집하고 Supabase Storage에 업로드한다."""

    def __init__(self, headless: bool = False, db: SupabaseDB | None = None) -> None:
        self.headless = headless
        self._db = db

    # ── 공개 인터페이스 ────────────────────────────────────────────────────────

    async def collect(
        self,
        goods_no: str,
        product_url: str,
        browser: Browser | None = None,
        thumbnail_url: str = "",
    ) -> list[dict[str, Any]]:
        """상품 URL에서 썸네일과 상세 이미지를 수집한다.

        browser를 넘기면 기존 브라우저를 재사용, None이면 새로 생성.
        thumbnail_url이 주어지면 페이지에서 썸네일을 재추출하지 않고 해당 URL을 사용한다.

        Returns:
            image_records: [{"image_url": ..., "storage_path": ..., "image_type": ...}]
        """
        if browser is not None:
            return await self._collect_with_browser(goods_no, product_url, browser, thumbnail_url)

        async with async_playwright() as pw:
            b = await pw.chromium.launch(headless=self.headless)
            result = await self._collect_with_browser(goods_no, product_url, b, thumbnail_url)
            await b.close()
        return result

    # ── 내부 구현 ──────────────────────────────────────────────────────────────

    async def _collect_with_browser(
        self,
        goods_no: str,
        product_url: str,
        browser: Browser,
        thumbnail_url: str = "",
    ) -> list[dict[str, Any]]:
        context = await browser.new_context(
            locale="ko-KR",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = await context.new_page()
        records: list[dict[str, Any]] = []

        try:
            await page.goto(product_url, wait_until="networkidle")
            await page.wait_for_timeout(3000)

            # 썸네일: 이미 알고 있는 URL이 있으면 재사용, 없으면 페이지에서 추출
            thumb_url = thumbnail_url or await self._get_thumbnail(page)
            if thumb_url:
                storage = await self._upload(goods_no, thumb_url, "thumbnail_0")
                records.append({
                    "image_url": thumb_url,
                    "storage_path": storage,
                    "image_type": "thumbnail",
                })

            # 상세 이미지 탭으로 이동
            await self._click_detail_tab(page)

            # 한 번에 내리지 않고 단계별로 스크롤 (Lazy Loading 대응)
            for _ in range(100): # 페이지 길이에 따라 횟수 조절
                await page.mouse.wheel(0, 800) # 2000픽셀씩 아래로 스크롤
                await page.wait_for_timeout(100) # 각 스크롤 사이 1초 대기

            # 스크롤 완료 후 모든 이미지가 렌더링될 때까지 최종 대기
            await page.wait_for_timeout(2000)

            detail_urls = await self._get_detail_images(page)
            for idx, img_url in enumerate(detail_urls[:MAX_DETAIL_IMAGES]):
                storage = await self._upload(goods_no, img_url, f"detail_{idx}")
                records.append({
                    "image_url": img_url,
                    "storage_path": storage,
                    "image_type": "detail",
                })

        except Exception as exc:
            logger.warning("이미지 수집 중 오류 (goodsNo=%s): %s", goods_no, exc)
        finally:
            await context.close()

        logger.info(
            "이미지 수집 완료: goodsNo=%s | 썸네일 %d + 상세 %d장",
            goods_no,
            sum(1 for r in records if r["image_type"] == "thumbnail"),
            sum(1 for r in records if r["image_type"] == "detail"),
        )
        return records

    async def _get_thumbnail(self, page: Page) -> str:
        for selector in _THUMBNAIL_SELECTORS:
            try:
                el = await page.query_selector(selector)
                if not el:
                    continue
                src = (
                    await el.get_attribute("src")
                    or await el.get_attribute("data-src")
                    or ""
                )
                src = src.strip()
                if src.startswith("http") and "image.oliveyoung.co.kr" in src:
                    return src
            except Exception:
                continue
        # fallback: oliveyoung 이미지 서버 src 있는 첫 번째 img
        try:
            imgs = await page.query_selector_all("img")
            for img in imgs:
                src = (await img.get_attribute("src") or "").strip()
                if "image.oliveyoung.co.kr" in src and "thumbnails" in src:
                    return src
        except Exception:
            pass
        return ""

    async def _get_detail_images(self, page: Page) -> list[str]:
        for selector in _DETAIL_SELECTORS:
            try:
                elements = await page.query_selector_all(selector)
                if not elements:
                    continue
                urls: list[str] = []
                for el in elements:
                    src = (
                        await el.get_attribute("src")
                        or await el.get_attribute("data-src")
                        or ""
                    ).strip()
                    if src.startswith("http") and src not in urls:
                        urls.append(src)
                if urls:
                    logger.debug(
                        "상세 이미지 %d장 발견 (selector: %s)", len(urls), selector
                    )
                    return urls
            except Exception:
                continue
        logger.debug("상세 이미지를 찾지 못했습니다.")
        return []

    async def _click_detail_tab(self, page: Page) -> None:
        for selector in _DETAIL_TAB_SELECTORS:
            try:
                el = await page.query_selector(selector)
                if el and await el.is_visible():
                    await el.click()
                    logger.debug("상세정보 탭 클릭: %s", selector)
                    return
            except Exception:
                continue

    async def _upload(self, goods_no: str, img_url: str, name_hint: str) -> str:
        """이미지를 httpx로 다운로드하고 Supabase Storage에 업로드.

        DB(SupabaseDB)가 주입되지 않은 경우 URL만 반환하고 업로드는 건너뜀.
        """
        if self._db is None:
            return img_url  # Storage 없이 원본 URL 저장

        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
                resp = await client.get(img_url)
                if resp.status_code != 200:
                    logger.warning(
                        "이미지 다운로드 실패 (HTTP %d): %s", resp.status_code, img_url
                    )
                    return img_url

                content_type = resp.headers.get("content-type", "image/jpeg").split(";")[0]
                ext = mimetypes.guess_extension(content_type) or ".jpg"
                filename = f"{name_hint}{ext}"

                storage_url = self._db.upload_image(
                    goods_no, filename, resp.content, content_type
                )
                return storage_url or img_url

        except Exception as exc:
            logger.warning("이미지 업로드 중 오류 (%s): %s", img_url, exc)
            return img_url

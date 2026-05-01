"""Supabase 연동 모듈.

환경변수 SUPABASE_URL / SUPABASE_KEY 가 설정된 .env 파일이 필요하다.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv
from supabase import Client, create_client

_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(_ROOT / ".env")
# 새 Organization/프로젝트 전용: 루트에 .env.local 을 두면 URL/KEY가 여기서 덮어써진다.
load_dotenv(_ROOT / ".env.local", override=True)

logger = logging.getLogger(__name__)

_BUCKET_DEFAULT = "product-images"
_BATCH_SIZE = 500  # 리뷰 bulk upsert 단위


def _project_ref_from_supabase_url(url: str) -> str | None:
    try:
        host = urlparse(url).hostname or ""
        if host.endswith(".supabase.co"):
            return host.split(".")[0]
    except Exception:
        pass
    return None


def _project_ref_from_anon_jwt(key: str) -> str | None:
    """JWT anon 키 페이로드의 ref 필드 (검증 없이 디코드만)."""
    try:
        parts = key.split(".")
        if len(parts) < 2:
            return None
        pad = "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + pad))
        ref = payload.get("ref")
        return str(ref) if ref else None
    except Exception:
        return None


def _make_client(api_key: str | None = None) -> Client:
    """Supabase 클라이언트 생성. api_key가 None이면 SUPABASE_KEY(anon) 사용."""
    url = os.environ.get("SUPABASE_URL", "").strip()
    key = (
        api_key.strip()
        if api_key is not None
        else os.environ.get("SUPABASE_KEY", "").strip()
    )
    if not url or not key:
        raise RuntimeError(
            "SUPABASE_URL 또는 SUPABASE_KEY 환경변수가 없습니다.\n"
            ".env 파일을 프로젝트 루트에 만들고 .env.example을 참고해 값을 채워주세요."
        )
    ref_url = _project_ref_from_supabase_url(url)
    # publishable/secret 키(sb_...)는 JWT가 아니므로 ref 추출 생략 → 아래 검사 스킵
    ref_key = (
        None
        if key.startswith(("sb_publishable_", "sb_secret_"))
        else _project_ref_from_anon_jwt(key)
    )
    if ref_url and ref_key and ref_url != ref_key:
        raise RuntimeError(
            f"SUPABASE_URL 의 프로젝트({ref_url})와 SUPABASE_KEY 의 ref({ref_key})가 다릅니다.\n"
            "새 대시보드 프로젝트면: Project Settings → API → anon(public) 키를 복사해 "
            ".env.local 에 SUPABASE_URL 과 함께 넣어주세요."
        )
    return create_client(url, key)


class SupabaseDB:
    """Supabase 테이블 upsert 및 Storage 업로드 래퍼."""

    def __init__(self) -> None:
        self._client: Client = _make_client()
        self._bucket: str = os.environ.get("SUPABASE_BUCKET", _BUCKET_DEFAULT)
        svc = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
        self._admin_client: Client | None = _make_client(svc) if svc else None

    def _client_for_delete(self) -> Client:
        """DELETE는 RLS에 막히기 쉬우므로 service_role이 있으면 우선 사용."""
        return self._admin_client or self._client

    # ── 데이터 초기화 ─────────────────────────────────────────

    def clear_all_data(self) -> dict[str, int]:
        """모든 테이블 데이터를 FK 의존 역순으로 삭제하고 삭제 건수를 반환한다.

        anon 키만 쓰는 경우 Row Level Security 때문에 DELETE가 0건 처리될 수 있다.
        그때는 .env에 SUPABASE_SERVICE_ROLE_KEY를 넣거나, SQL Editor에서 TRUNCATE 하면 된다.
        """
        delete_client = self._client_for_delete()
        if self._admin_client is None:
            logger.warning(
                "SUPABASE_SERVICE_ROLE_KEY가 없습니다. anon 키만으로는 RLS 때문에 "
                "전체 삭제가 실패할 수 있습니다."
            )

        before: dict[str, int] = {}
        for table in ("product_images", "reviews", "products", "categories"):
            resp = delete_client.table(table).select("id", count="exact").limit(0).execute()
            before[table] = resp.count or 0

        for table in ("product_images", "reviews", "products", "categories"):
            if before[table] <= 0:
                continue
            delete_client.table(table).delete().neq("id", 0).execute()
            check = (
                delete_client.table(table)
                .select("id", count="exact")
                .limit(0)
                .execute()
            )
            remaining = check.count or 0
            if remaining > 0:
                raise RuntimeError(
                    f"테이블 '{table}' 삭제 후에도 {remaining}건이 남았습니다. "
                    "Supabase에서 RLS가 DELETE를 막는 경우가 많습니다.\n"
                    "  • .env에 Project Settings → API의 service_role 키를 "
                    "SUPABASE_SERVICE_ROLE_KEY 로 추가한 뒤 다시 시도하거나,\n"
                    "  • SQL Editor에서 아래를 실행하세요 (의존 순서):\n"
                    "    TRUNCATE product_images, reviews, products, categories RESTART IDENTITY CASCADE;"
                )
            logger.info("테이블 %s: %d건 삭제 완료", table, before[table])

        return before

    def clear_products_and_related(self) -> dict[str, int]:
        """products 및 reviews·product_images 만 비운다. categories 는 유지한다.

        Phase 1만 끝난 상태에서 Phase 2 를 처음부터 다시 돌릴 때 사용한다.
        """
        delete_client = self._client_for_delete()
        if self._admin_client is None:
            logger.warning(
                "SUPABASE_SERVICE_ROLE_KEY가 없습니다. anon 키만으로는 RLS 때문에 "
                "삭제가 실패할 수 있습니다."
            )

        before: dict[str, int] = {}
        for table in ("product_images", "reviews", "products"):
            resp = delete_client.table(table).select("id", count="exact").limit(0).execute()
            before[table] = resp.count or 0

        for table in ("product_images", "reviews", "products"):
            if before[table] <= 0:
                continue
            delete_client.table(table).delete().neq("id", 0).execute()
            check = (
                delete_client.table(table)
                .select("id", count="exact")
                .limit(0)
                .execute()
            )
            remaining = check.count or 0
            if remaining > 0:
                raise RuntimeError(
                    f"테이블 '{table}' 삭제 후에도 {remaining}건이 남았습니다. "
                    "RLS가 DELETE를 막는 경우 .env에 SUPABASE_SERVICE_ROLE_KEY를 넣거나,\n"
                    "  SQL Editor에서:\n"
                    "  TRUNCATE product_images, reviews, products RESTART IDENTITY CASCADE;"
                )
            logger.info("테이블 %s: %d건 삭제 완료", table, before[table])

        return before

    def get_table_counts(self) -> dict[str, int]:
        """각 테이블의 행 수를 반환한다."""
        counts: dict[str, int] = {}
        for table in ("categories", "products", "reviews", "product_images"):
            resp = self._client.table(table).select("id", count="exact").limit(0).execute()
            counts[table] = resp.count or 0
        return counts

    # ── categories ────────────────────────────────────────────

    def save_category(self, name: str, disp_cat_no: str) -> int:
        """카테고리를 get-or-create하고 id를 반환한다.

        기존 upsert 대신 SELECT → INSERT 패턴을 사용하여
        PostgreSQL 시퀀스가 불필요하게 소비되는 문제를 방지한다.
        """
        resp = (
            self._client.table("categories")
            .select("id")
            .eq("name", name)
            .execute()
        )
        if resp.data:
            cat_id = resp.data[0]["id"]
            logger.debug("카테고리 기존: %s (id=%d)", name, cat_id)
            return cat_id

        resp = (
            self._client.table("categories")
            .insert({"name": name, "disp_cat_no": disp_cat_no})
            .execute()
        )
        cat_id = resp.data[0]["id"]
        logger.debug("카테고리 신규: %s (id=%d)", name, cat_id)
        return cat_id

    # ── products ──────────────────────────────────────────────

    def save_product(self, category_id: int, product_info: Any) -> int:
        """상품을 get-or-create하고 id를 반환한다.

        product_info는 ProductInfo dataclass 또는 동일 속성을 가진 객체.
        """
        resp = (
            self._client.table("products")
            .select("id")
            .eq("goods_no", product_info.goods_no)
            .execute()
        )
        if resp.data:
            product_id = resp.data[0]["id"]
            logger.debug("상품 기존: %s (id=%d)", product_info.goods_no, product_id)
            return product_id

        data = {
            "category_id": category_id,
            "goods_no": product_info.goods_no,
            "name": product_info.name,
            "brand": product_info.brand,
            "price": product_info.price,
            "total_review_count": product_info.review_count,
            "url": product_info.url,
            "thumbnail_url": getattr(product_info, "thumbnail_url", "") or "",
            "period_extended": False,
        }
        resp = (
            self._client.table("products")
            .insert(data)
            .execute()
        )
        product_id = resp.data[0]["id"]
        logger.debug("상품 신규: %s (id=%d)", product_info.goods_no, product_id)
        return product_id

    def product_exists(self, goods_no: str) -> bool:
        """해당 goods_no가 이미 수집된 상품인지 확인한다."""
        resp = (
            self._client.table("products")
            .select("id")
            .eq("goods_no", goods_no)
            .execute()
        )
        return len(resp.data) > 0

    def product_has_reviews(self, goods_no: str) -> bool:
        """해당 상품에 리뷰가 이미 존재하는지 확인한다."""
        return self.product_review_count(goods_no) > 0

    def product_review_count(self, goods_no: str) -> int:
        """해당 상품의 DB 리뷰 수를 반환한다 (--resume 용)."""
        prod_resp = (
            self._client.table("products")
            .select("id")
            .eq("goods_no", goods_no)
            .execute()
        )
        if not prod_resp.data:
            return 0
        product_id = prod_resp.data[0]["id"]
        review_resp = (
            self._client.table("reviews")
            .select("id", count="exact")
            .eq("product_id", product_id)
            .limit(0)
            .execute()
        )
        return review_resp.count or 0

    def get_all_products(self) -> list[dict[str, Any]]:
        """DB에 저장된 모든 상품을 반환한다 (이미지 수집 등에 사용)."""
        resp = (
            self._client.table("products")
            .select(
                "id, goods_no, name, url, thumbnail_url, category_id, period_extended"
            )
            .order("id")
            .execute()
        )
        return resp.data

    def get_products_by_category(self, category_id: int) -> list[dict[str, Any]]:
        """특정 카테고리의 상품 목록을 반환한다."""
        resp = (
            self._client.table("products")
            .select(
                "id, goods_no, name, url, thumbnail_url, category_id, period_extended"
            )
            .eq("category_id", category_id)
            .order("id")
            .execute()
        )
        return resp.data

    def set_product_period_extended(self, product_id: int, period_extended: bool) -> None:
        """리뷰 수집 시 기간 이전 보강(하한 채움) 여부를 상품에 기록한다."""
        self._client.table("products").update(
            {"period_extended": period_extended}
        ).eq("id", product_id).execute()

    def get_all_categories(self) -> list[dict[str, Any]]:
        """저장된 모든 카테고리를 반환한다."""
        resp = (
            self._client.table("categories")
            .select("id, name, disp_cat_no")
            .order("id")
            .execute()
        )
        return resp.data

    def get_products_without_reviews(self) -> list[dict[str, Any]]:
        """리뷰가 없는 상품 목록을 반환한다 (리뷰 수집 재시도용)."""
        all_products = self.get_all_products()
        result = []
        for prod in all_products:
            review_resp = (
                self._client.table("reviews")
                .select("id", count="exact")
                .eq("product_id", prod["id"])
                .limit(0)
                .execute()
            )
            if (review_resp.count or 0) == 0:
                result.append(prod)
        return result

    def get_products_under_target(self, target: int = 200) -> list[dict[str, Any]]:
        """리뷰 수가 목표치 미만인 상품 목록을 반환한다."""
        all_products = self.get_all_products()
        result = []
        for prod in all_products:
            review_resp = (
                self._client.table("reviews")
                .select("id", count="exact")
                .eq("product_id", prod["id"])
                .limit(0)
                .execute()
            )
            count = review_resp.count or 0
            if count < target:
                prod["current_review_count"] = count
                result.append(prod)
        return result

    def delete_reviews_for_product(self, product_id: int) -> int:
        """특정 상품의 리뷰를 모두 삭제하고 삭제 건수를 반환한다."""
        dc = self._client_for_delete()
        resp = (
            dc.table("reviews")
            .select("id", count="exact")
            .eq("product_id", product_id)
            .limit(0)
            .execute()
        )
        count = resp.count or 0
        if count > 0:
            dc.table("reviews").delete().eq("product_id", product_id).execute()
            check = (
                dc.table("reviews")
                .select("id", count="exact")
                .eq("product_id", product_id)
                .limit(0)
                .execute()
            )
            if (check.count or 0) > 0:
                raise RuntimeError(
                    "리뷰 삭제가 RLS에 막혔습니다. .env에 SUPABASE_SERVICE_ROLE_KEY를 추가하세요."
                )
        return count

    def get_products_without_images(self) -> list[dict[str, Any]]:
        """이미지가 아직 수집되지 않은 상품 목록을 반환한다."""
        all_products = self.get_all_products()
        result = []
        for prod in all_products:
            img_resp = (
                self._client.table("product_images")
                .select("id")
                .eq("product_id", prod["id"])
                .limit(1)
                .execute()
            )
            if not img_resp.data:
                result.append(prod)
        return result

    # ── reviews ───────────────────────────────────────────────

    def save_reviews(
        self, product_id: int, reviews: list[dict[str, Any]]
    ) -> int:
        """리뷰 목록을 INSERT하고 저장된 총 건수를 반환한다.

        이미 존재하는 review_id는 무시(DO NOTHING)하여
        다른 product의 리뷰를 덮어쓰는 문제를 방지한다.
        """
        if not reviews:
            return 0

        records = [{"product_id": product_id, **r} for r in reviews]
        total = 0
        for i in range(0, len(records), _BATCH_SIZE):
            batch = records[i : i + _BATCH_SIZE]
            self._client.table("reviews").upsert(
                batch, on_conflict="review_id,product_id", ignore_duplicates=True
            ).execute()
            total += len(batch)
            logger.debug(
                "리뷰 저장: %d건 (product_id=%d, batch %d~%d)",
                len(batch), product_id, i + 1, i + len(batch),
            )
        return total

    # ── product_images ────────────────────────────────────────

    def save_product_images(
        self, product_id: int, images: list[dict[str, Any]]
    ) -> None:
        """상품 이미지 레코드 목록을 upsert한다.

        images 각 원소: {"image_url": ..., "storage_path": ..., "image_type": ...}
        """
        if not images:
            return
        records = [{"product_id": product_id, **img} for img in images]
        self._client.table("product_images").upsert(
            records, on_conflict="image_url"
        ).execute()
        logger.debug("이미지 메타 저장: %d건 (product_id=%d)", len(records), product_id)

    # ── Storage ───────────────────────────────────────────────

    def upload_image(
        self,
        goods_no: str,
        filename: str,
        image_bytes: bytes,
        content_type: str = "image/jpeg",
    ) -> str:
        """이미지를 Supabase Storage에 업로드하고 공개 URL을 반환한다.

        반환된 URL은 Google Cloud Vision API의 image.source.imageUri 로
        그대로 전달할 수 있다.

        실패 시 빈 문자열 반환 (크롤링 중단 없이 계속 진행).
        """
        path = f"products/{goods_no}/{filename}"
        try:
            self._client.storage.from_(self._bucket).upload(
                path=path,
                file=image_bytes,
                file_options={"content-type": content_type, "upsert": "true"},
            )
            public_url: str = self._client.storage.from_(self._bucket).get_public_url(path)
            logger.debug("Storage 업로드 완료: %s", path)
            return public_url
        except Exception as exc:
            logger.warning("Storage 업로드 실패 (%s): %s", path, exc)
            return ""

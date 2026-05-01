from __future__ import annotations

import csv
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class ReviewExporter:
    """리뷰 데이터를 CSV와 JSON으로 저장한다."""

    CSV_COLUMNS = [
        "review_id",
        "review_text",
        "star_score",
        "nickname",
        "review_date",
        "skin_type",
        "skin_tone",
        "purchase_option",
        "like_count",
        "has_photo",
        "is_repurchase",
        "review_type",
        "review_images",
    ]

    def __init__(self, output_dir: str | Path = "output") -> None:
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def export(
        self,
        reviews: list[dict[str, Any]],
        goods_no: str,
        product_name: str,
    ) -> dict[str, Path]:
        """CSV + JSON으로 동시 저장하고, 저장 경로를 반환."""
        safe_name = self._sanitize_filename(product_name)
        base = f"{goods_no}_{safe_name}"

        csv_path = self._export_csv(reviews, base)
        json_path = self._export_json(reviews, base)

        return {"csv": csv_path, "json": json_path}

    def _export_csv(self, reviews: list[dict], base: str) -> Path:
        path = self.output_dir / f"{base}.csv"
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=self.CSV_COLUMNS,
                extrasaction="ignore",
            )
            writer.writeheader()
            for review in reviews:
                writer.writerow(review)
        logger.info("CSV 저장 완료: %s (%d건)", path, len(reviews))
        return path

    def _export_json(self, reviews: list[dict], base: str) -> Path:
        path = self.output_dir / f"{base}.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(reviews, f, ensure_ascii=False, indent=2)
        logger.info("JSON 저장 완료: %s (%d건)", path, len(reviews))
        return path

    @staticmethod
    def _sanitize_filename(name: str) -> str:
        """파일명에 사용 불가능한 문자를 제거."""
        sanitized = re.sub(r'[\\/:*?"<>|]', "", name)
        sanitized = sanitized.strip()
        return sanitized[:60] if len(sanitized) > 60 else sanitized


class SessionExporter(ReviewExporter):
    """키워드 크롤링 세션 단위로 결과를 저장한다.

    output/{keyword}_{timestamp}/ 폴더에 상품별 파일 + summary.json 생성.
    """

    def __init__(self, keyword: str, base_output_dir: str | Path = "output") -> None:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_keyword = self._sanitize_filename(keyword)
        session_dir = Path(base_output_dir) / f"{safe_keyword}_{timestamp}"
        self.session_dir = session_dir
        self.raw_dir = session_dir / "raw"
        super().__init__(output_dir=session_dir)

    def get_raw_dir(self) -> Path:
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        return self.raw_dir

    def export_session_summary(
        self,
        keyword: str,
        search_sort: str,
        review_sort: str,
        max_reviews: int,
        products: list[dict[str, Any]],
        results: list[dict[str, Any]],
    ) -> Path:
        """세션 전체 요약을 summary.json으로 저장."""
        summary = {
            "keyword": keyword,
            "search_sort": search_sort,
            "review_sort": review_sort,
            "max_reviews_per_product": max_reviews,
            "crawled_at": datetime.now().isoformat(),
            "total_products": len(products),
            "total_reviews": sum(r.get("review_count", 0) for r in results),
            "products": [],
        }

        for product, result in zip(products, results):
            summary["products"].append({
                "goods_no": product.get("goods_no", ""),
                "name": product.get("name", ""),
                "brand": product.get("brand", ""),
                "reviews_collected": result.get("review_count", 0),
                "login_required_hit": result.get("login_required_hit", False),
            })

        path = self.session_dir / "summary.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        logger.info("세션 요약 저장: %s", path)
        return path

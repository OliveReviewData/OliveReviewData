from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

logger = logging.getLogger(__name__)


def parse_oliveyoung_review_date(value: str | None) -> date | None:
    """올리브영 리뷰 날짜 문자열(예: '2026.04.09')을 date로 변환한다."""
    if not value:
        return None
    s = str(value).strip()[:19].replace(".", "-")
    if len(s) >= 10:
        s10 = s[:10]
        try:
            return datetime.strptime(s10, "%Y-%m-%d").date()
        except ValueError:
            pass
    return None


def filter_reviews_by_date_range(
    reviews: list[dict[str, Any]],
    start: date,
    end: date,
) -> list[dict[str, Any]]:
    """정규화된 리뷰 dict(review_date 필드)를 기준일 구간으로 필터한다."""
    out: list[dict[str, Any]] = []
    for r in reviews:
        rd = parse_oliveyoung_review_date(r.get("review_date"))
        if rd is None:
            continue
        if start <= rd <= end:
            out.append(r)
    return out


def review_date_range_with_min_floor(
    reviews: list[dict[str, Any]],
    start: date,
    end: date,
    min_count: int,
) -> list[dict[str, Any]]:
    """기간 [start, end] 리뷰는 모두 포함하고, 개수가 min_count 미만이면
    start 이전(과거) 리뷰를 작성일 최신순으로 채워 min_count에 맞춘다.
    전체 리뷰가 min_count보다 적으면 가능한 만큼만 반환한다.
    """
    in_range = filter_reviews_by_date_range(reviews, start, end)
    if min_count <= 0:
        return in_range
    if len(in_range) >= min_count:
        return in_range

    need = min_count - len(in_range)
    in_ids = {r.get("review_id") for r in in_range if r.get("review_id") is not None}
    older_pairs: list[tuple[date, dict[str, Any]]] = []
    for r in reviews:
        rid = r.get("review_id")
        if rid is not None and rid in in_ids:
            continue
        rd = parse_oliveyoung_review_date(r.get("review_date"))
        if rd is None or rd >= start:
            continue
        older_pairs.append((rd, r))

    older_pairs.sort(key=lambda x: x[0], reverse=True)
    supplemental = [r for _, r in older_pairs[:need]]
    return in_range + supplemental


def product_used_period_extension(
    reviews: list[dict[str, Any]],
    start: date,
    end: date,
    min_count: int,
) -> bool:
    """최소 건수(min_count) 보강을 위해 기간 시작일(start) 이전 리뷰가 포함되었는지.

    DB products.period_extended 와 동일한 판정. min_count<=0 이면 항상 False.
    """
    if min_count <= 0:
        return False
    in_range = filter_reviews_by_date_range(reviews, start, end)
    if len(in_range) >= min_count:
        return False
    for r in reviews:
        rd = parse_oliveyoung_review_date(r.get("review_date"))
        if rd is not None and rd < start:
            return True
    return False


# 올리브영 피부타입 코드 → 한글 매핑
SKIN_TYPE_MAP = {
    "A01": "건성",
    "A02": "중성",
    "A03": "복합성",
    "A04": "지성",
}

SKIN_TONE_MAP = {
    "B01": "쿨톤",
    "B02": "웜톤",
    "B03": "뉴트럴",
    "B04": "잘 모르겠어요",
}

IMAGE_BASE_URL = "https://image.oliveyoung.co.kr/cfimages/cf-goods/uploads/images/reviewimg"


class ReviewParser:
    """올리브영 cursor API 응답에서 리뷰 데이터를 추출한다.

    실제 API 응답 구조:
        {
            "status": "SUCCESS",
            "data": {
                "goodsReviewList": [
                    {
                        "reviewId": ...,
                        "content": "리뷰 본문",
                        "reviewScore": 5,
                        "createdDateTime": "2026.04.09",
                        "recommendCount": 71,
                        "profileDto": {
                            "memberNickname": "닉네임",
                            "skinType": "A03",
                            ...
                        },
                        "goodsDto": {
                            "optionName": "옵션명",
                            ...
                        },
                        "photoReviewList": [...],
                        ...
                    }
                ]
            }
        }
    """

    def parse_all(
        self,
        raw_responses: list[dict[str, Any]],
        target_goods_no: str | None = None,
    ) -> list[dict[str, Any]]:
        """모든 raw 응답에서 리뷰를 추출하여 단일 리스트로 반환.

        target_goods_no가 주어지면 해당 상품의 리뷰만 포함하고
        추천/관련 상품의 리뷰는 제외한다.
        """
        all_reviews: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        skipped_other_product = 0

        for i, response in enumerate(raw_responses):
            review_list = self._extract_review_list(response)
            if not review_list:
                logger.debug("응답 #%d: 리뷰 리스트 없음 (건너뜀)", i)
                continue

            for raw_review in review_list:
                review_id = raw_review.get("reviewId")
                if review_id is None or review_id in seen_ids:
                    continue

                if target_goods_no:
                    goods = raw_review.get("goodsDto") or {}
                    if goods.get("goodsNo") and goods["goodsNo"] != target_goods_no:
                        skipped_other_product += 1
                        continue

                seen_ids.add(review_id)

                parsed = self._parse_single(raw_review)
                if parsed:
                    all_reviews.append(parsed)

            logger.debug("응답 #%d: %d개 리뷰 파싱", i, len(review_list))

        if skipped_other_product:
            logger.info(
                "다른 상품 리뷰 %d건 필터링됨 (target=%s)",
                skipped_other_product, target_goods_no,
            )
        logger.info("파싱 완료: %d개 리뷰 (중복 제거 후)", len(all_reviews))
        return all_reviews

    def extract_product_info(self, raw_responses: list[dict[str, Any]]) -> dict[str, Any]:
        """stats 응답에서 상품 정보를 추출."""
        for response in raw_responses:
            data = response.get("data", {})
            if isinstance(data, dict) and "goodsName" in data:
                return {
                    "goods_name": data.get("goodsName", ""),
                    "review_count": data.get("reviewCount", 0),
                    "average_rating": data.get("ratingDistribution", {}).get("averageRating"),
                }
        return {}

    @staticmethod
    def _extract_review_list(response: dict[str, Any]) -> list[dict] | None:
        """응답에서 goodsReviewList를 추출."""
        if not isinstance(response, dict):
            return None
        data = response.get("data")
        if isinstance(data, dict):
            review_list = data.get("goodsReviewList")
            if isinstance(review_list, list):
                return review_list
        return None

    @staticmethod
    def _parse_single(raw: dict[str, Any]) -> dict[str, Any] | None:
        """개별 리뷰를 정규화된 딕셔너리로 변환."""
        if not isinstance(raw, dict):
            return None

        content = raw.get("content")
        if not content:
            return None

        profile = raw.get("profileDto") or {}
        goods = raw.get("goodsDto") or {}
        photos = raw.get("photoReviewList") or []

        skin_code = profile.get("skinType", "")
        skin_tone_code = profile.get("skinTone", "")

        photo_urls = [
            f"{IMAGE_BASE_URL}/{p['imagePath']}"
            for p in photos
            if isinstance(p, dict) and "imagePath" in p
        ]

        return {
            "review_id": raw.get("reviewId"),
            "review_text": content,
            "star_score": raw.get("reviewScore"),
            "nickname": profile.get("memberNickname"),
            "review_date": raw.get("createdDateTime"),
            "skin_type": SKIN_TYPE_MAP.get(skin_code, skin_code),
            "skin_tone": SKIN_TONE_MAP.get(skin_tone_code, skin_tone_code),
            "purchase_option": (goods.get("optionName") or "").strip(),
            "like_count": raw.get("recommendCount"),
            "has_photo": raw.get("hasPhoto", False),
            "is_repurchase": raw.get("isRepurchase", False),
            "review_type": raw.get("reviewType"),
            "review_images": " | ".join(photo_urls) if photo_urls else "",
        }

"""Phase 3 범위 테스트: DB products.id 필터로 여러 상품 리뷰 수집 (main_pipeline Phase 3 와 동일 로직).

  실행 (프로젝트 루트):
    python test_review_one_product.py --product-id-min 10 --product-id-max 50
    python test_review_one_product.py --product-id-min 1 --product-id-max 500 --limit 3
    python test_review_one_product.py --goods-no A000...   # 해당 상품 1건만

  아래 REVIEW_* 는 main_pipeline.py 와 맞출 것.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from datetime import date
from pathlib import Path

from playwright.async_api import async_playwright

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from main_pipeline import filter_products_by_db_id

LOGIN_STATE_FILE = Path(__file__).resolve().parent / "login_state.json"
from scraper.crawler import OliveYoungReviewCrawler
from scraper.db import SupabaseDB
from scraper.parser import product_used_period_extension

DEFAULT_REVIEW_SORT = "RECENT"
REVIEW_DATE_START = date(2026, 2, 21)
REVIEW_DATE_END = date(2026, 4, 21)
REVIEW_MIN_COUNT_PER_PRODUCT = 100


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if not verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)


async def run_batch(
    *,
    goods_no: str | None,
    headless: bool,
    save_to_db: bool,
    no_login_browser: bool = False,
    product_id_min: int | None = None,
    product_id_max: int | None = None,
    limit: int | None = None,
) -> None:
    db = SupabaseDB()
    products = db.get_all_products()
    if not products:
        print("[오류] products 테이블에 상품이 없습니다. Phase 2를 먼저 완료하세요.")
        sys.exit(1)

    range_active = product_id_min is not None or product_id_max is not None
    if range_active:
        before = len(products)
        products = filter_products_by_db_id(
            products,
            id_min=product_id_min,
            id_max=product_id_max,
        )
        print(
            f"→ main_pipeline 과 동일 필터 (products.id): "
            f"{before}개 → {len(products)}개 "
            f"(min={product_id_min}, max={product_id_max})\n"
        )
        if not products:
            print("[오류] 범위 안에 상품이 없습니다.")
            sys.exit(1)
    elif goods_no is None:
        print(
            f"→ id 범위 미지정: DB 전체 {len(products)}개 상품을 대상으로 합니다.\n"
            "  (일부만 보려면 --product-id-min / --max 또는 --limit 사용)\n"
        )

    if goods_no:
        targets = [p for p in products if p["goods_no"] == goods_no]
        if not targets:
            print(
                f"[오류] goods_no={goods_no} 인 상품을 "
                f"{'이 id 범위 안에서 ' if range_active else ''}찾지 못했습니다."
            )
            sys.exit(1)
    else:
        targets = list(products)

    if limit is not None:
        if limit < 1:
            print("[오류] --limit 은 1 이상이어야 합니다.")
            sys.exit(1)
        targets = targets[:limit]
        print(f"→ --limit 적용: 처음 {len(targets)}개만 처리\n")

    storage_state = None
    if LOGIN_STATE_FILE.exists():
        with open(LOGIN_STATE_FILE, encoding="utf-8") as f:
            storage_state = json.load(f)
        c = len(storage_state.get("cookies", []))
        print(f"→ login_state.json 사용 (쿠키 {c}개)\n")
    elif no_login_browser:
        print(
            "→ login_state.json 없음, --no-login 으로 비로그인 진행합니다.\n"
            "  (브라우저 로그인을 쓰려면 --no-login 을 빼고 다시 실행하세요.)\n"
        )
    else:
        print("→ login_state.json 없음, 브라우저에서 로그인합니다...\n")
        try:
            storage_state = await OliveYoungReviewCrawler.auto_detect_login()
            with open(LOGIN_STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(storage_state, f, ensure_ascii=False)
            print(
                f"→ login_state.json 저장 (쿠키 {len(storage_state.get('cookies', []))}개)\n"
            )
        except RuntimeError as e:
            print(f"[오류] 로그인 실패: {e}")
            sys.exit(1)

    print("────────────────────────────────────────")
    print(f"리뷰 범위 테스트 - 대상 {len(targets)}개 (Phase 3 동일: 컨텍스트 1개 재사용)")
    print("────────────────────────────────────────")
    print(
        f"  수집 기간: {REVIEW_DATE_START} ~ {REVIEW_DATE_END} | "
        f"최소 {REVIEW_MIN_COUNT_PER_PRODUCT}건 보강 | 정렬: {DEFAULT_REVIEW_SORT}"
    )
    print("────────────────────────────────────────\n")

    def _make_crawler(state: dict | None) -> OliveYoungReviewCrawler:
        return OliveYoungReviewCrawler(
            headless=headless, save_raw=False, storage_state=state
        )

    rev_crawler = _make_crawler(storage_state)
    success_count = 0
    fail_count = 0
    relogin_count = 0
    total_review_rows_saved = 0
    t0 = time.perf_counter()

    idx = 0
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            **OliveYoungReviewCrawler.chromium_launch_kwargs(headless)
        )
        review_ctx = await rev_crawler.new_review_context(browser)
        try:
            while idx < len(targets):
                prod = targets[idx]
                product_id = prod["id"]
                name = (prod.get("name") or "")[:40]
                gno = prod["goods_no"]

                print(f"  [{idx + 1}/{len(targets)}] {name} ({gno})  id={product_id}")

                try:
                    result = await rev_crawler.crawl_in_browser(
                        browser,
                        prod["url"],
                        max_reviews=0,
                        review_sort=DEFAULT_REVIEW_SORT,
                        review_date_start=REVIEW_DATE_START,
                        review_date_end=REVIEW_DATE_END,
                        scroll_stop_if_oldest_before=REVIEW_DATE_START,
                        min_reviews_after_filter=REVIEW_MIN_COUNT_PER_PRODUCT,
                        block_heavy_assets=True,
                        existing_context=review_ctx,
                    )
                except Exception as exc:
                    print(f"    [실패] {exc}")
                    fail_count += 1
                    idx += 1
                    continue

                n = len(result.reviews) if result and result.reviews else 0
                period_ext = product_used_period_extension(
                    result.reviews or [],
                    REVIEW_DATE_START,
                    REVIEW_DATE_END,
                    REVIEW_MIN_COUNT_PER_PRODUCT,
                )
                print(
                    f"    → 리뷰 {n}건 | period_extended={period_ext}"
                    + (" | loginRequired" if result.login_required_hit else "")
                )

                review_count = 0
                if save_to_db and result.reviews:
                    review_count = db.save_reviews(product_id, result.reviews)
                    total_review_rows_saved += review_count

                if result.login_required_hit:
                    print(
                        f"    → loginRequired (이번 저장 {review_count}건). "
                        "브라우저에서 로그인하면 같은 상품을 다시 시도합니다."
                    )
                    if save_to_db and review_count > 0:
                        db.delete_reviews_for_product(product_id)
                    try:
                        new_state = await OliveYoungReviewCrawler.auto_detect_login()
                        with open(LOGIN_STATE_FILE, "w", encoding="utf-8") as f:
                            json.dump(new_state, f, ensure_ascii=False)
                        print(
                            f"    → login_state.json 갱신 "
                            f"(쿠키 {len(new_state.get('cookies', []))}개)"
                        )
                        await OliveYoungReviewCrawler.safe_close_context(
                            review_ctx
                        )
                        rev_crawler = _make_crawler(new_state)
                        review_ctx = await rev_crawler.new_review_context(browser)
                        relogin_count += 1
                    except RuntimeError as e:
                        print(f"    [재로그인 실패] {e}")
                        fail_count += 1
                        idx += 1
                    continue

                if save_to_db:
                    db.set_product_period_extended(product_id, period_ext)

                success_count += 1
                idx += 1
        finally:
            await OliveYoungReviewCrawler.safe_close_context(review_ctx)
            await browser.close()

    elapsed = time.perf_counter() - t0
    print("\n── 요약 ──")
    print(f"  대상 상품 수     : {len(targets)}")
    print(f"  성공 / 실패      : {success_count} / {fail_count}")
    print(f"  재로그인 시도    : {relogin_count}회")
    if save_to_db:
        print(f"  DB 저장 리뷰 행  : {total_review_rows_saved:,} (upsert, 중복 무시)")
    print(f"  총 소요 시간     : {elapsed:.1f}초 ({elapsed / 60:.2f}분)")
    if targets:
        print(
            f"  상품당 평균      : {elapsed / len(targets):.1f}초 (선형 아님, 참고용)\n"
        )


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="리뷰 수집 범위 테스트 (main_pipeline Phase 3 와 동일 필터·크롤 방식)"
    )
    p.add_argument(
        "--goods-no",
        metavar="A000...",
        help="이 goods_no 한 건만 처리 (범위 필터와 함께 사용 가능)",
    )
    p.add_argument(
        "--save",
        action="store_true",
        help="수집한 리뷰를 Supabase에 저장하고 period_extended 갱신",
    )
    p.add_argument(
        "--no-headless",
        action="store_true",
        help="브라우저 창 표시",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="디버그 로그")
    p.add_argument(
        "--no-login",
        action="store_true",
        help="세션 파일이 없을 때 브라우저 없이 비로그인으로 진행",
    )
    p.add_argument(
        "--product-id-min",
        type=int,
        default=None,
        help="DB products.id 이상 (main_pipeline 과 동일)",
    )
    p.add_argument(
        "--product-id-max",
        type=int,
        default=None,
        help="DB products.id 이하 (끝값 포함)",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="필터 후 상위 N개만 처리 (전체 스캔 전에 동작 확인용)",
    )
    return p.parse_args()


def main() -> None:
    args = parse_args()
    setup_logging(args.verbose)
    if (
        args.product_id_min is not None
        and args.product_id_max is not None
        and args.product_id_min > args.product_id_max
    ):
        print("[오류] --product-id-min 이 --product-id-max 보다 큽니다.")
        sys.exit(1)
    asyncio.run(
        run_batch(
            goods_no=args.goods_no,
            headless=not args.no_headless,
            save_to_db=args.save,
            no_login_browser=args.no_login,
            product_id_min=args.product_id_min,
            product_id_max=args.product_id_max,
            limit=args.limit,
        )
    )


if __name__ == "__main__":
    main()

"""올리브영 3단계 파이프라인 크롤러.

데이터 정합성을 보장하기 위해 카테고리 → 상품 → 리뷰 순서로 단계적으로 수집한다.
각 단계가 완료된 후 다음 단계로 넘어가므로, 상품 목록이 중간에 변동되지 않고
리뷰 수집에 실패한 상품만 나중에 재수집할 수 있다.

Usage:
    python main_pipeline.py                     # 전체 파이프라인 (Phase 1~3)
    python main_pipeline.py --phase 1           # Phase 1만: 카테고리 저장
    python main_pipeline.py --phase 2           # Phase 2만: 상품 목록 수집
    python main_pipeline.py --phase 3           # Phase 3만: 리뷰 수집
    python main_pipeline.py --phase 3 --retry   # Phase 3: 미수집/실패 상품만 재수집
    python main_pipeline.py --reset             # DB 초기화 후 전체 재시작
    python main_pipeline.py --status            # 현재 수집 현황 확인
    python main_pipeline.py --login             # 로그인 세션 사용
    python main_pipeline.py --no-headless       # 브라우저 표시
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path

from scraper.category_crawler import CATEGORIES, OliveYoungCategoryCrawler
from scraper.crawler import OliveYoungReviewCrawler
from scraper.db import SupabaseDB

LOGIN_STATE_FILE = Path("login_state.json")

MAX_PRODUCTS = 10
MAX_REVIEWS = 200
DEFAULT_SORT = "SALE"
DEFAULT_REVIEW_SORT = "BEST"


# ── logging ───────────────────────────────────────────────────────────────────

def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if not verbose:
        logging.getLogger("scraper").setLevel(logging.WARNING)


# ── display helpers ───────────────────────────────────────────────────────────

def _bar(char: str = "=", width: int = 60) -> str:
    return char * width


def _print_status(db: SupabaseDB) -> None:
    """현재 DB 수집 현황을 출력한다."""
    counts = db.get_table_counts()
    print(f"\n{_bar()}")
    print(" 현재 수집 현황")
    print(_bar())
    print(f"  카테고리     : {counts['categories']}개")
    print(f"  상품         : {counts['products']}개")
    print(f"  리뷰         : {counts['reviews']}건")
    print(f"  상품 이미지  : {counts['product_images']}장")
    print(_bar())

    if counts["products"] > 0:
        cats = db.get_all_categories()
        for cat in cats:
            prods = db.get_products_by_category(cat["id"])
            total_reviews = 0
            incomplete = 0
            for p in prods:
                rc = db.product_review_count(p["goods_no"])
                total_reviews += rc
                if rc < MAX_REVIEWS:
                    incomplete += 1
            print(f"  [{cat['name']}] 상품 {len(prods)}개 | 리뷰 {total_reviews}건 | 미완료 {incomplete}개")
        print(_bar())


# ── Phase 1: 카테고리 ────────────────────────────────────────────────────────

def run_phase1(db: SupabaseDB) -> None:
    """Phase 1: 카테고리를 DB에 저장한다."""
    print(f"\n{_bar()}")
    print(" Phase 1: 카테고리 저장")
    print(_bar())

    cat_list = list(CATEGORIES.items())
    for idx, (cat_name, disp_cat_no) in enumerate(cat_list, 1):
        cat_id = db.save_category(cat_name, disp_cat_no)
        print(f"  [{idx}/{len(cat_list)}] {cat_name} (dispCatNo={disp_cat_no}) → id={cat_id}")

    print(f"\n  → {len(cat_list)}개 카테고리 저장 완료")
    print(_bar())


# ── Phase 2: 상품 목록 ───────────────────────────────────────────────────────

async def run_phase2(
    db: SupabaseDB, headless: bool = True
) -> None:
    """Phase 2: 모든 카테고리의 상품 목록을 수집하고 DB에 저장한다."""
    print(f"\n{_bar()}")
    print(" Phase 2: 상품 목록 수집")
    print(_bar())

    categories = db.get_all_categories()
    if not categories:
        print("  [오류] 카테고리가 없습니다. Phase 1을 먼저 실행하세요.")
        return

    cat_crawler = OliveYoungCategoryCrawler(headless=headless)
    total_saved = 0

    for idx, cat in enumerate(categories, 1):
        cat_name = cat["name"]
        cat_id = cat["id"]

        print(f"\n  [{idx}/{len(categories)}] 카테고리: {cat_name}")

        existing = db.get_products_by_category(cat_id)
        if len(existing) >= MAX_PRODUCTS:
            print(f"    → 이미 {len(existing)}개 상품 저장됨 (건너뜀)")
            total_saved += len(existing)
            continue

        try:
            products = await cat_crawler.get_products(
                cat_name, max_products=MAX_PRODUCTS, sort=DEFAULT_SORT
            )
        except Exception as exc:
            print(f"    [오류] 카테고리 크롤링 실패: {exc}")
            continue

        if not products:
            print(f"    [경고] 상품을 찾지 못했습니다")
            continue

        for prod in products:
            db.save_product(cat_id, prod)

        print(f"    → {len(products)}개 상품 저장")
        total_saved += len(products)

    print(f"\n{_bar('-')}")
    print(f"  Phase 2 완료: 총 {total_saved}개 상품 저장")
    print(_bar())


# ── Phase 3: 리뷰 수집 ───────────────────────────────────────────────────────

async def run_phase3(
    db: SupabaseDB,
    headless: bool = True,
    storage_state: dict | None = None,
    retry_only: bool = False,
) -> None:
    """Phase 3: 상품 리뷰를 수집한다.

    retry_only=True이면 리뷰가 목표치(MAX_REVIEWS) 미만인 상품만 재수집한다.
    """
    print(f"\n{_bar()}")
    if retry_only:
        print(" Phase 3: 리뷰 재수집 (미완료 상품)")
    else:
        print(" Phase 3: 리뷰 수집")
    print(_bar())

    if retry_only:
        products = db.get_products_under_target(MAX_REVIEWS)
        if not products:
            print("  → 모든 상품이 목표 리뷰 수에 도달했습니다.")
            return
        print(f"  대상 상품: {len(products)}개 (리뷰 {MAX_REVIEWS}건 미만)\n")
        for p in products:
            current = p.get("current_review_count", 0)
            print(f"    - {p['name'][:40]} ({p['goods_no']}): {current}건")
        print()
    else:
        products = db.get_products_without_reviews()
        if not products:
            all_products = db.get_all_products()
            if not all_products:
                print("  [오류] 상품이 없습니다. Phase 2를 먼저 실행하세요.")
                return
            print("  → 모든 상품에 이미 리뷰가 존재합니다.")
            print("    재수집하려면 --retry 옵션을 사용하세요.")
            return
        print(f"  대상 상품: {len(products)}개\n")

    def _make_crawler(state: dict | None) -> OliveYoungReviewCrawler:
        return OliveYoungReviewCrawler(headless=headless, save_raw=False, storage_state=state)

    rev_crawler = _make_crawler(storage_state)

    total_reviews = 0
    success_count = 0
    fail_count = 0
    relogin_count = 0
    t_start = time.time()

    idx = 0
    while idx < len(products):
        prod = products[idx]
        goods_no = prod["goods_no"]
        product_id = prod["id"]
        name = prod["name"]

        print(f"  [{idx + 1}/{len(products)}] {name[:40]} ({goods_no})")

        if retry_only:
            deleted = db.delete_reviews_for_product(product_id)
            if deleted > 0:
                print(f"    기존 리뷰 {deleted}건 삭제 (재수집)")

        try:
            result = await rev_crawler.crawl(
                prod["url"],
                max_reviews=MAX_REVIEWS,
                review_sort=DEFAULT_REVIEW_SORT,
            )
        except Exception as exc:
            print(f"    [실패] {exc}")
            fail_count += 1
            idx += 1
            continue

        review_count = 0
        if result and result.reviews:
            review_count = db.save_reviews(product_id, result.reviews)

        # 로그인 만료 감지: loginRequired 발동 + 목표 미달
        if result and result.login_required_hit and review_count < MAX_REVIEWS:
            print(f"    → {review_count}건 수집 후 로그인 만료 감지")
            print(f"    ⚠ 재로그인 후 이 상품부터 다시 수집합니다.")
            # 방금 저장한 불완전 리뷰 삭제
            db.delete_reviews_for_product(product_id)
            try:
                storage_state = await OliveYoungReviewCrawler.auto_detect_login()
                with open(LOGIN_STATE_FILE, "w", encoding="utf-8") as f:
                    json.dump(storage_state, f, ensure_ascii=False)
                cookies = len(storage_state.get("cookies", []))
                print(f"    → 로그인 완료 (쿠키 {cookies}개), 이 상품 재시도")
                rev_crawler = _make_crawler(storage_state)
                relogin_count += 1
            except RuntimeError as e:
                print(f"    [재로그인 실패] {e}")
                print(f"    → 건너뛰고 다음 상품으로 진행")
                fail_count += 1
                idx += 1
            continue  # 같은 idx 재시도 (성공 시) 또는 다음으로 (실패 시)

        print(f"    → {review_count}건 수집")
        total_reviews += review_count
        success_count += 1
        idx += 1

    elapsed = time.time() - t_start
    print(f"\n{_bar('-')}")
    print(f"  Phase 3 완료")
    print(f"  성공: {success_count}개 | 실패: {fail_count}개 | 재로그인: {relogin_count}회")
    print(f"  총 리뷰: {total_reviews:,}건")
    print(f"  소요 시간: {elapsed/60:.1f}분")
    print(_bar())


# ── DB 초기화 ─────────────────────────────────────────────────────────────────

def run_reset(db: SupabaseDB) -> None:
    """DB 전체 데이터를 삭제한다."""
    print(f"\n{_bar()}")
    print(" DB 초기화")
    print(_bar())

    counts = db.get_table_counts()
    print(f"  현재 데이터:")
    for table, count in counts.items():
        print(f"    {table}: {count}건")

    total = sum(counts.values())
    if total == 0:
        print(f"\n  이미 비어있습니다.")
        return

    confirm = input(f"\n  총 {total}건 데이터를 모두 삭제합니다. 계속할까요? (yes/no): ").strip().lower()
    if confirm != "yes":
        print("  취소되었습니다.")
        return

    deleted = db.clear_all_data()
    print(f"\n  삭제 완료:")
    for table, count in deleted.items():
        if count > 0:
            print(f"    {table}: {count}건 삭제")
    print(_bar())


# ── 로그인 세션 로드 ──────────────────────────────────────────────────────────

async def load_login_session(login_flag: bool) -> dict | None:
    """로그인 세션을 로드한다."""
    if LOGIN_STATE_FILE.exists():
        with open(LOGIN_STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
        cookies = len(state.get("cookies", []))
        print(f"  → 저장된 로그인 세션 사용 (쿠키 {cookies}개)")
        return state

    if login_flag:
        print("  브라우저에서 올리브영 로그인을 진행합니다...")
        state = await OliveYoungReviewCrawler.manual_login()
        with open(LOGIN_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        print("  → 로그인 완료 (login_state.json 저장됨)")
        return state

    print("  ※ 비로그인 상태입니다. 상품당 ~100건까지만 수집됩니다.")
    print("    200건 수집: 먼저 'python save_login.py' 실행 후 재시도하세요.")
    return None


# ── main flow ─────────────────────────────────────────────────────────────────

async def run(
    phase: int | None = None,
    headless: bool = True,
    login: bool = False,
    reset: bool = False,
    status: bool = False,
    retry: bool = False,
) -> None:
    print(f"\n{_bar()}")
    print(" 올리브영 3단계 파이프라인 크롤러")
    print(_bar())

    print("\nSupabase 연결 확인 중...")
    try:
        db = SupabaseDB()
        print("  → 연결 성공")
    except RuntimeError as exc:
        print(f"\n[오류] {exc}")
        sys.exit(1)

    if status:
        _print_status(db)
        return

    if reset:
        run_reset(db)
        confirm = input("\n초기화 후 바로 크롤링을 시작할까요? (Y/n): ").strip().lower()
        if confirm and confirm not in ("y", "yes", "ㅛ"):
            return
        phase = None  # 전체 파이프라인 실행

    storage_state = None
    needs_login = (phase is None or phase == 3)
    if needs_login:
        storage_state = await load_login_session(login)

    # 실행할 단계 결정
    phases_to_run: list[int] = []
    if phase is not None:
        phases_to_run = [phase]
    else:
        phases_to_run = [1, 2, 3]

    t_total_start = time.time()

    for p in phases_to_run:
        if p == 1:
            run_phase1(db)
        elif p == 2:
            await run_phase2(db, headless=headless)
        elif p == 3:
            await run_phase3(
                db,
                headless=headless,
                storage_state=storage_state,
                retry_only=retry,
            )

    elapsed = time.time() - t_total_start
    print(f"\n{_bar()}")
    print(f" 전체 완료 (소요: {elapsed/60:.1f}분)")
    print(_bar())
    _print_status(db)


# ── entry point ───────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="올리브영 3단계 파이프라인 크롤러",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "단계별 실행:\n"
            "  python main_pipeline.py --phase 1        # 카테고리 저장\n"
            "  python main_pipeline.py --phase 2        # 상품 목록 수집\n"
            "  python main_pipeline.py --phase 3        # 리뷰 수집\n"
            "  python main_pipeline.py --phase 3 --retry  # 미완료 상품만 재수집\n"
            "\n"
            "전체 파이프라인:\n"
            "  python main_pipeline.py --reset          # DB 초기화 후 전체 재시작\n"
            "  python main_pipeline.py                  # Phase 1→2→3 순차 실행\n"
            "\n"
            "모니터링:\n"
            "  python main_pipeline.py --status         # 현재 수집 현황 확인\n"
        ),
    )
    parser.add_argument(
        "--phase",
        type=int,
        choices=[1, 2, 3],
        help="실행할 단계 (1=카테고리, 2=상품, 3=리뷰). 생략하면 전체 실행",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="DB 데이터를 모두 삭제하고 처음부터 시작",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="현재 DB 수집 현황 확인",
    )
    parser.add_argument(
        "--retry",
        action="store_true",
        help="Phase 3에서 리뷰 미완료 상품만 재수집",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="크롤링 전 올리브영 로그인 진행 (200건 이상 수집 시 필요)",
    )
    parser.add_argument(
        "--no-headless",
        action="store_true",
        help="브라우저 창 표시 (디버깅용)",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="디버그 로그 출력",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    setup_logging(args.verbose)

    try:
        asyncio.run(
            run(
                phase=args.phase,
                headless=not args.no_headless,
                login=args.login,
                reset=args.reset,
                status=args.status,
                retry=args.retry,
            )
        )
    except KeyboardInterrupt:
        print("\n\n크롤링이 중단되었습니다.")
        sys.exit(1)


if __name__ == "__main__":
    main()

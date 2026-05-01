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
    python main_pipeline.py --phase3-shard-plan 6  # 6PC 분할용 id%%6 통계만 출력
    python main_pipeline.py --reset             # DB 초기화 후 전체 재시작
    python main_pipeline.py --status            # 현재 수집 현황 확인
    python main_pipeline.py --login             # 저장된 세션이 있어도 다시 로그인해 갱신
    python main_pipeline.py --no-login          # 세션 파일 없을 때 브라우저 없이 비로그인 진행
    python main_pipeline.py --no-headless       # 크롤링용 브라우저 창 표시 (디버깅)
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

from scraper.category_crawler import CATEGORIES, OliveYoungCategoryCrawler
from scraper.crawler import OliveYoungReviewCrawler
from scraper.db import SupabaseDB
from scraper.parser import product_used_period_extension

LOGIN_STATE_FILE = Path("login_state.json")
PHASE2_PROGRESS_FILE = Path("phase2_progress.json")

# 상품 목록: 0이면 카테고리 페이지 스크롤 후 전체 수집
MAX_PRODUCTS_PER_CATEGORY = 0
DEFAULT_SORT = "SALE"

# 리뷰: 최신순 + 작성일 필터 (Phase 3에서 사용)
DEFAULT_REVIEW_SORT = "RECENT"
REVIEW_DATE_START = date(2026, 2, 21)
REVIEW_DATE_END = date(2026, 4, 21)
# 기간 내 건수가 이보다 적으면 REVIEW_DATE_START 이전 리뷰를 채워 최소 이 개수까지 수집 (0이면 기간만)
REVIEW_MIN_COUNT_PER_PRODUCT = 100

# 로그인 만료: cursor 응답 loginRequired 시 브라우저 자동 오픈(auto_detect_login) 후 해당 상품 재수집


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


def print_phase2_progress(db: SupabaseDB) -> None:
    """phase2_progress.json + DB 상품 건수를 출력한다."""
    print(f"\n{_bar()}")
    print(" Phase 2 진행 상황")
    print(_bar())
    if PHASE2_PROGRESS_FILE.exists():
        try:
            data = json.loads(PHASE2_PROGRESS_FILE.read_text(encoding="utf-8"))
            print(json.dumps(data, ensure_ascii=False, indent=2))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"  (파일 읽기 실패: {exc})")
    else:
        print("  phase2_progress.json 없음 (Phase 2를 한 번도 안 돌렸거나 아직 기록 전)")
    counts = db.get_table_counts()
    print(f"\n  DB 요약: products={counts.get('products', 0)}건")
    print(_bar())


def _write_phase2_progress(
    *,
    current: int,
    total: int,
    category_name: str,
    status: str,
    detail: str = "",
    products_in_db: int | None = None,
) -> None:
    """Phase 2 진행 상황을 phase2_progress.json 에 기록 (브라우저 구간에서도 확인 가능)."""
    payload = {
        "phase": 2,
        "current_category_index": current,
        "total_categories": total,
        "category_name": category_name,
        "status": status,
        "detail": detail,
        "products_in_db": products_in_db,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        PHASE2_PROGRESS_FILE.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass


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
                if rc == 0:
                    incomplete += 1
            print(
                f"  [{cat['name']}] 상품 {len(prods)}개 | 리뷰 {total_reviews}건 "
                f"| 리뷰 미수집 상품 {incomplete}개"
            )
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
    db: SupabaseDB,
    headless: bool = True,
    *,
    refetch_products: bool = False,
) -> None:
    """Phase 2: 모든 카테고리의 상품 목록을 수집하고 DB에 저장한다."""
    print(f"\n{_bar()}")
    print(" Phase 2: 상품 목록 수집 (판매순·전체)")
    print(_bar())

    categories = db.get_all_categories()
    if not categories:
        print("  [오류] 카테고리가 없습니다. Phase 1을 먼저 실행하세요.")
        return

    cat_crawler = OliveYoungCategoryCrawler(headless=headless)
    total_saved = 0
    n_cat = len(categories)

    for idx, cat in enumerate(categories, 1):
        cat_name = cat["name"]
        cat_id = cat["id"]

        print(f"\n  [{idx}/{n_cat}] 카테고리: {cat_name}", flush=True)

        existing = db.get_products_by_category(cat_id)
        if existing and not refetch_products:
            print(
                f"    → 이미 {len(existing)}개 상품 저장됨 (--refetch-products 로 재수집 가능)",
                flush=True,
            )
            total_saved += len(existing)
            continue

        counts = db.get_table_counts()
        _write_phase2_progress(
            current=idx,
            total=n_cat,
            category_name=cat_name,
            status="브라우저에서_목록_수집_중",
            detail="이 단계는 수 분~수십 분 걸릴 수 있습니다. 완료 후 DB에 일괄 저장됩니다.",
            products_in_db=counts.get("products"),
        )
        print(
            "    → 올리브영 페이지에서 상품 목록 로딩 중... (끝나기 전에는 DB 건수가 안 늘 수 있음)",
            flush=True,
        )

        try:
            products = await cat_crawler.get_products(
                cat_name,
                max_products=MAX_PRODUCTS_PER_CATEGORY,
                sort=DEFAULT_SORT,
            )
        except Exception as exc:
            print(f"    [오류] 카테고리 크롤링 실패: {exc}", flush=True)
            _write_phase2_progress(
                current=idx,
                total=n_cat,
                category_name=cat_name,
                status="오류",
                detail=str(exc),
                products_in_db=db.get_table_counts().get("products"),
            )
            continue

        if not products:
            print(f"    [경고] 상품을 찾지 못했습니다", flush=True)
            continue

        _write_phase2_progress(
            current=idx,
            total=n_cat,
            category_name=cat_name,
            status="DB_저장_중",
            detail=f"수집 {len(products)}건",
            products_in_db=db.get_table_counts().get("products"),
        )

        for prod in products:
            db.save_product(cat_id, prod)

        counts_after = db.get_table_counts()
        print(f"    → {len(products)}개 상품 저장", flush=True)
        _write_phase2_progress(
            current=idx,
            total=n_cat,
            category_name=cat_name,
            status="카테고리_완료",
            detail=f"이번에 저장 {len(products)}건",
            products_in_db=counts_after.get("products"),
        )
        total_saved += len(products)

    try:
        PHASE2_PROGRESS_FILE.write_text(
            json.dumps(
                {
                    "phase": 2,
                    "status": "완료",
                    "total_categories": n_cat,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "products_in_db": db.get_table_counts().get("products"),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass

    print(f"\n{_bar('-')}")
    print(f"  Phase 2 완료: 처리 합계 {total_saved} (재방문 카테고리 포함)")
    print(_bar())


# ── Phase 3: 리뷰 수집 ───────────────────────────────────────────────────────


def filter_products_by_db_id(
    products: list[dict],
    *,
    id_min: int | None = None,
    id_max: int | None = None,
    id_mod: int | None = None,
    id_remainder: int | None = None,
) -> list[dict]:
    """Supabase products.id (PK) 기준으로 목록을 줄인다. 여러 PC가 나눠 수집할 때 사용."""
    out: list[dict] = []
    for p in products:
        pid = int(p["id"])
        if id_min is not None and pid < id_min:
            continue
        if id_max is not None and pid > id_max:
            continue
        if id_mod is not None:
            rem = id_remainder if id_remainder is not None else 0
            if pid % id_mod != rem:
                continue
        out.append(p)
    return out


def print_phase3_shard_plan(db: SupabaseDB, shard_total: int) -> None:
    """products.id %% shard_total 기준으로 PC별 대략적인 분배(건수·id 범위)를 출력한다."""
    print(f"\n{_bar()}")
    print(f" Phase 3 분할 참고: products.id % {shard_total} == remainder")
    print(_bar())
    if shard_total < 2:
        print("  shard_total 은 2 이상이어야 합니다.")
        return
    products = db.get_all_products()
    if not products:
        print("  상품이 없습니다.")
        return
    print(f"  전체 상품: {len(products)}개 (DB id 기준)\n")
    print(
        f"  {'remainder':>9}  {'건수':>6}  {'id_min':>8}  {'id_max':>8}  예시 goods_no"
    )
    print(f"  {'-'*9}  {'-'*6}  {'-'*8}  {'-'*8}  {'-'*20}")
    for r in range(shard_total):
        subset = [p for p in products if int(p["id"]) % shard_total == r]
        if not subset:
            print(f"  {r:>9}  {0:>6}  {'-':>8}  {'-':>8}  -")
            continue
        ids = [int(p["id"]) for p in subset]
        ex = subset[0].get("goods_no", "")
        print(
            f"  {r:>9}  {len(subset):>6}  {min(ids):>8}  {max(ids):>8}  {ex}"
        )
    print(
        f"\n  실행 예 (이 PC가 remainder=0 담당):\n"
        f"    python main_pipeline.py --phase 3 --product-id-mod {shard_total} "
        f"--product-id-remainder 0\n"
    )
    print(_bar())


async def run_phase3(
    db: SupabaseDB,
    headless: bool = True,
    storage_state: dict | None = None,
    retry_only: bool = False,
    *,
    product_id_min: int | None = None,
    product_id_max: int | None = None,
    product_id_mod: int | None = None,
    product_id_remainder: int | None = None,
) -> None:
    """Phase 3: 상품 리뷰를 수집한다.

    기본: 전체 상품 대상, 최신순 정렬 후 REVIEW_DATE_START~REVIEW_DATE_END 작성분만 저장.
    retry_only=True이면 리뷰가 없는 상품만 재시도 대상으로 본다(기존 동작과 유사).
    product_id_* 로 DB products.id 범위·샤드를 지정하면 해당 상품만 처리한다.
    """
    print(f"\n{_bar()}")
    if retry_only:
        print(" Phase 3: 리뷰 재수집 (미완료 상품)")
    else:
        print(" Phase 3: 리뷰 수집")
    print(_bar())

    if retry_only:
        products = db.get_products_without_reviews()
        if not products:
            print("  → 리뷰가 비어 있는 상품이 없습니다.")
            return
        print(f"  대상 상품: {len(products)}개 (리뷰 미수집)\n")
    else:
        products = db.get_all_products()
        if not products:
            print("  [오류] 상품이 없습니다. Phase 2를 먼저 실행하세요.")
            return
        print(f"  대상 상품: 전체 {len(products)}개 (review_id 기준 중복 저장 방지)\n")

    filter_active = (
        product_id_min is not None
        or product_id_max is not None
        or product_id_mod is not None
    )
    if filter_active:
        before = len(products)
        rem = product_id_remainder if product_id_remainder is not None else 0
        products = filter_products_by_db_id(
            products,
            id_min=product_id_min,
            id_max=product_id_max,
            id_mod=product_id_mod,
            id_remainder=product_id_remainder,
        )
        parts = []
        if product_id_min is not None:
            parts.append(f"id>={product_id_min}")
        if product_id_max is not None:
            parts.append(f"id<={product_id_max}")
        if product_id_mod is not None:
            parts.append(f"id%{product_id_mod}=={rem}")
        print(
            f"  → DB id 필터 [{' & '.join(parts)}]: "
            f"{before}개 → {len(products)}개\n"
        )
        if not products:
            print("  [오류] 필터 후 대상 상품이 없습니다.")
            return

    print(
        "  → 속도: 브라우저 컨텍스트 1개를 재사용합니다 (상품마다 새 컨텍스트 생성 안 함).\n"
    )

    def _make_crawler(state: dict | None) -> OliveYoungReviewCrawler:
        return OliveYoungReviewCrawler(headless=headless, save_raw=False, storage_state=state)

    rev_crawler = _make_crawler(storage_state)

    total_reviews = 0
    success_count = 0
    fail_count = 0
    relogin_count = 0
    t_start = time.time()

    idx = 0
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            **OliveYoungReviewCrawler.chromium_launch_kwargs(headless)
        )
        review_ctx = await rev_crawler.new_review_context(browser)
        try:
            while idx < len(products):
                prod = products[idx]
                goods_no = prod["goods_no"]
                product_id = prod["id"]
                name = prod["name"]

                print(f"  [{idx + 1}/{len(products)}] {name[:40]} ({goods_no})")
                print(
                    f"    수집 기간: {REVIEW_DATE_START} ~ {REVIEW_DATE_END} | "
                    f"정렬: 최신순 | 상품당 최소 {REVIEW_MIN_COUNT_PER_PRODUCT}건 "
                    f"(부족 시 {REVIEW_DATE_START} 이전까지 보강)"
                )

                if retry_only:
                    deleted = db.delete_reviews_for_product(product_id)
                    if deleted > 0:
                        print(f"    기존 리뷰 {deleted}건 삭제 (재수집)")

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

                n_range = len(result.reviews) if result and result.reviews else 0
                print(
                    f"    → 저장 대상 리뷰 {n_range}건 "
                    f"(기간 포함 + 최소 {REVIEW_MIN_COUNT_PER_PRODUCT}건 보강, 저장 전)"
                )

                review_count = 0
                if result and result.reviews:
                    review_count = db.save_reviews(product_id, result.reviews)

                # 로그인 만료: 일부만 저장된 뒤 loginRequired가 나와도 동일하게 브라우저 띄우고 재시도
                if result and result.login_required_hit:
                    print(
                        f"    → loginRequired 감지 (이번 저장 {review_count}건). "
                        "브라우저에서 로그인하면 자동으로 이어집니다."
                    )
                    print("    [주의] 재로그인 후 이 상품부터 다시 수집합니다.")
                    db.delete_reviews_for_product(product_id)
                    try:
                        storage_state = await OliveYoungReviewCrawler.auto_detect_login()
                        with open(LOGIN_STATE_FILE, "w", encoding="utf-8") as f:
                            json.dump(storage_state, f, ensure_ascii=False)
                        cookies = len(storage_state.get("cookies", []))
                        print(f"    → 로그인 완료 (쿠키 {cookies}개), 이 상품 재시도")
                        await OliveYoungReviewCrawler.safe_close_context(
                            review_ctx
                        )
                        rev_crawler = _make_crawler(storage_state)
                        review_ctx = await rev_crawler.new_review_context(browser)
                        relogin_count += 1
                    except RuntimeError as e:
                        print(f"    [재로그인 실패] {e}")
                        print("    → 건너뛰고 다음 상품으로 진행")
                        fail_count += 1
                        idx += 1
                    continue

                period_ext = product_used_period_extension(
                    result.reviews or [],
                    REVIEW_DATE_START,
                    REVIEW_DATE_END,
                    REVIEW_MIN_COUNT_PER_PRODUCT,
                )
                db.set_product_period_extended(product_id, period_ext)
                if period_ext:
                    print(
                        "    → period_extended=True "
                        "(기간 내 건수 부족으로 시작일 이전 리뷰로 하한 보강)"
                    )

                print(f"    → DB 저장 {review_count}건")
                total_reviews += review_count
                success_count += 1
                idx += 1
        finally:
            await OliveYoungReviewCrawler.safe_close_context(review_ctx)
            await browser.close()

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


def run_clear_products(db: SupabaseDB, *, assume_yes: bool = False) -> None:
    """products / reviews / product_images 만 비운다. categories(Phase 1)는 유지."""
    print(f"\n{_bar()}")
    print(" 상품 데이터만 삭제 (카테고리 유지)")
    print(_bar())

    counts = db.get_table_counts()
    print("  삭제 대상(현재):")
    print(f"    product_images: {counts.get('product_images', 0)}건")
    print(f"    reviews       : {counts.get('reviews', 0)}건")
    print(f"    products      : {counts.get('products', 0)}건")
    print(f"    categories    : {counts.get('categories', 0)}건 (유지)")

    n_del = (
        counts.get("products", 0)
        + counts.get("reviews", 0)
        + counts.get("product_images", 0)
    )
    if n_del == 0:
        print("\n  삭제할 상품 관련 행이 없습니다.")
        print(_bar())
        return

    if not assume_yes:
        confirm = input(
            f"\n  위 상품/리뷰/이미지 메타 {n_del}건을 삭제합니다. 계속할까요? (yes/no): "
        ).strip().lower()
        if confirm != "yes":
            print("  취소되었습니다.")
            return

    deleted = db.clear_products_and_related()
    if PHASE2_PROGRESS_FILE.exists():
        try:
            PHASE2_PROGRESS_FILE.unlink()
            print("  phase2_progress.json 삭제됨")
        except OSError:
            pass

    print("\n  삭제 완료:")
    for table, c in deleted.items():
        if c > 0:
            print(f"    {table}: {c}건")
    print("\n  → categories 는 그대로입니다. 이어서 Phase 2만 다시 실행하면 됩니다:")
    print("     python main_pipeline.py --phase 2")
    print(_bar())


# ── 로그인 세션 로드 ──────────────────────────────────────────────────────────

async def load_login_session(
    login_flag: bool,
    *,
    no_login_browser: bool = False,
) -> dict | None:
    """로그인 세션을 로드한다.

    - 파일이 있고 --login 이 아니면 파일을 그대로 사용.
    - --login 이면 브라우저를 띄워 재로그인 후 login_state.json 을 덮어쓴다.
    - 파일이 없으면 기본적으로 브라우저를 띄워 auto_detect_login (재로그인과 동일).
    - --no-login 이면 파일이 없을 때만 브라우저 없이 비로그인(None). --login 과 동시 지정 시 --login 이 우선.
    """
    if LOGIN_STATE_FILE.exists() and not login_flag:
        with open(LOGIN_STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
        cookies = len(state.get("cookies", []))
        print(f"  → 저장된 로그인 세션 사용 (쿠키 {cookies}개)")
        return state

    if (
        not LOGIN_STATE_FILE.exists()
        and no_login_browser
        and not login_flag
    ):
        print("  비로그인으로 진행합니다. (--no-login, 세션 파일 없음)")
        print("    리뷰는 상품당 제한될 수 있습니다. 브라우저 로그인을 쓰려면 --no-login 을 빼세요.")
        return None

    if login_flag and LOGIN_STATE_FILE.exists():
        print("  → --login: 기존 login_state.json 을 덮어쓰고 다시 로그인합니다...")
    elif not LOGIN_STATE_FILE.exists():
        print("  → login_state.json 이 없습니다. 브라우저를 열어 올리브영에 로그인해 주세요...")

    state = await OliveYoungReviewCrawler.auto_detect_login()
    with open(LOGIN_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    cookies = len(state.get("cookies", []))
    print(f"  → 로그인 완료 (login_state.json 저장, 쿠키 {cookies}개)")
    return state


# ── Phase 3: 터미널에서 id 범위 묻기 ───────────────────────────────────────────


def prompt_phase3_product_id_range(
    existing_min: int | None,
    existing_max: int | None,
) -> tuple[int | None, int | None]:
    """CLI에 없는 products.id 최소·최대만 입력으로 받는다 (끝값 포함)."""
    print(f"\n{_bar('-')}")
    print(" Phase 3 대상: DB products.id 범위 (Supabase PK, 최대값 포함)")
    print("  엔터만 치면 그 조건은 적용하지 않습니다.")
    print(_bar("-"))
    vmin = existing_min
    vmax = existing_max
    if vmin is None:
        s = input("  최소 id (이상 >=): ").strip()
        if s:
            try:
                vmin = int(s)
            except ValueError:
                print("[오류] 최소 id는 정수여야 합니다.")
                sys.exit(1)
    if vmax is None:
        s = input("  최대 id (이하 <=): ").strip()
        if s:
            try:
                vmax = int(s)
            except ValueError:
                print("[오류] 최대 id는 정수여야 합니다.")
                sys.exit(1)
    if vmin is not None and vmax is not None and vmin > vmax:
        print("[오류] 최소 id가 최대 id보다 큽니다.")
        sys.exit(1)
    return vmin, vmax


# ── main flow ─────────────────────────────────────────────────────────────────

async def run(
    phase: int | None = None,
    headless: bool = True,
    login: bool = False,
    no_login_browser: bool = False,
    reset: bool = False,
    status: bool = False,
    retry: bool = False,
    refetch_products: bool = False,
    phase2_progress: bool = False,
    clear_products: bool = False,
    yes: bool = False,
    *,
    product_id_min: int | None = None,
    product_id_max: int | None = None,
    product_id_mod: int | None = None,
    product_id_remainder: int | None = None,
    phase3_shard_plan: int | None = None,
    ask_product_id_range: bool = False,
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

    if phase2_progress:
        print_phase2_progress(db)
        return

    if clear_products:
        run_clear_products(db, assume_yes=yes)
        return

    if status:
        _print_status(db)
        return

    if phase3_shard_plan is not None:
        print_phase3_shard_plan(db, phase3_shard_plan)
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
        storage_state = await load_login_session(
            login, no_login_browser=no_login_browser
        )

    # 실행할 단계 결정
    phases_to_run: list[int] = []
    if phase is not None:
        phases_to_run = [phase]
    else:
        phases_to_run = [1, 2, 3]

    if ask_product_id_range and 3 not in phases_to_run:
        print(
            "\n[안내] --ask-product-range 는 Phase 3 실행 시에만 적용됩니다. "
            "이번 명령에는 Phase 3가 없습니다.\n"
        )

    t_total_start = time.time()

    for p in phases_to_run:
        if p == 1:
            run_phase1(db)
        elif p == 2:
            await run_phase2(
                db, headless=headless, refetch_products=refetch_products
            )
        elif p == 3:
            p_min, p_max = product_id_min, product_id_max
            if ask_product_id_range:
                p_min, p_max = prompt_phase3_product_id_range(p_min, p_max)
            await run_phase3(
                db,
                headless=headless,
                storage_state=storage_state,
                retry_only=retry,
                product_id_min=p_min,
                product_id_max=p_max,
                product_id_mod=product_id_mod,
                product_id_remainder=product_id_remainder,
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
            "  python main_pipeline.py --phase3-shard-plan 6  # 6PC 분할용 id%%6 통계\n"
            "  python main_pipeline.py --phase 3 --product-id-mod 6 --product-id-remainder 0\n"
            "  python main_pipeline.py --phase 3 --product-id-min 1 --product-id-max 400\n"
            "  python main_pipeline.py --phase 3 --ask-product-range  # 터미널에서 n~m 입력\n"
            "\n"
            "전체 파이프라인:\n"
            "  python main_pipeline.py --reset          # DB 초기화 후 전체 재시작\n"
            "  python main_pipeline.py                  # Phase 1→2→3 순차 실행\n"
            "\n"
            "모니터링:\n"
            "  python main_pipeline.py --status              # 현재 수집 현황 (상품 많으면 느림)\n"
            "  python main_pipeline.py --phase2-progress     # Phase 2만: 진행 json + DB 건수\n"
            "\n"
            "상품만 초기화(카테고리 유지, Phase 2 재실행용):\n"
            "  python main_pipeline.py --clear-products       # 확인 후 products 등 삭제\n"
            "  python main_pipeline.py --clear-products --yes # 확인 없이 삭제\n"
        ),
    )
    parser.add_argument(
        "--clear-products",
        action="store_true",
        help="products·reviews·product_images 만 삭제하고 categories 는 유지",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="--clear-products 시 확인 질문 생략",
    )
    parser.add_argument(
        "--phase2-progress",
        action="store_true",
        help="phase2_progress.json 내용과 products 건수만 빠르게 출력",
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
        help="login_state.json 이 있어도 브라우저로 다시 로그인해 세션 갱신",
    )
    parser.add_argument(
        "--no-login",
        action="store_true",
        help="세션 파일이 없을 때만: 브라우저 없이 비로그인으로 Phase 3 진행",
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
    parser.add_argument(
        "--refetch-products",
        action="store_true",
        help="Phase 2에서 이미 상품이 있는 카테고리도 다시 크롤링한다",
    )
    parser.add_argument(
        "--phase3-shard-plan",
        type=int,
        metavar="N",
        default=None,
        help="DB products.id %% N 기준 분할 통계만 출력하고 종료 (여러 PC 나눌 때 참고)",
    )
    parser.add_argument(
        "--product-id-min",
        type=int,
        default=None,
        help="Phase 3: DB products.id 가 이 값 이상인 상품만 (범위 분할)",
    )
    parser.add_argument(
        "--product-id-max",
        type=int,
        default=None,
        help="Phase 3: DB products.id 가 이 값 이하인 상품만 (끝값 포함)",
    )
    parser.add_argument(
        "--product-id-mod",
        type=int,
        default=None,
        help="Phase 3: id %% mod 로 샤딩 (예: 6대면 mod=6, remainder 0~5)",
    )
    parser.add_argument(
        "--product-id-remainder",
        type=int,
        default=None,
        help="Phase 3: --product-id-mod 와 함께 사용, 0..mod-1 (생략 시 0)",
    )
    parser.add_argument(
        "--ask-product-range",
        action="store_true",
        help="Phase 3 직전에 터미널에서 products.id 최소·최대를 묻습니다 (엔터=제한 없음)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    setup_logging(args.verbose)

    if args.product_id_mod is not None and args.product_id_mod < 1:
        print("[오류] --product-id-mod 는 1 이상이어야 합니다.")
        sys.exit(1)
    if args.product_id_remainder is not None and args.product_id_mod is None:
        print("[오류] --product-id-remainder 는 --product-id-mod 와 함께 쓰세요.")
        sys.exit(1)
    if args.product_id_mod is not None:
        rem = (
            args.product_id_remainder
            if args.product_id_remainder is not None
            else 0
        )
        if not (0 <= rem < args.product_id_mod):
            print(
                f"[오류] --product-id-remainder 는 0 이상 {args.product_id_mod - 1} 이하여야 합니다."
            )
            sys.exit(1)

    try:
        asyncio.run(
            run(
                phase=args.phase,
                headless=not args.no_headless,
                login=args.login,
                no_login_browser=args.no_login,
                reset=args.reset,
                status=args.status,
                retry=args.retry,
                refetch_products=args.refetch_products,
                phase2_progress=args.phase2_progress,
                clear_products=args.clear_products,
                yes=args.yes,
                product_id_min=args.product_id_min,
                product_id_max=args.product_id_max,
                product_id_mod=args.product_id_mod,
                product_id_remainder=args.product_id_remainder,
                phase3_shard_plan=args.phase3_shard_plan,
                ask_product_id_range=args.ask_product_range,
            )
        )
    except KeyboardInterrupt:
        print("\n\n크롤링이 중단되었습니다.")
        sys.exit(1)


if __name__ == "__main__":
    main()

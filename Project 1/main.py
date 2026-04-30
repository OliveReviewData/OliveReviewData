"""올리브영 키워드 기반 리뷰 크롤러 - 대화형 CLI.

Usage:
    python main.py
    python main.py --no-headless
    python main.py -v
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from scraper.search import OliveYoungSearchCrawler, ProductInfo, SEARCH_SORT_OPTIONS
from scraper.crawler import OliveYoungReviewCrawler, REVIEW_SORT_OPTIONS, REVIEW_SORT_LABELS
from scraper.exporter import SessionExporter

# ─── logging ───

def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if not verbose:
        logging.getLogger("scraper").setLevel(logging.WARNING)


# ─── interactive prompts ───

def ask(prompt: str, default: str = "") -> str:
    suffix = f" (기본: {default})" if default else ""
    raw = input(f"\n{prompt}{suffix}: ").strip()
    return raw if raw else default


def ask_choice(prompt: str, options: dict[str, str], default_key: str) -> str:
    print(f"\n{prompt}")
    keys = list(options.keys())
    for i, key in enumerate(keys, 1):
        marker = " ← 기본" if key == default_key else ""
        print(f"  {i}. {key} ({options[key]}){marker}")

    raw = input(f"번호 또는 이름 입력 (기본: {default_key}): ").strip()
    if not raw:
        return options[default_key]

    if raw.isdigit():
        idx = int(raw) - 1
        if 0 <= idx < len(keys):
            return options[keys[idx]]

    for key, value in options.items():
        if raw == key or raw.upper() == value:
            return value

    print(f"  → 인식 불가, 기본값 사용: {default_key}")
    return options[default_key]


def ask_int(prompt: str, default: int) -> int:
    raw = input(f"\n{prompt} (기본: {default}): ").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return max(1, val)
    except ValueError:
        print(f"  → 숫자가 아닙니다, 기본값 사용: {default}")
        return default


def ask_review_count() -> int:
    """리뷰 수집 개수를 입력받는다. 숫자 또는 '최대'를 받는다. 0 = 제한없음."""
    print("\n상품당 리뷰를 최대 몇 개씩 수집할까요?")
    print("  숫자 입력 또는 '최대' 입력 시 전체 수집 (기본: 100)")
    raw = input("  → ").strip()

    if not raw:
        return 100

    if raw in ("최대", "max", "all", "0"):
        print("  → 전체 수집 (제한없음)")
        return 0

    try:
        val = int(raw)
        return max(1, val)
    except ValueError:
        print("  → 인식 불가, 기본값 사용: 100")
        return 100


# ─── display helpers ───

def print_products(products: list[ProductInfo]) -> None:
    print(f"\n{'='*60}")
    print(f" 검색 결과: {len(products)}개 상품")
    print(f"{'='*60}")
    for i, p in enumerate(products, 1):
        review_info = f" | 리뷰 {p.review_count}" if p.review_count else ""
        brand_info = f" [{p.brand}]" if p.brand else ""
        price_info = f" | {p.price}" if p.price else ""
        print(f"  {i}. {p.name}{brand_info}{price_info}{review_info}")
        print(f"     goodsNo: {p.goods_no}")
    print(f"{'='*60}")


def print_plan(
    keyword: str,
    search_sort_label: str,
    products: list[ProductInfo],
    max_reviews: int,
    review_sort_label: str,
    logged_in: bool = False,
) -> None:
    print(f"\n{'='*60}")
    print(f" 크롤링 계획")
    print(f"{'='*60}")
    print(f"  키워드      : {keyword}")
    print(f"  검색 정렬   : {search_sort_label}")
    print(f"  리뷰 정렬   : {review_sort_label}")
    review_limit_label = "전체 (제한없음)" if max_reviews == 0 else f"최대 {max_reviews}건"
    print(f"  상품당 리뷰 : {review_limit_label}")
    print(f"  대상 상품   : {len(products)}개")
    login_label = "로그인" if logged_in else "비로그인"
    print(f"  로그인 상태 : {login_label}")
    print(f"{'─'*60}")
    for i, p in enumerate(products, 1):
        print(f"  [{i}] {p.name} ({p.goods_no})")
    print(f"{'─'*60}")
    if max_reviews == 0:
        print(f"  예상 수집량  : 상품별 전체 리뷰 수집")
    elif logged_in:
        total_est = max_reviews * len(products)
        print(f"  예상 수집량  : 최대 ~{total_est}건")
    else:
        total_est = min(max_reviews, 100) * len(products)
        print(f"  예상 수집량  : 최대 ~{total_est}건")
        print(f"  (비로그인 시 상품당 ~100건 제한)")
    print(f"{'='*60}")


def print_progress(idx: int, total: int, goods_no: str, status: str) -> None:
    print(f"  [{idx+1}/{total}] {goods_no} — {status}")


# ─── main flow ───

async def interactive_flow(headless: bool = True) -> None:
    # Step 1: 키워드
    keyword = ask("검색할 키워드를 입력하세요")
    if not keyword:
        print("키워드를 입력해야 합니다.")
        return

    # Step 2: 검색 정렬
    search_sort = ask_choice(
        "검색 결과 정렬 방식을 선택하세요:",
        SEARCH_SORT_OPTIONS,
        default_key="판매순",
    )
    search_sort_label = next(
        (k for k, v in SEARCH_SORT_OPTIONS.items() if v == search_sort),
        search_sort,
    )

    # 검색 실행
    print(f"\n검색 중: '{keyword}' ({search_sort_label})...")
    searcher = OliveYoungSearchCrawler(headless=headless)
    preview_products = await searcher.search(keyword, sort=search_sort, max_products=20)

    if not preview_products:
        print("검색 결과가 없습니다.")
        return

    print_products(preview_products)

    # Step 3: 상품 수 + 제외 번호
    max_products = ask_int("몇 개 상품을 크롤링할까요?", default=3)

    exclude_raw = input("\n제외할 상품 번호가 있으면 입력하세요 (예: 2,5) (없으면 Enter): ").strip()
    exclude_indices: set[int] = set()
    if exclude_raw:
        for part in exclude_raw.replace(" ", "").split(","):
            try:
                idx = int(part)
                if 1 <= idx <= len(preview_products):
                    exclude_indices.add(idx)
            except ValueError:
                continue
        if exclude_indices:
            print(f"  → {sorted(exclude_indices)}번 상품 제외")

    filtered = [p for i, p in enumerate(preview_products, 1) if i not in exclude_indices]
    products = filtered[:max_products]

    # Step 4: 리뷰 수
    max_reviews = ask_review_count()

    need_login = False
    storage_state = None
    if max_reviews == 0 or max_reviews > 100:
        print("\n  비로그인 상태에서는 상품당 ~100건이 한계입니다.")
        print("  100건 이상 수집하려면 올리브영 로그인이 필요합니다.")
        login_answer = input("  로그인하시겠습니까? (Y/n): ").strip().lower()
        if not login_answer or login_answer in ("y", "yes", "ㅛ"):
            need_login = True

    # Step 5: 리뷰 정렬
    review_sort = ask_choice(
        "리뷰 정렬 방식을 선택하세요:",
        REVIEW_SORT_OPTIONS,
        default_key="유용한순",
    )
    review_sort_label = next(
        (k for k, v in REVIEW_SORT_OPTIONS.items() if v == review_sort),
        review_sort,
    )

    # Step 6: 계획 출력 및 확인
    print_plan(
        keyword, search_sort_label, products, max_reviews,
        review_sort_label, logged_in=need_login,
    )

    confirm = input("\n크롤링을 시작할까요? (Y/n): ").strip().lower()
    if confirm and confirm not in ("y", "yes", "ㅛ"):
        print("취소되었습니다.")
        return

    # 로그인 처리
    if need_login:
        from scraper.crawler import OliveYoungReviewCrawler as _Crawler
        storage_state = await _Crawler.manual_login()
        print("  로그인 성공! 크롤링을 시작합니다.\n")
    else:
        print(f"\n크롤링을 시작합니다...\n")

    session_exporter = SessionExporter(keyword=keyword)
    crawler = OliveYoungReviewCrawler(
        headless=headless,
        save_raw=True,
        raw_output_dir=session_exporter.get_raw_dir(),
        storage_state=storage_state,
    )

    urls = [p.url for p in products]
    results = await crawler.crawl_multiple(
        urls=urls,
        max_reviews=max_reviews,
        review_sort=review_sort,
        progress_callback=print_progress,
    )

    # 결과 저장
    summary_products = []
    summary_results = []

    for product, result in zip(products, results):
        if result.reviews:
            paths = session_exporter.export(
                reviews=result.reviews,
                goods_no=result.goods_no,
                product_name=result.product_name,
            )
        summary_products.append({
            "goods_no": product.goods_no,
            "name": product.name,
            "brand": product.brand,
            "total_review_count": product.review_count,
        })
        summary_results.append({
            "review_count": len(result.reviews),
            "login_required_hit": result.login_required_hit,
        })

    summary_path = session_exporter.export_session_summary(
        keyword=keyword,
        search_sort=search_sort_label,
        review_sort=review_sort_label,
        max_reviews=max_reviews,
        products=summary_products,
        results=summary_results,
    )

    # 최종 결과 출력
    total_reviews = sum(len(r.reviews) for r in results)
    print(f"\n{'='*60}")
    print(f" 크롤링 완료!")
    print(f"{'='*60}")
    print(f"  키워드      : {keyword}")
    print(f"  수집 상품   : {len(results)}개")
    print(f"  총 리뷰     : {total_reviews}건")
    print(f"  저장 위치   : {session_exporter.session_dir}")
    print(f"{'─'*60}")
    for product, result in zip(products, results):
        collected = len(result.reviews)
        total_available = product.review_count
        login_warn = " ⚠ 로그인 제한" if result.login_required_hit else ""
        if total_available:
            print(f"  - {product.name}: {collected}건 / 전체 {total_available}{login_warn}")
        else:
            print(f"  - {product.name}: {collected}건{login_warn}")
    print(f"{'─'*60}")
    print(f"  요약 파일   : {summary_path}")
    print(f"{'='*60}")


# ─── entry point ───

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="올리브영 키워드 기반 리뷰 크롤러 (대화형)",
    )
    parser.add_argument(
        "--no-headless",
        action="store_true",
        help="브라우저 창을 표시 (디버깅용)",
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
        asyncio.run(interactive_flow(headless=not args.no_headless))
    except KeyboardInterrupt:
        print("\n\n크롤링이 중단되었습니다.")
        sys.exit(1)


if __name__ == "__main__":
    main()

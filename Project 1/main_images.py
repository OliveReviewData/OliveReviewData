"""올리브영 상품 이미지 수집 전용 스크립트.

DB에 저장된 상품 목록을 읽어 이미지를 수집하고 Supabase Storage에 업로드한다.
main_category.py로 카테고리·리뷰 수집을 먼저 완료한 뒤 실행한다.

Usage:
    python main_images.py                # 이미지 미수집 상품만 처리
    python main_images.py --all          # 전체 상품 재수집
    python main_images.py --no-headless  # 브라우저 창 표시
    python main_images.py -v             # 디버그 로그
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time

from scraper.db import SupabaseDB
from scraper.image_downloader import ProductImageDownloader


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if not verbose:
        logging.getLogger("scraper").setLevel(logging.WARNING)


async def run(headless: bool = True, collect_all: bool = False) -> None:
    print(f"\n{'='*60}")
    print(" 올리브영 상품 이미지 수집기")
    print(f"{'='*60}")

    try:
        db = SupabaseDB()
        print("  Supabase 연결 성공\n")
    except RuntimeError as exc:
        print(f"\n[오류] {exc}")
        sys.exit(1)

    if collect_all:
        products = db.get_all_products()
        print(f"  전체 상품 {len(products)}개 대상 (--all)")
    else:
        products = db.get_products_without_images()
        print(f"  이미지 미수집 상품 {len(products)}개 대상")

    if not products:
        print("\n  수집할 상품이 없습니다.")
        return

    print(f"{'='*60}\n")

    downloader = ProductImageDownloader(headless=headless, db=db)
    total_images = 0
    t_start = time.time()

    for idx, prod in enumerate(products, 1):
        goods_no = prod["goods_no"]
        name = prod["name"]
        url = prod["url"]
        thumbnail_url = prod.get("thumbnail_url", "")
        product_id = prod["id"]

        print(f"  [{idx}/{len(products)}] {name} ({goods_no})")

        try:
            img_records = await downloader.collect(
                goods_no, url, thumbnail_url=thumbnail_url,
            )
            if img_records:
                db.save_product_images(product_id, img_records)
                count = len(img_records)
                total_images += count
                print(f"    → {count}장 수집 완료")
            else:
                print(f"    → 이미지 없음")
        except Exception as exc:
            print(f"    [경고] 실패: {exc}")

    elapsed = time.time() - t_start
    print(f"\n{'='*60}")
    print(f" 이미지 수집 완료")
    print(f"{'='*60}")
    print(f"  처리 상품 : {len(products)}개")
    print(f"  총 이미지 : {total_images}장")
    print(f"  소요 시간 : {elapsed/60:.1f}분")
    print(f"{'='*60}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="올리브영 상품 이미지 수집 (Supabase Storage 업로드)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="이미 이미지가 있는 상품도 다시 수집",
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
        asyncio.run(run(
            headless=not args.no_headless,
            collect_all=args.all,
        ))
    except KeyboardInterrupt:
        print("\n\n이미지 수집이 중단되었습니다.")
        sys.exit(1)


if __name__ == "__main__":
    main()

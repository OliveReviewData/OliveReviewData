"""공유 받은 뒤 한 번 실행: Python·패키지·.env·Playwright Chromium 점검.

  python preflight.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent


def main() -> int:
    if sys.version_info < (3, 10):
        print("[실패] Python 3.10 이상이 필요합니다. 현재:", sys.version)
        return 1

    try:
        import httpx  # noqa: F401
        import supabase  # noqa: F401
        from dotenv import load_dotenv
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        print(f"[실패] 패키지 없음: {e}")
        print("  → 프로젝트 폴더에서: pip install -r requirements.txt")
        return 1

    load_dotenv(_ROOT / ".env")
    load_dotenv(_ROOT / ".env.local", override=True)
    url = os.environ.get("SUPABASE_URL", "").strip()
    key = os.environ.get("SUPABASE_KEY", "").strip()
    if not url or not key:
        print("[실패] .env 에 SUPABASE_URL / SUPABASE_KEY 가 없습니다.")
        print(f"  → {_ROOT / '.env.example'} 를 복사해 .env 로 저장한 뒤 값을 채우세요.")
        return 1

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            browser.close()
    except Exception as e:
        print(f"[실패] Chromium 실행 불가: {e}")
        print("  → python -m playwright install chromium")
        return 1

    print("[OK] 환경 점검 통과 - main_pipeline.py 실행 가능합니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

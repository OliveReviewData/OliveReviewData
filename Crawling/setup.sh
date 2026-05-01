#!/usr/bin/env bash
# macOS / Linux 초기 설정
set -euo pipefail
cd "$(dirname "$0")"

echo "== Python =="
if ! command -v python3 &>/dev/null; then
  echo "python3 가 필요합니다."
  exit 1
fi
python3 --version

echo ""
echo "== venv =="
if [[ ! -d .venv ]]; then
  python3 -m venv .venv
fi
# shellcheck source=/dev/null
source .venv/bin/activate

echo ""
echo "== pip =="
python -m pip install -U pip
pip install -r requirements.txt

echo ""
echo "== Playwright Chromium =="
python -m playwright install chromium

echo ""
echo "== .env =="
if [[ ! -f .env ]]; then
  cp .env.example .env
  echo "  .env.example 을 .env 로 복사했습니다. SUPABASE 값을 채우세요."
else
  echo "  기존 .env 유지"
fi

echo ""
echo "== 점검 =="
python preflight.py

echo ""
echo "완료."

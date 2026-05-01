# 올리브영 크롤러 — Windows 초기 설정 (PowerShell)
# 실행: 프로젝트 폴더에서 우클릭 → "PowerShell에서 열기" 후:
#   Set-ExecutionPolicy -Scope CurrentUser RemoteSigned   # 최초 1회, 회사 정책 허용 시
#   .\setup.ps1

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

Write-Host "== Python 확인 ==" -ForegroundColor Cyan
if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Host "Python이 없습니다. https://www.python.org/downloads/ 에서 3.10+ 설치 후 'Add to PATH' 체크하세요." -ForegroundColor Red
    exit 1
}
python --version

Write-Host "`n== 가상환경 (.venv) ==" -ForegroundColor Cyan
if (-not (Test-Path ".venv")) {
    python -m venv .venv
}
& .\.venv\Scripts\Activate.ps1

Write-Host "`n== pip 패키지 ==" -ForegroundColor Cyan
python -m pip install -U pip
pip install -r requirements.txt

Write-Host "`n== Playwright Chromium ==" -ForegroundColor Cyan
python -m playwright install chromium

Write-Host "`n== .env ==" -ForegroundColor Cyan
if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "  .env.example 을 .env 로 복사했습니다. SUPABASE_URL / SUPABASE_KEY 를 채운 뒤 다시 실행하세요." -ForegroundColor Yellow
} else {
    Write-Host "  기존 .env 유지"
}

Write-Host "`n== 점검 ==" -ForegroundColor Cyan
python preflight.py
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

Write-Host "`n완료. VS Code에서 이 폴더를 열고, Python 인터프리터를 '.venv\\Scripts\\python.exe' 로 지정하세요." -ForegroundColor Green

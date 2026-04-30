# 올리브영 리뷰 크롤러

올리브영(oliveyoung.co.kr) 클렌징 카테고리 상품 리뷰를 자동 수집하고 Supabase DB에 저장하는 Python 크롤러.

Playwright 브라우저 자동화로 리뷰 페이지의 무한스크롤을 제어하고, 내부 cursor API 응답을 네트워크 레벨에서 인터셉트하여 리뷰 원본 데이터를 수집한다.

---

## 설치

```bash
pip install -r requirements.txt
playwright install chromium
```

**.env 파일 설정** (`.env.example` 참고):

```env
SUPABASE_URL=https://xxxx.supabase.co
SUPABASE_KEY=<anon key>
SUPABASE_BUCKET=product-images
# SUPABASE_SERVICE_ROLE_KEY=<service_role key>  # DELETE 권한 필요 시
```

**Supabase 초기 설정** (최초 1회):

1. `schema.sql` 전체를 Supabase SQL Editor에서 실행
2. Storage에 `product-images` 버킷 생성 (Public)

---

## 수집 목표

| 항목 | 규모 |
|------|------|
| 카테고리 | 클렌징 5개 |
| 상품 | 카테고리당 10개 (총 50개) |
| 리뷰 | 상품당 최대 200건 (로그인 필요) |
| 총 예상 리뷰 | ~10,000건 |

---

## 실행 방법

### 메인: 3단계 파이프라인 (Supabase 저장)

데이터 정합성을 위해 **카테고리 → 상품 → 리뷰** 순서로 단계적으로 수집한다.

```bash
# 처음 시작 (DB 초기화 포함)
python main_pipeline.py --reset

# 단계별 실행
python main_pipeline.py --phase 1          # 카테고리 5개 저장
python main_pipeline.py --phase 2          # 상품 목록 50개 수집
python main_pipeline.py --phase 3          # 리뷰 수집 (로그인 세션 자동 감지)

# 리뷰 미완료 상품만 재수집
python main_pipeline.py --phase 3 --retry

# 현재 수집 현황 확인
python main_pipeline.py --status
```

로그인 세션이 없을 경우 상품당 ~100건만 수집되므로, Phase 3 전에:

```bash
python save_login.py   # 브라우저 열림 → 로그인 → 자동 저장 (login_state.json)
```

### 상품 이미지 수집 (OCR 대상)

```bash
python main_images.py          # 이미지 미수집 상품만
python main_images.py --all    # 전체 재수집
```

### 키워드 검색 크롤링 (CSV 로컬 저장)

```bash
python main.py                # 대화형 6단계
python main.py --no-headless  # 브라우저 창 표시
```

---

## 프로젝트 구조

```
Project 2/
├── main_pipeline.py         # 3단계 파이프라인 (카테고리→상품→리뷰, DB 저장)
├── main.py                  # 키워드 크롤러 (CSV 로컬 저장)
├── main_images.py           # 상품 이미지 수집 → Supabase Storage
├── save_login.py            # 올리브영 로그인 세션 저장
│
├── schema.sql               # Supabase PostgreSQL 스키마
├── requirements.txt
├── .env                     # Supabase 키 (Git 제외)
├── .env.example
├── login_state.json         # 로그인 세션 캐시 (Git 제외)
│
├── scraper/
│   ├── category_crawler.py  # 카테고리 페이지 → 상품 목록
│   ├── crawler.py           # 상품 리뷰 페이지 → cursor API 인터셉트
│   ├── parser.py            # API JSON → 정규화 리뷰 dict
│   ├── search.py            # 키워드 검색 → 상품 목록
│   ├── db.py                # Supabase upsert / delete 래퍼
│   ├── image_downloader.py  # 이미지 수집 → Storage 업로드
│   └── exporter.py          # CSV/JSON 로컬 저장
│
└── output/                  # 로컬 크롤링 결과 (main.py 전용)
    └── {키워드}_{타임스탬프}/
        ├── summary.json
        ├── {goodsNo}_상품명.csv
        └── raw/
```

---

## DB 구조

```
categories           → products          → reviews
id, name,               id, category_id,    id, product_id,
disp_cat_no             goods_no, name,     review_id, review_text,
                        brand, price,       star_score, nickname,
                        url,                skin_type, skin_tone,
                        thumbnail_url       like_count, ...

                     → product_images
                        id, product_id,
                        image_url,
                        storage_path (OCR용 공개 URL),
                        image_type (thumbnail|detail)
```

---

## 아키텍처: 네트워크 인터셉트 방식

DOM 파싱이 아닌 **API 응답 직접 수집** 방식을 사용한다.

올리브영 리뷰 페이지는 무한스크롤 시 아래 API를 호출한다:

```
https://m.oliveyoung.co.kr/review/api/v2/reviews/cursor
```

Playwright의 `page.on('response')` 이벤트로 이 응답을 가로채 raw JSON을 수집한다.

```python
async def _on_response(response: Response) -> None:
    if "review" in response.url and "cursor" in response.url:
        body = await response.json()
        raw_responses.append(body)
```

장점: HTML 구조 변경에 영향 받지 않음 / API 원본 데이터이므로 누락 없음 / DOM에 렌더링되지 않는 숨겨진 필드도 수집 가능

---

## 수집 데이터 필드

| 필드 | 출처 | 예시 |
|------|------|------|
| `review_id` | `reviewId` | `57508815` |
| `review_text` | `content` | "좋다는 사람들 많길래..." |
| `star_score` | `reviewScore` | `5` |
| `nickname` | `profileDto.memberNickname` | "오구냥" |
| `review_date` | `createdDateTime` | "2026.04.09" |
| `skin_type` | `profileDto.skinType` → 한글 | "복합성" |
| `skin_tone` | `profileDto.skinTone` → 한글 | "웜톤" |
| `purchase_option` | `goodsDto.optionName` | "" |
| `like_count` | `recommendCount` | `71` |
| `has_photo` | `hasPhoto` | `true` |
| `is_repurchase` | `isRepurchase` | `false` |
| `review_type` | `reviewType` | `"NORMAL"` / `"OFFLINE"` |
| `review_images` | `photoReviewList[].imagePath` | `"https://image.oliveyoung..."` |

피부타입: `A01`=건성, `A02`=중성, `A03`=복합성, `A04`=지성  
피부톤: `B01`=쿨톤, `B02`=웜톤, `B03`=뉴트럴, `B04`=잘 모르겠어요

---

## 제약 사항

- **비로그인 리뷰 제한**: 상품당 약 100건까지 수집 가능 (API가 `loginRequired: true` 반환)
- **RLS/DELETE**: Supabase anon 키는 RLS 정책에 따라 DELETE가 제한될 수 있음. `SUPABASE_SERVICE_ROLE_KEY` 또는 SQL Editor의 `TRUNCATE` 사용
- 올리브영 사이트 업데이트 시 DOM 셀렉터나 API 구조 변경 가능

---

## CLI 옵션 요약

### `main_pipeline.py`

| 옵션 | 설명 |
|------|------|
| `--phase {1,2,3}` | 실행할 단계 (생략 시 전체) |
| `--reset` | DB 전체 초기화 후 실행 |
| `--status` | 수집 현황 확인 |
| `--retry` | Phase 3에서 미완료 상품만 재수집 |
| `--login` | 로그인 세션 신규 발급 |
| `--no-headless` | 브라우저 창 표시 |
| `-v` | 디버그 로그 |

### `main.py`

| 옵션 | 설명 |
|------|------|
| `--no-headless` | 브라우저 창 표시 |
| `-v` | 디버그 로그 |

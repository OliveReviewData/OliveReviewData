# 올리브영 리뷰 크롤러 — DB 가이드

> 올리브영 클렌징 5개 카테고리 × 상품 10개 × 리뷰 200건 수집 프로젝트  
> 수집 데이터는 Supabase(PostgreSQL)에 저장되며, 상품 이미지는 Google OCR 분석용으로 함께 수집됩니다.

---

## 1. Supabase를 선택한 이유

### Firebase 대신 Supabase를 쓴 이유

| 비교 항목 | Supabase | Firebase (Firestore) |
|-----------|----------|----------------------|
| DB 타입 | **PostgreSQL (관계형, SQL)** | NoSQL (문서형) |
| 쿼리 방식 | SQL — `SELECT * FROM reviews WHERE skin_type = '지성'` | 컬렉션 순회, 복합 쿼리 제한적 |
| 팀 대시보드 | 웹 테이블 에디터에서 바로 조회/필터 | Firebase Console (개발자 친화적이지 않음) |
| 무료 티어 | 500MB DB + 1GB Storage | 1GB Firestore + 5GB Storage |
| 이미지 URL 접근 | 공개 HTTPS URL → **Vision API 직접 전달 가능** | Storage URL 동일하게 가능 |

**핵심 이유**: 리뷰 데이터는 카테고리 · 상품 · 리뷰 관계가 명확한 **정형 데이터**입니다.  
SQL로 `피부타입별 평균 별점`, `카테고리별 재구매율` 같은 분석 쿼리를 바로 날릴 수 있어 Supabase가 압도적으로 편리합니다.

### MongoDB 대신 Supabase를 쓴 이유

- MongoDB Atlas 무료 티어는 공유 클러스터로 속도 제한 있음
- 스키마가 고정된 데이터에 문서형 DB를 쓰면 집계 쿼리가 복잡해짐
- Supabase는 별도 서버 없이 팀원 누구나 웹 대시보드에서 바로 접근 가능

---

## 2. Google OCR 연동 방법

### 핵심 구조

상품 상세 이미지를 Supabase Storage에 업로드하고,  
공개 URL을 `product_images.storage_path` 컬럼에 저장합니다.  
이 URL을 Google Cloud Vision API에 그대로 전달하면 OCR 분석이 가능합니다.

```
product_images.storage_path
= "https://hufckgrlckxaajfykbpr.supabase.co/storage/v1/object/public/product-images/products/{goods_no}/detail_0.jpg"
```

### 연결 방법 (Python)

```python
from google.cloud import vision
from supabase import create_client

# 1. Supabase에서 OCR할 이미지 URL 가져오기
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
rows = supabase.table("product_images") \
    .select("storage_path, product_id") \
    .eq("image_type", "detail") \
    .execute().data

# 2. Google Vision API로 OCR 실행
vision_client = vision.ImageAnnotatorClient()

for row in rows:
    image = vision.Image(
        source=vision.ImageSource(image_uri=row["storage_path"])
    )
    response = vision_client.text_detection(image=image)
    texts = response.text_annotations
    if texts:
        print(texts[0].description)  # 추출된 텍스트 (성분표 등)
```

### Vision API 사전 설정

```bash
pip install google-cloud-vision
export GOOGLE_APPLICATION_CREDENTIALS="path/to/service-account.json"
```

> Google Cloud Console → API 및 서비스 → Vision API 활성화 → 서비스 계정 키 발급

---

## 3. 팀원 DB 접근 방법

### 웹 대시보드 (가장 빠름)

아래 링크에서 테이블 데이터를 바로 조회할 수 있습니다.

**[Supabase 대시보드 바로가기](https://supabase.com/dashboard/project/hufckgrlckxaajfykbpr/editor)**

- 로그인 후 프로젝트 `데이터베이스 엔지니어링` 접속
- Table Editor → 테이블 선택 → 필터/정렬 가능
- SQL Editor에서 직접 쿼리 실행 가능

### Python으로 접근

```python
# 1. 설치
pip install supabase python-dotenv

# 2. .env 파일 생성 (프로젝트 루트)
SUPABASE_URL=https://hufckgrlckxaajfykbpr.supabase.co
SUPABASE_KEY=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...  # anon key

# 3. 코드 예시
from dotenv import load_dotenv
from supabase import create_client
import os

load_dotenv()
client = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])

# 카테고리별 리뷰 전체 조회
reviews = client.table("reviews").select("*").execute().data

# 특정 카테고리 상품의 리뷰만 조회
result = client.table("reviews") \
    .select("*, products(name, brand, categories(name))") \
    .execute().data
```

### 유용한 SQL 쿼리 예시

```sql
-- 카테고리별 리뷰 수
SELECT c.name, COUNT(r.id) AS review_count
FROM categories c
JOIN products p ON p.category_id = c.id
JOIN reviews r ON r.product_id = p.id
GROUP BY c.name;

-- 피부타입별 평균 별점
SELECT skin_type, ROUND(AVG(star_score), 2) AS avg_score, COUNT(*) AS count
FROM reviews
GROUP BY skin_type
ORDER BY avg_score DESC;

-- 재구매율 높은 상품 TOP 10
SELECT p.name, p.brand,
       ROUND(AVG(r.is_repurchase::int) * 100, 1) AS repurchase_rate
FROM products p
JOIN reviews r ON r.product_id = p.id
GROUP BY p.id, p.name, p.brand
ORDER BY repurchase_rate DESC
LIMIT 10;
```

---

## 4. DB 구조 (아키텍처)

### 테이블 관계도

```
categories (카테고리)
│   id, name, disp_cat_no
│
└── products (상품)
    │   id, category_id, goods_no, name, brand, price
    │   total_review_count, url, thumbnail_url
    │
    ├── reviews (리뷰)
    │       id, product_id, review_id, review_text, star_score
    │       nickname, review_date, skin_type, skin_tone
    │       purchase_option, like_count, has_photo
    │       is_repurchase, review_type, review_images
    │
    └── product_images (상품 이미지)
            id, product_id, image_url, storage_path
            image_type ('thumbnail' | 'detail')
```

### 수집 규모

| 테이블 | 예상 행 수 |
|--------|-----------|
| categories | 5개 |
| products | 50개 (카테고리 × 10) |
| reviews | ~5,000건 (비로그인) / ~10,000건 (로그인) |
| product_images | 50 ~ 300장 (상품당 썸네일 + 상세 이미지) |

### Storage 구조

```
product-images/           ← Supabase Storage 버킷 (Public)
└── products/
    └── {goods_no}/
        ├── thumbnail_0.jpg   ← 대표 썸네일
        ├── detail_0.jpg      ← 상세 이미지 (OCR 대상)
        ├── detail_1.jpg
        └── ...
```

### 크롤링 파이프라인 (3단계 순차)

데이터 정합성을 위해 단계를 분리하여 순차 실행합니다:

```
Phase 1: 카테고리 저장
    → 5개 클렌징 카테고리 DB 저장

Phase 2: 상품 목록 수집
    → 카테고리별 상품 10개 추출 (Playwright DOM 파싱)
    → DB 저장 (상품 목록 확정)

Phase 3: 리뷰 수집
    → 확정된 상품별 리뷰 200건 수집 (cursor API 인터셉트)
    → DB 저장
    → 실패 시 --retry로 미완료 상품만 재수집 가능
```

실행 명령:

```bash
python main_pipeline.py --reset          # DB 초기화 + 전체 재시작
python main_pipeline.py --status         # 수집 현황 확인
python main_pipeline.py --phase 3 --retry  # 실패 상품만 재수집
```

---

## 5. 환경 설정 (처음 세팅하는 팀원용)

```bash
# 1. 레포 클론 후
pip install -r requirements.txt
playwright install chromium

# 2. .env 파일 생성 (아래 내용 복사 후 키 값 채우기)
SUPABASE_URL=https://hufckgrlckxaajfykbpr.supabase.co
SUPABASE_KEY=<anon key — 팀장에게 문의>
SUPABASE_BUCKET=product-images

# 3. 크롤링 실행
python main_pipeline.py --reset         # DB 초기화 후 전체 수집
python main_pipeline.py --status        # 수집 현황 확인
python main_pipeline.py --phase 3 --retry  # 미완료 상품 재수집
```

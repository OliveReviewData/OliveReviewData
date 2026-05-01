-- ============================================================
-- 올리브영 리뷰 크롤러 - Supabase 스키마
-- Supabase 대시보드 > SQL Editor에서 전체 실행
-- ============================================================

-- 1. 카테고리
CREATE TABLE IF NOT EXISTS categories (
    id          BIGSERIAL PRIMARY KEY,
    name        VARCHAR(200) NOT NULL UNIQUE,
    disp_cat_no VARCHAR(50),
    created_at  TIMESTAMPTZ  DEFAULT NOW()
);

-- 2. 상품
CREATE TABLE IF NOT EXISTS products (
    id                 BIGSERIAL PRIMARY KEY,
    category_id        BIGINT       REFERENCES categories(id) ON DELETE SET NULL,
    goods_no           VARCHAR(50)  NOT NULL UNIQUE,
    name               VARCHAR(200),
    brand              VARCHAR(100),
    price              VARCHAR(50),
    total_review_count VARCHAR(50),
    url                TEXT,
    thumbnail_url      TEXT,
    crawled_at         TIMESTAMPTZ  DEFAULT NOW(),
    period_extended    BOOLEAN      NOT NULL DEFAULT FALSE
);

-- 3. 리뷰
CREATE TABLE IF NOT EXISTS reviews (
    id              BIGSERIAL PRIMARY KEY,
    product_id      BIGINT       REFERENCES products(id) ON DELETE CASCADE,
    review_id       BIGINT       NOT NULL,
    review_text     TEXT,
    star_score      INTEGER,
    nickname        VARCHAR(100),
    review_date     VARCHAR(20),
    skin_type       VARCHAR(20),
    skin_tone       VARCHAR(20),
    purchase_option VARCHAR(200),
    like_count      INTEGER,
    has_photo       BOOLEAN,
    is_repurchase   BOOLEAN,
    review_type     VARCHAR(20),
    review_images   TEXT,
    crawled_at      TIMESTAMPTZ  DEFAULT NOW()
);

-- 4. 상품 이미지 (OCR 대상 포함)
--    image_type: 'thumbnail' | 'detail'
--    storage_path: Supabase Storage 공개 URL
--    Vision API 사용 시: storage_path 값을 image.source.imageUri 로 전달
CREATE TABLE IF NOT EXISTS product_images (
    id           BIGSERIAL PRIMARY KEY,
    product_id   BIGINT      REFERENCES products(id) ON DELETE CASCADE,
    image_url    TEXT        NOT NULL UNIQUE,
    storage_path TEXT,
    image_type   VARCHAR(20) DEFAULT 'thumbnail',
    crawled_at   TIMESTAMPTZ DEFAULT NOW()
);

-- ── 유니크 제약 (복합키) ──────────────────────────────────────
-- review_id는 같은 리뷰가 여러 상품 페이지에 노출될 수 있으므로
-- (review_id, product_id) 복합 UNIQUE로 관리한다.
ALTER TABLE reviews ADD CONSTRAINT reviews_review_id_product_id_key
    UNIQUE (review_id, product_id);

-- ── 인덱스 ──────────────────────────────────────────────────
CREATE INDEX IF NOT EXISTS idx_products_category   ON products(category_id);
CREATE INDEX IF NOT EXISTS idx_products_goods_no   ON products(goods_no);
CREATE INDEX IF NOT EXISTS idx_reviews_product     ON reviews(product_id);
CREATE INDEX IF NOT EXISTS idx_reviews_review_id   ON reviews(review_id);
CREATE INDEX IF NOT EXISTS idx_pimg_product        ON product_images(product_id);

-- ============================================================
-- Supabase Storage 버킷 설정 (대시보드 > Storage에서 수동 생성)
-- ============================================================
-- 1. 버킷 이름: product-images
-- 2. Public 버킷으로 설정 (OCR에서 URL로 접근 가능하도록)
-- 3. 이미지는 products/{goods_no}/{filename} 경로에 저장됨
--
-- Google Cloud Vision OCR 사용 예시:
--   from google.cloud import vision
--   client = vision.ImageAnnotatorClient()
--   image = vision.Image(source=vision.ImageSource(
--       image_uri="<storage_path 값>"  # Supabase Storage 공개 URL
--   ))
--   response = client.text_detection(image=image)

-- ── Row Level Security (로컬 크롤러 + publishable/anon 키) ────────────────
-- 새 프로젝트에서 테이블에 RLS가 켜져 있으면 anon INSERT 가 막혀 Phase 1 이 실패한다.
-- 비공개·로컬 스크립트 전용으로 아래를 실행해 두면 된다.
ALTER TABLE public.categories DISABLE ROW LEVEL SECURITY;
ALTER TABLE public.products DISABLE ROW LEVEL SECURITY;
ALTER TABLE public.reviews DISABLE ROW LEVEL SECURITY;
ALTER TABLE public.product_images DISABLE ROW LEVEL SECURITY;

-- ── 마이그레이션 (기존 DB에 컬럼만 추가할 때) ───────────────────────────
-- 최소 리뷰 수 보강으로 수집 기간(start) 이전 리뷰를 포함한 상품 표시
ALTER TABLE public.products
    ADD COLUMN IF NOT EXISTS period_extended BOOLEAN NOT NULL DEFAULT FALSE;
-- ============================================================

import os
import re
import json
import time
import hashlib
import argparse
import pandas as pd
from collections import defaultdict
from dotenv import load_dotenv
from supabase import create_client
from google import genai
from google.genai import types
from prompt import build_prompt


load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

if not SUPABASE_URL:
    raise ValueError(".env에 SUPABASE_URL이 없습니다.")
if not SUPABASE_KEY:
    raise ValueError(".env에 SUPABASE_KEY가 없습니다.")
if not GEMINI_API_KEY:
    raise ValueError(".env에 GEMINI_API_KEY가 없습니다.")


supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
client = genai.Client(api_key=GEMINI_API_KEY)

MODEL_NAME = "gemini-2.0-flash"

LIMIT_N = 1
MIN_MENTION_COUNT = 4
MAX_NEGATIVE_RATIO = 0.5
BATCH_SIZE = 1

CACHE_DIR = "gemini_cache"
os.makedirs(CACHE_DIR, exist_ok=True)


def fetch_reviews_from_supabase(product_id, limit_n=100):
    response = (
        supabase
        .table("reviews")
        .select("review_id, product_id, review_text, star_score")
        .eq("product_id", product_id)
        .limit(limit_n)
        .execute()
    )

    df = pd.DataFrame(response.data)

    if df.empty:
        return df

    if "review_id" in df.columns and "id" not in df.columns:
        df = df.rename(columns={"review_id": "id"})

    return df


def normalize_text(text):
    if pd.isna(text):
        return ""
    return str(text).strip()


def split_sentences(text):
    text = normalize_text(text)

    if not text:
        return []

    sentences = re.split(r"[.!?\n。！？]+", text)
    return [s.strip() for s in sentences if s.strip()]


def build_chunks_from_reviews(df):
    all_chunks = []

    for _, row in df.iterrows():
        review_id = row.get("id")
        review_text = row.get("review_text")
        star_score = row.get("star_score")

        chunks = split_sentences(review_text)

        for idx, chunk in enumerate(chunks):
            all_chunks.append({
                "review_id": review_id,
                "chunk_index": idx,
                "chunk_text": chunk,
                "star_score": star_score
            })

    return all_chunks


def make_cache_key(batch):
    raw = json.dumps(batch, ensure_ascii=False, sort_keys=True)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def load_cache(key):
    path = os.path.join(CACHE_DIR, f"{key}.json")

    if not os.path.exists(path):
        return None

    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_cache(key, data):
    path = os.path.join(CACHE_DIR, f"{key}.json")

    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def parse_json_safely(text):
    text = text.strip()

    if text.startswith("```json"):
        text = text.replace("```json", "").replace("```", "").strip()
    elif text.startswith("```"):
        text = text.replace("```", "").strip()

    return json.loads(text)


def call_gemini_with_retry(prompt, max_retries=5):
    for attempt in range(max_retries):
        try:
            response = client.models.generate_content(
                model=MODEL_NAME,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.1,
                    max_output_tokens=16384
                )
            )
            return response

        except Exception as e:
            wait_time = 2 ** attempt
            print(f"Gemini 호출 실패, {wait_time}초 후 재시도: {e}")
            time.sleep(wait_time)

    raise RuntimeError("Gemini 호출 최종 실패")


def analyze_batch(batch):
    cache_key = make_cache_key(batch)
    cached = load_cache(cache_key)

    if cached is not None:
        return cached

    input_items = [
        {
            "review_id": b["review_id"],
            "chunk_index": b["chunk_index"],
            "chunk_text": b["chunk_text"],
            "star_score": b["star_score"]
        }
        for b in batch
    ]

    prompt = build_prompt(input_items)
    response = call_gemini_with_retry(prompt)

    data = parse_json_safely(response.text)
    results = data.get("results", [])

    save_cache(cache_key, results)

    time.sleep(0.3)

    return results


def analyze_all(chunks):
    all_results = []

    for i in range(0, len(chunks), BATCH_SIZE):
        batch = chunks[i:i + BATCH_SIZE]

        print(f"Gemini 분석 중: {i + 1} ~ {i + len(batch)} / {len(chunks)}")

        try:
            batch_results = analyze_batch(batch)
            all_results.extend(batch_results)
        except Exception as e:
            print(f"Gemini batch 분석 실패: {e}")

    return all_results


def summarize(results):
    mention_count = defaultdict(int)
    pos_count = defaultdict(int)
    neg_count = defaultdict(int)
    neu_count = defaultdict(int)

    for result in results:
        attributes = result.get("attributes", [])

        for item in attributes:
            attr = normalize_text(item.get("attribute", ""))
            sentiment = item.get("sentiment", "neutral")

            if not attr:
                continue

            if sentiment not in ["positive", "negative", "neutral"]:
                sentiment = "neutral"

            mention_count[attr] += 1

            if sentiment == "positive":
                pos_count[attr] += 1
            elif sentiment == "negative":
                neg_count[attr] += 1
            else:
                neu_count[attr] += 1

    rows = []

    for attr in mention_count.keys():
        m = mention_count[attr]
        p = pos_count[attr]
        n = neg_count[attr]
        u = neu_count[attr]

        positive_ratio = round(p / m, 4) if m else 0
        negative_ratio = round(n / m, 4) if m else 0
        neutral_ratio = round(u / m, 4) if m else 0

        if m < MIN_MENTION_COUNT or negative_ratio >= MAX_NEGATIVE_RATIO:
            importance_score = 0
        else:
            importance_score = (
                m
                * (positive_ratio + 1e-6)
                * (1 - negative_ratio + 1e-6)
            )

        rows.append({
            "attribute": attr,
            "mention_count": m,
            "positive_count": p,
            "negative_count": n,
            "neutral_count": u,
            "positive_ratio": positive_ratio,
            "negative_ratio": negative_ratio,
            "neutral_ratio": neutral_ratio,
            "importance_score": importance_score
        })

    summary_df = pd.DataFrame(rows)

    if summary_df.empty:
        return summary_df

    summary_df = summary_df.sort_values(
        by=["importance_score", "mention_count"],
        ascending=False
    ).reset_index(drop=True)

    return summary_df


def main(product_ids):
    final_rows = []

    for product_id in product_ids:
        print(f"\n===== product_id={product_id} 리뷰 분석 시작 =====")

        df = fetch_reviews_from_supabase(
            product_id=product_id,
            limit_n=LIMIT_N
        )

        if df.empty:
            print("리뷰 없음")
            continue

        chunks = build_chunks_from_reviews(df)

        if not chunks:
            print("분석할 리뷰 문장 없음")
            continue

        results = analyze_all(chunks)
        summary_df = summarize(results)

        if summary_df.empty:
            print("속성 분석 결과 없음")
            continue

        selected_df = summary_df[summary_df["importance_score"] > 0].copy()

        if selected_df.empty:
            print("최종 저장할 키워드 없음")
            continue

        selected_df["product_id"] = product_id
        selected_df = selected_df[["product_id", "attribute"]]
        selected_df = selected_df.rename(columns={"attribute": "keyword"})

        final_rows.append(selected_df)

    if final_rows:
        result_df = pd.concat(final_rows, ignore_index=True)
    else:
        result_df = pd.DataFrame(columns=["product_id", "keyword"])

    output_path = "product_positive_keyword_over4.csv"
    result_df.to_csv(output_path, index=False, encoding="utf-8-sig")

    print(f"\n저장 완료: {output_path}")
    print(result_df.head(20))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--product-ids", nargs="+", type=int, required=True)

    args = parser.parse_args()

    main(args.product_ids)
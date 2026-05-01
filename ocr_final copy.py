import os
import pandas as pd
from datetime import datetime
from google.cloud import vision
from supabase import create_client
from pymongo import MongoClient

# --- [1. 설정 정보] ---
SUPABASE_URL = ""
SUPABASE_KEY =""
MONGO_URI = ""
os.environ['GOOGLE_APPLICATION_CREDENTIALS'] = 'google_key.json'

# 클라이언트 초기화
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
vision_client = vision.ImageAnnotatorClient()
mongo_client = MongoClient(MONGO_URI)
db = mongo_client['oliveyoung_db']
collection = db['ingredients_data']

# detail_0, detail_1 모두 돌려야 하는 특수 상품 목록
special_codes = [
    "A000000205873", "A000000219128", "A000000226141", 
    "A000000232356", "A000000247577", "A000000250613", "A000000250614"
]

def run_half_analysis():
    # 1. 기존 데이터 초기화
    # collection.delete_many({}) 

    # 2. Supabase에서 상품 목록 가져오기
    res = supabase.table('products').select('goods_no').order('goods_no').execute()
    all_codes = [item['goods_no'] for item in res.data][:435] # or [435:]
    print(f"🎯 총 {len(all_codes)}개의 상품(전체 중 절반)을 분석합니다.")

    for idx, code in enumerate(all_codes, 1):
        # 해당 상품이 2개의 이미지를 가지는지 확인
        target_files = ["detail_0.jpg", "detail_1.jpg"] if code in special_codes else ["detail_0.jpg"]
        
        combined_text = ""
        found_any = False
        
        print(f"🚀 [{idx}/{len(all_codes)}] {code} 분석 시작...", end=" ", flush=True)

        for file_name in target_files:
            # 이미지에서 확인된 경로들 위주로 구성
            possible_paths = [
                f"merged images/{code}/{file_name}",
                f"products/{code}/{file_name}",
                f"merged_products/merged_products/{code}/{file_name}"
            ]
            
            for path in possible_paths:
                try:
                    img_data = supabase.storage.from_("product-images").download(path)
                    
                    # OCR 실행
                    image = vision.Image(content=img_data)
                    ocr_result = vision_client.text_detection(image=image)
                    text = ocr_result.text_annotations[0].description if ocr_result.text_annotations else ""
                    
                    combined_text += f"\n--- {file_name} ---\n" + text
                    found_any = True
                    break # 파일을 찾았으므로 다음 경로 시도는 중단
                except Exception:
                    continue

        if found_any:
            doc = {
                "product_code": code,
                "raw_text": combined_text.strip(),
                "analyzed_at": datetime.now(),
                "is_multi_image": code in special_codes,
                "project_name": "oliveyoung_half_analysis"
            }
            collection.insert_one(doc)
            print(f"성공! {'(2개 이미지 합침)' if code in special_codes else ''} ✅")
        else:
            print("파일 찾기 실패 ❌")

if __name__ == "__main__":
    run_half_analysis()
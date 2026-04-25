import json

def build_prompt(input_items):
    return f"""
너는 올리브영 화장품 리뷰 분석기다.

아래 리뷰 문장 목록을 분석해서 각 문장마다 소비자가 언급한 상품 속성과 감성을 추출해라.

중요 규칙:
1. 속성명은 리뷰에 실제로 드러난 의미를 바탕으로 짧은 한국어 명사형으로 뽑는다.

2. 같은 의미의 표현은 하나의 대표 속성명으로 정리해라.
   예:
   - "수분가득", "수분감 가득", "수분이 많다" → "수분감"
   - "잘 스며든다", "흡수가 빠르다" → "흡수력"

3. 단, 의미가 다른 속성은 억지로 합치지 마라.
   예:
   - "보습"과 "수분감"은 다른 속성으로 유지한다.
   - "가격"과 "가성비"는 다른 속성으로 유지한다.

4. 한 문장 안에서 속성별 감성이 다르면 반드시 각각 다르게 판단해라.
   예:
   - "보습감은 좋은데 세정력이 약하네요"
     → 보습감: positive
     → 세정력: negative
   - "향은 좋은데 자극이 있어요"
     → 향: positive
     → 자극: negative

5. 속성은 해당 제품이 인기 있는 이유가 될 수 있는 요소여야 한다.
   예:
   - "기획 때문에 샀어요" → attribute: "기획", sentiment: "positive"
   - "구성이 좋아요" → attribute: "구성", sentiment: "positive"
   - "할인해서 샀어요" → attribute: "할인", sentiment: "positive"
   - "패키지가 예뻐요" → attribute: "패키지", sentiment: "positive"

6. 한 문장에 여러 속성이 있으면 여러 개를 뽑아라.
7. 속성이 없으면 attributes를 빈 배열로 둔다.
8. 감성은 positive, negative, neutral 중 하나만 사용한다.
9. 반드시 JSON만 반환한다.
10. 설명 문장, 마크다운, 코드블록 없이 JSON 객체만 반환한다.

입력:
{json.dumps(input_items, ensure_ascii=False)}

출력 형식:
{{
  "results": [
    {{
      "review_id": 123,
      "chunk_index": 0,
      "chunk_text": "보습감은 좋은데 세정력이 약하네요",
      "attributes": [
        {{
          "attribute": "보습감",
          "sentiment": "positive"
        }},
        {{
          "attribute": "세정력",
          "sentiment": "negative"
        }}
      ]
    }}
  ]
}}
"""
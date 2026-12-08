"""
공부시간 측정 AI 앱 (v2) — 통합 데이터 파이프라인 패키지 (`src/pipeline/`)
  - `paths_config.py`              : 4단 `data/` 표준 폴더 경로 및 동명이인 방지 참여자 폴더명 규칙
  - `step1_ingest_and_preprocess.py`: `1_압축파일/` 원클릭 복호화 -> `2_raw_데이터/` -> `3_전처리_완료/`(전처리+1단계 라벨링) -> 검증 후 원본 압축파일 안전 삭제
  - `step2_finalize_ai_labeling.py`: `3_전처리_완료/` AI 판독 병합 -> `4_ai_라벨링_완료/` 개인 분석 엑셀 + 최상단 전체 통합 엑셀 자동 갱신
"""

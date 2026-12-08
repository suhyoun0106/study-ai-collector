"""
Focus Analysis API — 버전 1 머신러닝 앙상블 패키지 (src/ml)

구성 모듈:
  - config.py         : Final / Live 피처 명세, 제외 클래스, 불균형·LightGBM 하이퍼파라미터 집중 관리
  - dataset.py        : 통합 CSV 로드, V1 클래스 필터링, 누수(Leakage) 원천 차단, NaN 보존 전처리
  - imbalance.py      : 완화된 클래스 가중치(방법 1) + OOF 확률 후처리 계수 최적화(방법 2)
  - models.py         : LightGBM (기본 주력) 및 선택적 XGBoost / CatBoost 통합 학습·추론 래퍼
  - evaluate.py       : Macro-F1 중심 검증 리포트, 혼동행렬(PNG + 인터랙티브 HTML), 피처 중요도 산출
  - train_ensemble.py : 5-Fold StratifiedGroupKFold 앙상블 학습 메인 실행기 (기본: Final + LightGBM)
  - predict.py        : 저장된 5-Fold 앙상블 아티팩트 기반 추론 및 Top-3 확률 산출기
"""

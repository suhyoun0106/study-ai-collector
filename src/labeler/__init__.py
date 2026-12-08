"""
공부시간 측정 AI 앱 (v2) — 오프라인 AI 데이터 라벨러 패키지 (src/labeler)

구성 모듈:
  - class_schema.py          : 20종 공식 활동 클래스(본업 11종 + 준비·대기 2종[R1,R2] + 이탈·산만 7종), 가중치(1.0/0.2/0.0), 사유코드 검증
  - rule_labeler.py          : [Step 0~2] 설문 문항 수 무결합 오프라인 게이트 + 유연 의미 앵커 + 물리·도메인·미래수렴 규칙 엔진
  - compact_prompt_packer.py : [Step 3~4] 미확정 구간 초압축(~40토큰/행) AI 프롬프트 팩 생성 및 응답 JSON 병합기
  - label_pipeline.py        : 통합 CLI 파이프라인 (전처리 CSV -> 규칙 판독 -> AI 판독 병합 -> 최종 학습용 CSV 2종 출력)
"""

from .class_schema import (
    ACTIVITY_CLASSES_20,
    ACTIVITY_CLASSES_22,
    CLASS_INFO_MAP,
    UNCERTAIN_REASONS,
    normalize_legacy_class_code,
    validate_label_decision,
)
from .compact_prompt_packer import build_compact_prompt_markdown, load_ai_decisions_file
from .rule_labeler import label_session_rows_by_rules

__all__ = [
    "ACTIVITY_CLASSES_20",
    "ACTIVITY_CLASSES_22",
    "CLASS_INFO_MAP",
    "UNCERTAIN_REASONS",
    "normalize_legacy_class_code",
    "validate_label_decision",
    "label_session_rows_by_rules",
    "build_compact_prompt_markdown",
    "load_ai_decisions_file",
]

"""
공부시간 측정 AI 앱 (v2) — 20종 활동 유형 클래스 및 로버스트 가중치 스키마 (class_schema.py)

기준 문서:
  - docs/03_1_활동유형_클래스.md (본업 공통 7종 + 컴퓨팅 전용 4종 + 작업 준비·처리 대기 2종 + 이탈·산만 7종 = 총 20종 고정)
    * C5(자료 리서치) + C6(문서 정독) -> C6(자료 탐색·문서 정독) 통합
    * C9(AI·작업 처리 대기) -> R2(AI·작업 처리 대기)로 코드 변경 및 [작업 준비·처리 대기(Prep)] 대분류 편입
    * D7(무의미 조작·집중 표류) -> 클래스 완전 삭제
  - docs/03_4_데이터_라벨링.md ('모름' 별도 클래스 생성 금지, sample_weight 1.0 / 0.2 / 0.0, 사유코드 U1~U4)
"""

from __future__ import annotations

# 결정트리 출력 로짓 순서와 1:1 고정되는 공식 20종 클래스 코드 (기존 코드 번호 유지)
ACTIVITY_CLASSES_20: tuple[str, ...] = (
    # 본업 몰입 공통 7종 (C5는 C6에 통합, 구 C9는 R2로 이동)
    "C1",
    "C2",
    "C3",
    "C4",
    "C6",
    "C7",
    "C8",
    # 직군 전용 슬롯 4종 (v1: 컴퓨팅·SW)
    "X1",
    "X2",
    "X3",
    "X4",
    # 작업 준비 · 처리 대기 2종 (Prep)
    "R1",
    "R2",
    # 이탈 · 산만 7종 (D7 완전 삭제)
    "D1",
    "D2",
    "D3",
    "D4",
    "D5",
    "D6",
    "D8",
)

# 하위 호환용 별칭 (기존 import 구문 무중단 지원)
ACTIVITY_CLASSES_22: tuple[str, ...] = ACTIVITY_CLASSES_20

VALID_CLASS_SET: frozenset[str] = frozenset(ACTIVITY_CLASSES_20)

# 구버전 설문 힌트/캐시 코드 자동 마이그레이션 매핑
LEGACY_CLASS_REMAP: dict[str, str] = {
    "C5": "C6",  # 자료 리서치 -> 자료 탐색·문서 정독(C6) 통합
    "C9": "R2",  # AI·작업 처리 대기 -> 작업 준비·처리 대기 대분류(R2) 이동
    "D7": "R1",  # 구 무의미 조작 삭제 폴백
}

# 코드 -> (영문 ID, 한글 명칭, 상위 리포트 그룹)
CLASS_INFO_MAP: dict[str, tuple[str, str, str]] = {
    "C1": ("doc_writing", "문서·원고 연속 작성", "M1"),
    "C2": ("deep_editing", "숙고 작성·퇴고", "M2"),
    "C3": ("slide_visual_making", "발표·시각자료 제작", "M6"),
    "C4": ("ai_collab", "AI 질의·협업", "M1"),
    "C6": ("research_and_reading", "자료 탐색·문서 정독", "M4"),
    "C7": ("lecture_watching", "강의·세미나 수강", "M4"),
    "C8": ("thinking_offline_note", "깊은 사고·짧은 필기(30초~5분)", "M7"),
    "X1": ("continuous_coding", "연속 작성 코딩", "M1"),
    "X2": ("assembly_nav_coding", "조립·수정·AI수락 코딩", "M6"),
    "X3": ("debug_verify", "디버그·실행 검증", "M6"),
    "X4": ("code_review", "코드·AI 산출물 검토", "M4"),
    "R1": ("workspace_prep", "작업 준비·환경 정리", "M6"),
    "R2": ("system_ai_wait", "AI·작업 처리 대기", "M7"),
    "D1": ("personal_chat", "사적 메신저·채팅", "M1"),
    "D2": ("shortform_watch", "숏폼 시청", "M5"),
    "D3": ("casual_browsing", "웹 서핑·커뮤니티·쇼핑", "M5"),
    "D4": ("sns_scrolling", "SNS 피드 탐색", "M5"),
    "D5": ("webtoon", "웹툰 열람", "M5"),
    "D6": ("entertainment_video", "엔터·일반 영상·영화", "M5"),
    "D8": ("idle_away", "멍때림·일시 자리 이탈(30초~5분)", "M7"),
}


def normalize_legacy_class_code(code: str) -> str:
    """구버전 클래스 코드(C5/C9/D7)가 들어오면 현행 20종 공식 코드로 정규화합니다."""
    c = (code or "").strip().upper()
    return LEGACY_CLASS_REMAP.get(c, c)

UNCERTAIN_REASONS: tuple[str, ...] = (
    "",
    "GATE_OFFLINE_5M",
    "U1_USER_FORGOT",
    "U2_LABEL_CONFLICT",
    "U3_BOUNDARY_TIE",
    "U4_NOVEL_PATTERN",
)
VALID_REASON_SET: frozenset[str] = frozenset(UNCERTAIN_REASONS)

# 1위 클래스 확신도(confidence)가 이 기준 이상이면 sample_weight = 1.0 확정, 미만이면 0.2 과도기 완충 부여
CONFIDENCE_CONFIRM_THRESHOLD: float = 0.60


def validate_label_decision(
    activity_class: str,
    sample_weight: float | str,
    uncertain_reason: str = "",
) -> tuple[str, str, str]:
    """
    라벨 판정 결과를 검증·정규화하여 `(activity_class, sample_weight_str, uncertain_reason)`을 반환합니다.
    - `sample_weight`(또는 `confidence` 점수 0~1)가 `CONFIDENCE_CONFIRM_THRESHOLD(0.60)` 이상이면 `'1.0'`으로 확정합니다.
    - 별도 '모름' 클래스 생성을 원천 차단합니다 (항상 20종 공식 코드 중 하나로 유지하되,
      오프라인 게이트나 기억안남은 sample_weight = '0.0'으로 학습 손실에서 완전 제외).
    """
    cls_norm = normalize_legacy_class_code(activity_class)
    try:
        w_val = float(sample_weight)
    except (ValueError, TypeError):
        w_val = 0.2

    if w_val >= CONFIDENCE_CONFIRM_THRESHOLD:
        w_norm = "1.0"
    elif w_val > 0.01:
        w_norm = "0.2"
    else:
        w_norm = "0.0"

    reason_norm = (uncertain_reason or "").strip().upper()
    if reason_norm not in VALID_REASON_SET:
        reason_norm = "U3_BOUNDARY_TIE" if w_norm != "1.0" else ""

    if w_norm == "1.0":
        reason_norm = ""
    elif w_norm == "0.2" and not reason_norm:
        reason_norm = "U3_BOUNDARY_TIE"
    elif w_norm == "0.0" and not reason_norm:
        reason_norm = "U1_USER_FORGOT"

    if cls_norm not in VALID_CLASS_SET:
        # weight=0.0인 미반영 행은 자리표시자로 D8을 사용, 그 외 잘못된 코드는 예외 발생
        if w_norm == "0.0":
            cls_norm = "D8"
        else:
            raise ValueError(
                f"유효하지 않은 활동 유형 코드입니다: {activity_class!r} "
                f"(허용 20종: {', '.join(ACTIVITY_CLASSES_20)})"
            )

    return cls_norm, w_norm, reason_norm

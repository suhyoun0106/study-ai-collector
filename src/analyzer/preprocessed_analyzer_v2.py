#!/usr/bin/env python3
"""
공부시간 측정 AI 앱 (v2) — 결정트리(LightGBM) 투입 전 전처리 데이터 분석기 (preprocessed_analyzer_v2.py)

역할:
  `src/preprocessor/raw_v2_preprocessor.py`를 통해 생성된 가변 행(Segment) 단위 전처리 CSV를
  단일 결정트리(LightGBM)에 학습·투입하기 전에 먼저 점검·분석하기 위한 전용 스크립트입니다.

현재 상태:
  기본 파일 구조 및 CSV 로더·데이터셋 기본 요약 확인 스켈레톤만 배치된 상태이며,
  구체적인 사전 분석 지표·시각화 항목은 추후 논의 후 아래 모듈 함수에 순차 구현합니다.

실행 예시:
  python3 src/analyzer/preprocessed_analyzer_v2.py
  python3 src/analyzer/preprocessed_analyzer_v2.py data/processed/segments_v2_all_sessions.csv
"""

from __future__ import annotations

import argparse
import csv
import os
from collections import Counter
from typing import Any

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DEFAULT_PREPROCESSED_CSV = os.path.join(
    PROJECT_ROOT, "data", "processed", "segments_v2_all_sessions.csv"
)


def load_preprocessed_segments(csv_path: str) -> tuple[list[str], list[dict[str, str]]]:
    """전처리기(raw_v2_preprocessor.py)가 생성한 행(Segment) 단위 CSV를 로드합니다."""
    if not os.path.isfile(csv_path):
        raise FileNotFoundError(
            f"전처리된 CSV 파일을 찾을 수 없습니다: {csv_path}\n"
            "먼저 `python3 src/preprocessor/raw_v2_preprocessor.py`를 실행해 주세요."
        )
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        headers = list(reader.fieldnames or [])
        rows = list(reader)
    return headers, rows


# =====================================================================
# [추후 구현 예정] 결정트리 투입 전 사전 데이터 분석 스테이지 (Hooks)
# =====================================================================

def analyze_stage1_dataset_health(rows: list[dict[str, str]], headers: list[str]) -> dict[str, Any]:
    """
    [Stage 1 — 기본 무결성 및 분포 점검 (기본 확인용)]
    - 총 세션 수, 총 가변 행(Segment) 수, 컬럼 수
    - 앞단 예외 게이트(`gate_long_offline_idle`) 분리 행 수
    - 활성창 그룹(`app_group_tag`) 및 세션 대분류 분포
    """
    sessions = {r.get("session_id", "") for r in rows}
    app_groups = Counter(r.get("app_group_tag", "UNKNOWN") for r in rows)
    gate_cnt = sum(1 for r in rows if r.get("gate_long_offline_idle") == "1")
    hop_cnt = sum(1 for r in rows if r.get("is_window_hopping_segment") == "1")
    non_hop_durs = [
        float(r.get("segment_duration_sec") or 0.0)
        for r in rows
        if r.get("is_window_hopping_segment") != "1"
    ]
    over_30s_cnt = sum(1 for d in non_hop_durs if d > 30.05)
    idle_30_300_cnt = sum(
        1 for r in rows if 30.0 <= float(r.get("total_idle_run_sec") or 0.0) <= 300.0
    )
    q6_cnt = sum(
        1
        for r in rows
        if (r.get("teacher_gap_label") or r.get("q6_gap_label") or "").strip()
    )

    return {
        "total_sessions": len(sessions),
        "total_segments": len(rows),
        "total_columns": len(headers),
        "max_non_hop_dur_sec": round(max(non_hop_durs, default=0.0), 2),
        "over_30s_non_hop_segments": over_30s_cnt,
        "idle_30s_to_5m_segments": idle_30_300_cnt,
        "gate_offline_segments": gate_cnt,
        "window_hopping_segments": hop_cnt,
        "q6_labeled_segments": q6_cnt,
        "app_group_counts": dict(app_groups.most_common()),
    }


def analyze_stage2_feature_quality(rows: list[dict[str, str]], headers: list[str]) -> None:
    """
    [Stage 2 — 추후 논의 후 구현 예정]
    - 결측치(NaN, 특히 첫/끝 구간 prev60·next60 경계), 이상치, 상수 컬럼 점검
    - 피처 간 다중공선성 및 미래 정보 누수(Data Leakage) 여부 검증
    """
    pass


def analyze_stage3_class_separability(rows: list[dict[str, str]], headers: list[str]) -> None:
    """
    [Stage 3 — 추후 논의 후 구현 예정]
    - 22종 활동 유형(activity_class) 및 5대 핵심 충돌 대조군 간 물리 피처 분포 비교
      (예: 고민 C8 vs 멍때림 D8 복귀 첫 3초 타건, 정독 C6 vs 웹툰 D5 되읽기·관성스크롤 등)
    - 결정트리 투입 전 피처 분별력(Separability) 사전 리포트 출력
    """
    pass


def main() -> None:
    parser = argparse.ArgumentParser(
        description="전처리 완료된 가변 행(Segment) 데이터 사전 분석기 (결정트리 투입 전 점검)"
    )
    parser.add_argument(
        "csv_path",
        nargs="?",
        default=DEFAULT_PREPROCESSED_CSV,
        help=f"분석할 전처리 CSV 경로 (기본값: {DEFAULT_PREPROCESSED_CSV})",
    )
    args = parser.parse_args()

    headers, rows = load_preprocessed_segments(args.csv_path)
    summary = analyze_stage1_dataset_health(rows, headers)

    print("=" * 68)
    print("📊 [v2 전처리 데이터 분석기 — 기본 로드 점검 (세부 분석 로직 추후 추가)]")
    print("=" * 68)
    print(f"• 입력 파일       : {args.csv_path}")
    print(f"• 총 세션 수      : {summary['total_sessions']}개")
    print(f"• 총 세그먼트(행) : {summary['total_segments']}행 (일반 행 최대 길이: {summary['max_non_hop_dur_sec']}초, >30초 위반: {summary['over_30s_non_hop_segments']}행)")
    print(f"• 총 컬럼(피처)   : {summary['total_columns']}개")
    print(f"• 중기 무입력 행  : {summary['idle_30s_to_5m_segments']}행 (30초~5분 무입력 추적 대상)")
    print(f"• 앞단 게이트 분리: {summary['gate_offline_segments']}행 (5분+ 무입력 & 부하·오디오 OFF)")
    print(f"• 창 표류(Hopping): {summary['window_hopping_segments']}행 (≤3초 연속 3회+ 창 전환)")
    print(f"• Q6 라벨 매칭 행 : {summary['q6_labeled_segments']}행")
    print(f"• 창 그룹 분포    : {summary['app_group_counts']}")
    print("-" * 68)
    print("※ 결정트리 투입 전 세부 통계·분별력·시각화 분석 기능은 추후 설계 확정 후 Stage 2~3에 구현됩니다.")


if __name__ == "__main__":
    main()

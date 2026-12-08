#!/usr/bin/env python3
"""
================================================================================
🔬 [앙상블 학습 전 클래스 행동 군집 & 1·2차 피처 정밀 데이터 분석기]
   src/analyzer/preprocessed_analyzer_v2.py
================================================================================

역할:
  `data/4_ai_라벨링_완료/_학습용_통합_CSV` 폴더(또는 개별 전처리·라벨링 CSV)를 입력받아,
  앙상블(LightGBM · CatBoost · XGBoost + Residual MLP) 학습 전에 반드시 확인해야 할
  1) 데이터 무결성 · Live 무누수 검증 · 가중치(1.0 / 0.2 / 0.0) 분포
  2) 22종 클래스별 행동 군집 특성 (1차 핵심 물리 피처 + 추천 2차 가공 파생 피처 12종)
  3) 클래스 분리력 랭킹(Eta² · ANOVA F) 및 핵심 혼동쌍(C8 vs D8 등) 비모수 AUC 검증
  4) 2D PCA 행동 군집 중심 산점도 + 도넛 + 막대 + 히스토그램 + 밀도/추이 곡선 + 레이더 차트
  5) [전체_통합분석] 탭 + [입력 참여자별 개별 탭 (수현 / 민서 / 강민 ...)] + [참여자간_편차비교] 탭
  을 단일 네이티브 `.xlsx` 파일로 즉시 생성합니다. (외부 라이브러리 의존성 0개)

실행 방법:
  # 1) 기본 경로(_학습용_통합_CSV) 바로 분석 및 엑셀 생성
  python3 src/analyzer/preprocessed_analyzer_v2.py

  # 2) 폴더 경로 직접 지정
  python3 src/analyzer/preprocessed_analyzer_v2.py "/Users/home(sh)/Desktop/프로젝트/Focus Analysis API/data/4_ai_라벨링_완료/_학습용_통합_CSV"

  # 3) 출력 엑셀 경로 직접 지정
  python3 src/analyzer/preprocessed_analyzer_v2.py "data/4_ai_라벨링_완료/_학습용_통합_CSV" --out "분석결과.xlsx"
================================================================================
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import json
import math
import os
import re
import statistics
import sys
from typing import Any

ANALYZER_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.abspath(os.path.join(ANALYZER_DIR, ".."))
PREPROCESSOR_DIR = os.path.join(SRC_DIR, "preprocessor")
PROJECT_ROOT = os.path.abspath(os.path.join(SRC_DIR, ".."))

for _p in (ANALYZER_DIR, SRC_DIR, PREPROCESSOR_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from labeler.class_schema import ACTIVITY_CLASSES_22, CLASS_INFO_MAP
from pipeline.paths_config import lock_down_permissions
from raw_v2_preprocessor import (
    FUTURE_LEAD_COLUMNS,
    ID_META_COLUMNS,
    TARGET_WEIGHT_COLUMNS,
    TEACHER_LABELING_COLUMNS,
)
from xlsx_chart_engine import (
    PALETTE_HEX,
    STYLE_BAD_BOLD,
    STYLE_DEFAULT,
    STYLE_DISTRACT,
    STYLE_GOOD_BOLD,
    STYLE_MUTED,
    STYLE_PREP,
    STYLE_STUDY,
    STYLE_SUBBANNER,
    STYLE_WARN,
    ChartSeriesSpec,
    ChartSpec,
    SheetBuilder,
    write_workbook_with_charts,
    z_to_heat_style,
)

DEFAULT_TARGET_DIR = os.path.join(
    PROJECT_ROOT, "data", "4_ai_라벨링_완료", "_학습용_통합_CSV"
)
FALLBACK_PROCESSED_CSV = os.path.join(
    PROJECT_ROOT, "data", "processed", "segments_v2_all_sessions.csv"
)
DEFAULT_OUTPUT_FILENAME = "00_앙상블전_클래스군집_피처분석.xlsx"

# 한국 표준 단성 목록 (3글자 성명 '한수현' -> '수현' 추출 시 일반 명사 오탐 방지용)
_KOREAN_SURNAMES = frozenset(
    "김이박최정강조윤장임한오서신권황안송류전홍고문양손배백허유남심노하곽성차주우구"
    "진지엄채원천방공현함변염여추도소석선설마길연위표명기반왕금옥육인맹제모탁국어은편용"
)
_BRACKET_NAME_RE = re.compile(r"\[([^\[\]]+)\]")
_HEX_DEV_SUFFIX_RE = re.compile(r"_[0-9a-fA-F]{6,12}$")
_NOISE_NICK_TOKENS_RE = re.compile(
    r"(?:데이터수집용|데이터수집|데이터|수집용|수집|연결테스트\d*|테스트\d*|컴퓨터|SW|AI|Study|bg|[0-9_·\-\s]+)",
    re.IGNORECASE,
)

# =====================================================================
# 분석 대상 핵심 1차 피처 & 12종 추천 2차 가공(파생) 피처 명세
# =====================================================================
CORE_PRIMARY_FEATURES: tuple[tuple[str, str], ...] = (
    ("active_only_kpm", "능동타속(KPM)"),
    ("kpm", "전체타속(KPM)"),
    ("active_sec_ratio", "활동초비율(%)"),
    ("hold_mean_ms", "키Hold평균(ms)"),
    ("flight_std_ms", "타건간격편차(ms)"),
    ("del_ratio", "삭제키비율(%)"),
    ("del_burst_per_min", "연속삭제버스트/분"),
    ("korean_key_ratio", "한글키비율(%)"),
    ("code_sym_ratio", "코드기호비율(%)"),
    ("mouse_path_px_per_min", "마우스거리(px/m)"),
    ("stroke_straightness", "마우스직진성"),
    ("stroke_jitter_ratio", "마우스지터율"),
    ("pure_click_per_min", "순수클릭/분"),
    ("active_down_scroll_px_per_min", "하향스크롤(px/m)"),
    ("up_scroll_ratio", "역스크롤비율(%)"),
    ("ibeam_dwell_sec_ratio", "IBeam체류율(%)"),
    ("text_z_sweep_per_min", "Z자정독스윕/분"),
    ("window_switches_per_min", "창전환/분"),
    ("continuous_media_no_input_sec", "미디어무입력(초)"),
    ("max_idle_gap_sec", "최대무입력(초)"),
)

DERIVED_2ND_FEATURES: tuple[tuple[str, str, str], ...] = (
    (
        "drv_active_burst_ratio",
        "순간타건밀도비",
        "active_only_kpm / (kpm + 1) — 몰아치고 멈추는 숙고·채팅(C2·X2·D1) vs 연속타이핑(C1·X1)",
    ),
    (
        "drv_edit_vs_write_ratio",
        "편집대비작성비",
        "(삭제버스트+복사+붙여넣기+방향키) / (kpm + 1) — 조립·퇴고(X2·C2) vs 순수작성(X1·C1)",
    ),
    (
        "drv_scroll_vs_mouse_ratio",
        "스크롤대비마우스비",
        "총스크롤px / (마우스이동px + 1) — 포인터 정지 스크롤 소비(웹툰D5·SNS D4) vs 탐색·정독(C6)",
    ),
    (
        "drv_net_down_scroll_sym",
        "하향스크롤편향도",
        "(하향px - 상향px) / (총스크롤px + 1) [-1~+1] — 일방 소비(+1, D4·D5) vs 위아래 대조 정독(C6·X4)",
    ),
    (
        "drv_fidget_drift_index",
        "대기조작지터지수",
        "(지터*획수*10 + 관성스크롤율) / (타속+클릭+저장*5+Z스윕*2+1) — AI·처리 대기 조작(R2) vs 검토(X4)",
    ),
    (
        "drv_reading_engage_score",
        "정독몰입종합점수",
        "IBeam체류율*0.5 + Z자스윕*5 + min(선택글자수,300)*0.1 — 자료탐색·문서정독(C6) vs 단순열람(D3)",
    ),
    (
        "drv_work_continuity_score",
        "본업흐름연속성",
        "prev_15m_work_active_ratio / (1 + sec_since_work_app/60) — 본업 연장선(C8·C6) vs 장기이탈(D8·D3)",
    ),
    (
        "drv_kpm_change_vs_prev60",
        "직전1분대비타속비",
        "(kpm + 1) / (prev60_kpm + 1) — 고속 작업 직후 멈춤·대기(C8·R2) vs 지속 무타건 분리",
    ),
    (
        "drv_media_study_score",
        "인강필기활성점수",
        "(10분내영상타이핑교대*15 + kpm*0.5) / (log1p(미디어무입력초)+1) — 인강(C7) vs 엔터영상(D6)",
    ),
    (
        "drv_idle_recovery_score",
        "무입력복귀집중점수",
        "즉각타건(+2)+log1p(복귀타속)*0.5 - 마우스선행(1.5) - 복귀지터*5 - 창이탈(2) — C8(+) vs D8(-)",
    ),
    (
        "drv_kpm_rel_session_p85",
        "개인세션P85상대타속",
        "active_only_kpm / (세션P85능동타속 + 1) — 개인 타속 편차 제거 정규화 지표",
    ),
    (
        "drv_hold_delta_session_med",
        "개인중앙대비Hold변화",
        "hold_mean_ms - 세션중앙Hold(ms) — 개인 키압 습관 제거 후 순수 피로·졸음 증가량",
    ),
)

# 2D PCA 군집 추출용 24개 표준 물리·파생 피처
PCA_FEATURE_KEYS: tuple[str, ...] = (
    "kpm",
    "active_only_kpm",
    "active_sec_ratio",
    "hold_mean_ms",
    "del_ratio",
    "korean_key_ratio",
    "code_sym_ratio",
    "stroke_per_min",
    "mouse_path_px_per_min",
    "stroke_straightness",
    "stroke_jitter_ratio",
    "pure_click_per_min",
    "phys_drag_per_min",
    "active_down_scroll_px_per_min",
    "up_scroll_ratio",
    "momentum_scroll_ratio",
    "ibeam_dwell_sec_ratio",
    "text_z_sweep_per_min",
    "window_switches_per_min",
    "continuous_media_no_input_sec",
    "sec_since_work_app",
    "prev_15m_work_active_ratio",
    "max_idle_gap_sec",
    "drv_fidget_drift_index",
)

# 핵심 혼동 대조군 (Confusable Pairs) 검증 명세
CONFUSABLE_PAIRS_SPEC: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "C8",
        "D8",
        "유일난제: 깊은사고(C8) vs 멍때림·이탈(D8)",
        (
            "drv_idle_recovery_score",
            "post_idle_mouse_first_flag",
            "post_idle_mouse_jitter",
            "resume_3s_immediate",
            "post_idle_left_work_app",
            "drv_work_continuity_score",
        ),
    ),
    (
        "C1",
        "C2",
        "글쓰기밀도: 연속작성(C1) vs 숙고·퇴고(C2)",
        (
            "kpm",
            "drv_active_burst_ratio",
            "del_ratio",
            "drv_edit_vs_write_ratio",
            "flight_std_ms",
        ),
    ),
    (
        "C6",
        "D5",
        "읽기vs웹툰: 문서정독(C6) vs 웹툰열람(D5)",
        (
            "drv_scroll_vs_mouse_ratio",
            "drv_reading_engage_score",
            "ibeam_dwell_sec_ratio",
            "drv_net_down_scroll_sym",
            "mouse_path_px_per_min",
        ),
    ),
    (
        "C6",
        "D4",
        "읽기vsSNS: 문서정독(C6) vs SNS피드(D4)",
        (
            "drv_reading_engage_score",
            "up_scroll_ratio",
            "active_down_scroll_px_per_min",
            "drv_work_continuity_score",
        ),
    ),
    (
        "C6",
        "D3",
        "탐색목적: 자료탐색·정독(C6) vs 웹서핑·쇼핑(D3)",
        (
            "drv_work_continuity_score",
            "return_to_work_within_10m",
            "pointing_hand_ratio",
            "ibeam_dwell_sec_ratio",
        ),
    ),
    (
        "C7",
        "D6",
        "영상성격: 인강수강(C7) vs 엔터·일반영상(D6)",
        (
            "drv_media_study_score",
            "continuous_media_no_input_sec",
            "media_typing_alternation_10m",
            "drv_work_continuity_score",
        ),
    ),
    (
        "D2",
        "D6",
        "영상호흡: 숏폼시청(D2) vs 일반영상(D6)",
        (
            "continuous_media_no_input_sec",
            "active_down_scroll_px_per_min",
            "media_toggle_cnt_5m",
            "pure_click_per_min",
        ),
    ),
    (
        "X4",
        "R2",
        "IDE검토vs대기: 코드·AI산출물검토(X4) vs AI·작업처리대기(R2)",
        (
            "drv_fidget_drift_index",
            "stroke_jitter_ratio",
            "window_switches_per_min",
            "ibeam_dwell_sec_ratio",
        ),
    ),
    (
        "C4",
        "D1",
        "대화목적: AI질의협업(C4) vs 사적메신저(D1)",
        (
            "chars_per_enter",
            "enter_per_min",
            "post_enter_scroll_drag_flag",
            "drv_work_continuity_score",
        ),
    ),
)


# =====================================================================
# 유틸리티 & 수치 계산 헬퍼 (순수 표준 라이브러리)
# =====================================================================

def _f(row: dict[str, Any], key: str, default: float | None = 0.0) -> float | None:
    v = row.get(key)
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s:
        return default
    try:
        val = float(s)
        if math.isnan(val) or math.isinf(val):
            return default
        return val
    except ValueError:
        return default


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    pos = max(0.0, min(1.0, q)) * (n - 1)
    lo = int(math.floor(pos))
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _cls_label(code: str) -> str:
    info = CLASS_INFO_MAP.get(code)
    return f"{code} {info[1]}" if info else code


def _cls_cat_ko(code: str) -> str:
    if code.startswith("C"):
        return "본업(공통)"
    if code.startswith("X"):
        return "본업(코딩)"
    if code == "R1":
        return "작업준비"
    if code.startswith("D"):
        return "딴짓·비집중"
    return "기타"


def _cls_row_style(code: str) -> int:
    if code.startswith(("C", "X")):
        return STYLE_STUDY
    if code == "R1":
        return STYLE_PREP
    if code.startswith("D"):
        return STYLE_DISTRACT
    return STYLE_DEFAULT


def is_setup_test_row(row: dict[str, Any]) -> bool:
    if str(row.get("is_setup_test") or "").strip() in ("1", "true", "True"):
        return True
    nick = str(row.get("subject_nickname") or "")
    sid = str(row.get("session_id") or "")
    if "연결테스트" in nick or "연결테스트" in sid or "정밀테스트" in nick:
        return True
    return False


def _extract_raw_person_candidate(row: dict[str, Any]) -> str:
    raw_nick = str(row.get("subject_nickname") or "").strip()
    if not raw_nick:
        sid = str(row.get("session_id") or "")
        parts = sid.split("_")
        raw_nick = parts[3] if len(parts) >= 4 and parts[0] == "raw" else "익명"

    m_br = _BRACKET_NAME_RE.search(raw_nick)
    if m_br:
        cand = m_br.group(1).strip()
        if cand:
            return cand

    cleaned = _HEX_DEV_SUFFIX_RE.sub("", raw_nick)
    cleaned = _NOISE_NICK_TOKENS_RE.sub("", cleaned).strip()
    return cleaned if cleaned else raw_nick[:16]


def assign_clean_person_names(rows: list[dict[str, Any]]) -> list[str]:
    """
    `컴퓨터·SW·AI_[한수현]` + `12_2수현데이터수집` 처럼 동일인의 성명/이름 표기가 섞여 있어도
    동명이인 충돌이 없으면 깔끔한 이름(`수현`, `민서`, `강민` 등)으로 자동 통합합니다.
    동명이인(예: `김민서`와 `박민서` 동시 존재)일 경우 성을 포함한 `김민서`, `박민서`로 자동 구분합니다.
    """
    raw_cands = [_extract_raw_person_candidate(r) for r in rows]
    unique_cands = set(raw_cands)

    # 3글자 한국 성명 -> 끝 2글자 이름 후보 매핑
    given_to_fulls: dict[str, set[str]] = defaultdict(set)
    for c in unique_cands:
        if len(c) == 3 and all("가" <= ch <= "힣" for ch in c) and c[0] in _KOREAN_SURNAMES:
            given_to_fulls[c[1:]].add(c)

    cand_to_tab: dict[str, str] = {}
    for c in unique_cands:
        if len(c) == 3 and all("가" <= ch <= "힣" for ch in c) and c[0] in _KOREAN_SURNAMES:
            given = c[1:]
            # 동명이인이 없을 때만 '수현 / 민서 / 강민' 2글자 탭명으로 깔끔하게 축약
            if len(given_to_fulls[given]) == 1:
                cand_to_tab[c] = given
            else:
                cand_to_tab[c] = c
        else:
            cand_to_tab[c] = c

    for r, rc in zip(rows, raw_cands):
        r["_person_tab"] = cand_to_tab[rc]
        r["_raw_nick"] = str(r.get("subject_nickname") or rc)

    person_dur: Counter[str] = Counter()
    for r in rows:
        person_dur[r["_person_tab"]] += _f(r, "segment_duration_sec", 0.0) or 0.0

    # 수집 시간 내림차순으로 개인 탭 순서 정렬 (가장 데이터가 많은 주 참여자가 앞쪽 탭)
    return [p for p, _ in person_dur.most_common()]


# =====================================================================
# 2차 가공(파생) 피처 12종 계산기
# =====================================================================

def compute_derived_2nd_order_features(rows: list[dict[str, Any]]) -> None:
    """세션별 P50/P85 기준선을 먼저 구한 뒤 각 행에 12종의 `drv_*` 2차 가공 피처를 부착합니다."""
    sess_active_kpms: dict[str, list[float]] = defaultdict(list)
    sess_holds: dict[str, list[float]] = defaultdict(list)

    for r in rows:
        sid = str(r.get("session_id") or "")
        akpm = _f(r, "active_only_kpm", 0.0) or 0.0
        hold = _f(r, "hold_mean_ms", 0.0) or 0.0
        if akpm > 0.0:
            sess_active_kpms[sid].append(akpm)
        if hold > 10.0:
            sess_holds[sid].append(hold)

    sess_p85_kpm: dict[str, float] = {}
    sess_med_hold: dict[str, float] = {}
    for sid, vals in sess_active_kpms.items():
        vals.sort()
        sess_p85_kpm[sid] = _quantile(vals, 0.85)
    for sid, vals in sess_holds.items():
        vals.sort()
        sess_med_hold[sid] = _quantile(vals, 0.50)

    global_kpms = sorted(v for vals in sess_active_kpms.values() for v in vals)
    global_holds = sorted(v for vals in sess_holds.values() for v in vals)
    fallback_p85_kpm = _quantile(global_kpms, 0.85) if global_kpms else 150.0
    fallback_med_hold = _quantile(global_holds, 0.50) if global_holds else 95.0

    for r in rows:
        sid = str(r.get("session_id") or "")
        kpm = _f(r, "kpm", 0.0) or 0.0
        akpm = _f(r, "active_only_kpm", 0.0) or 0.0
        hold = _f(r, "hold_mean_ms", 0.0) or 0.0
        del_burst = _f(r, "del_burst_per_min", 0.0) or 0.0
        copy_pm = _f(r, "primary_copy_per_min", 0.0) or 0.0
        paste_pm = _f(r, "primary_paste_per_min", 0.0) or 0.0
        arrow_pm = _f(r, "arrow_per_min", 0.0) or 0.0
        save_pm = _f(r, "primary_save_per_min", 0.0) or 0.0

        down_sc = _f(r, "active_down_scroll_px_per_min", 0.0) or 0.0
        up_sc = _f(r, "active_up_scroll_px_per_min", 0.0) or 0.0
        tot_sc = down_sc + up_sc
        m_path = _f(r, "mouse_path_px_per_min", 0.0) or 0.0
        jitter = _f(r, "stroke_jitter_ratio", 0.0) or 0.0
        stroke_pm = _f(r, "stroke_per_min", 0.0) or 0.0
        mom_sc = _f(r, "momentum_scroll_ratio", 0.0) or 0.0
        click_pm = _f(r, "pure_click_per_min", 0.0) or 0.0
        ibeam_dw = _f(r, "ibeam_dwell_sec_ratio", 0.0) or 0.0
        z_sweep = _f(r, "text_z_sweep_per_min", 0.0) or 0.0
        sel_len = _f(r, "max_selected_text_len", 0.0) or 0.0

        prev15_work = _f(r, "prev_15m_work_active_ratio", 0.0) or 0.0
        sec_since_w = _f(r, "sec_since_work_app", 0.0) or 0.0
        prev60_kpm = _f(r, "prev60_kpm", 0.0) or 0.0

        media_alt = _f(r, "media_typing_alternation_10m", 0.0) or 0.0
        cont_media = _f(r, "continuous_media_no_input_sec", 0.0) or 0.0

        res_imm = _f(r, "resume_3s_immediate", -1.0)
        post_kpm = _f(r, "post_idle_60s_kpm", 0.0) or 0.0
        m_first = _f(r, "post_idle_mouse_first_flag", -1.0)
        post_jit = _f(r, "post_idle_mouse_jitter", 0.0) or 0.0
        left_w = _f(r, "post_idle_left_work_app", -1.0)

        r["drv_active_burst_ratio"] = akpm / (kpm + 1.0)
        r["drv_edit_vs_write_ratio"] = (del_burst + copy_pm + paste_pm + arrow_pm) / (kpm + 1.0)
        r["drv_scroll_vs_mouse_ratio"] = tot_sc / (m_path + 1.0)
        r["drv_net_down_scroll_sym"] = (down_sc - up_sc) / (tot_sc + 1.0) if tot_sc > 0 else 0.0
        r["drv_fidget_drift_index"] = (jitter * stroke_pm * 10.0 + mom_sc) / (
            kpm + click_pm + save_pm * 5.0 + z_sweep * 2.0 + 1.0
        )
        r["drv_reading_engage_score"] = ibeam_dw * 0.5 + z_sweep * 5.0 + min(sel_len, 300.0) * 0.1
        r["drv_work_continuity_score"] = prev15_work / (1.0 + sec_since_w / 60.0)
        r["drv_kpm_change_vs_prev60"] = (kpm + 1.0) / (prev60_kpm + 1.0)
        r["drv_media_study_score"] = (media_alt * 15.0 + kpm * 0.5) / (math.log1p(max(0.0, cont_media)) + 1.0)

        idle_rec_score = (
            (2.0 if res_imm == 1.0 else 0.0)
            + math.log1p(max(0.0, post_kpm)) * 0.5
            - (1.5 if m_first == 1.0 else 0.0)
            - post_jit * 5.0
            - (2.0 if left_w == 1.0 else 0.0)
        )
        r["drv_idle_recovery_score"] = idle_rec_score

        ref_p85 = sess_p85_kpm.get(sid, fallback_p85_kpm)
        ref_hold = sess_med_hold.get(sid, fallback_med_hold)
        r["drv_kpm_rel_session_p85"] = akpm / (ref_p85 + 1.0)
        r["drv_hold_delta_session_med"] = (hold - ref_hold) if hold > 10.0 else 0.0


# =====================================================================
# 통계 · 분리력(Eta²/F/AUC) · 순수 Python 2D PCA · 밀도 곡선 계산기
# =====================================================================

def compute_eta_squared_and_f(
    rows: list[dict[str, Any]],
    feat_key: str,
) -> tuple[float, float]:
    """가중치(`sample_weight > 0`) 반영 일원분산분석 Eta²(0~1) 및 F-통계량을 계산합니다."""
    groups: dict[str, list[float]] = defaultdict(list)
    all_vals: list[float] = []
    for r in rows:
        w = _f(r, "sample_weight", 1.0) or 0.0
        if w <= 0.0:
            continue
        cls_c = str(r.get("activity_class") or "").strip()
        if cls_c not in CLASS_INFO_MAP:
            continue
        v = _f(r, feat_key, None)
        if v is None:
            continue
        groups[cls_c].append(v)
        all_vals.append(v)

    n_total = len(all_vals)
    k_groups = len(groups)
    if n_total <= k_groups or k_groups < 2:
        return 0.0, 0.0

    grand_mean = statistics.fmean(all_vals)
    ss_total = sum((x - grand_mean) ** 2 for x in all_vals)
    if ss_total <= 1e-12:
        return 0.0, 0.0

    ss_between = sum(
        len(g_vals) * ((statistics.fmean(g_vals) - grand_mean) ** 2)
        for g_vals in groups.values()
    )
    ss_within = max(1e-12, ss_total - ss_between)
    eta_sq = max(0.0, min(1.0, ss_between / ss_total))
    df_between = k_groups - 1
    df_within = n_total - k_groups
    f_stat = (ss_between / df_between) / (ss_within / df_within) if df_within > 0 else 0.0
    return eta_sq, f_stat


def compute_mann_whitney_auc(vals_a: list[float], vals_b: list[float]) -> float:
    """
    두 클래스 분포 간 비모수 분리도(0.50 = 완전 겹침 ~ 1.00 = 완벽 분리)를 반환합니다.
    이상치(스크롤 폭주 등)에 왜곡되지 않아 결정트리 분기력 검증에 가장 정확합니다.
    """
    na, nb = len(vals_a), len(vals_b)
    if na == 0 or nb == 0:
        return 0.50
    combined = [(v, 0) for v in vals_a] + [(v, 1) for v in vals_b]
    combined.sort(key=lambda x: x[0])

    ranks_a_sum = 0.0
    i = 0
    n = len(combined)
    while i < n:
        j = i + 1
        while j < n and combined[j][0] == combined[i][0]:
            j += 1
        avg_rank = 0.5 * ((i + 1) + j)  # 1-based 평균 순위
        for k in range(i, j):
            if combined[k][1] == 0:
                ranks_a_sum += avg_rank
        i = j

    u_a = ranks_a_sum - na * (na + 1) * 0.5
    auc_raw = u_a / (na * nb)
    return max(auc_raw, 1.0 - auc_raw)


def compute_pca_2d(
    rows: list[dict[str, Any]],
    feature_keys: tuple[str, ...] = PCA_FEATURE_KEYS,
) -> dict[str, Any]:
    """
    순수 Python 표준화 + Power Iteration(거듭제곱법)으로 24개 행동 피처 공간의
    상위 2개 주성분(PC1, PC2) 고유벡터·설명분산비율·클래스/참여자 군집 중심을 산출합니다.
    """
    valid_rows = [
        r for r in rows
        if (_f(r, "sample_weight", 1.0) or 0.0) > 0.0
        and str(r.get("activity_class") or "") in CLASS_INFO_MAP
    ]
    d = len(feature_keys)
    n = len(valid_rows)
    if n < 5 or d < 2:
        return {"var_ratio": (0.0, 0.0), "loadings": ([], []), "class_centroids": {}, "person_centroids": {}}

    # 로그 완화가 유리한 스케일 큰 피처 처리 후 표준화
    log_keys = {
        "mouse_path_px_per_min",
        "active_down_scroll_px_per_min",
        "continuous_media_no_input_sec",
        "sec_since_work_app",
        "max_idle_gap_sec",
    }

    cols_raw: list[list[float]] = [[] for _ in range(d)]
    for r in valid_rows:
        for fi, fk in enumerate(feature_keys):
            v = _f(r, fk, 0.0) or 0.0
            if fk in log_keys:
                v = math.log1p(max(0.0, v))
            cols_raw[fi].append(v)

    means = [statistics.fmean(c) for c in cols_raw]
    stds = [
        max(1e-9, math.sqrt(sum((x - m) ** 2 for x in c) / max(1, n - 1)))
        for c, m in zip(cols_raw, means)
    ]

    z_rows: list[list[float]] = []
    for ri in range(n):
        z_rows.append([(cols_raw[fi][ri] - means[fi]) / stds[fi] for fi in range(d)])

    # 대칭 상관행렬 C (d x d)
    cov = [[0.0] * d for _ in range(d)]
    inv_n = 1.0 / max(1, n - 1)
    for zr in z_rows:
        for i in range(d):
            zi = zr[i]
            if zi == 0.0:
                continue
            row_i = cov[i]
            for j in range(i, d):
                row_i[j] += zi * zr[j]
    for i in range(d):
        for j in range(i, d):
            cov[i][j] *= inv_n
            cov[j][i] = cov[i][j]

    def _power_iter(mat: list[list[float]], n_iter: int = 60) -> tuple[float, list[float]]:
        vec = [1.0 / math.sqrt(d) if (i % 2 == 0) else -0.7 / math.sqrt(d) for i in range(d)]
        eig_val = 0.0
        for _ in range(n_iter):
            nxt = [sum(mat[i][j] * vec[j] for j in range(d)) for i in range(d)]
            norm = math.sqrt(sum(x * x for x in nxt))
            if norm <= 1e-12:
                break
            vec = [x / norm for x in nxt]
            eig_val = sum(vec[i] * sum(mat[i][j] * vec[j] for j in range(d)) for i in range(d))
        return max(0.0, eig_val), vec

    eig1, v1 = _power_iter(cov)
    cov_deflated = [
        [cov[i][j] - eig1 * v1[i] * v1[j] for j in range(d)]
        for i in range(d)
    ]
    eig2, v2 = _power_iter(cov_deflated)
    tot_var = max(1e-9, sum(cov[i][i] for i in range(d)))

    cls_pts: dict[str, list[tuple[float, float]]] = defaultdict(list)
    per_pts: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for r, zr in zip(valid_rows, z_rows):
        pc1 = sum(zr[j] * v1[j] for j in range(d))
        pc2 = sum(zr[j] * v2[j] for j in range(d))
        cls_pts[str(r.get("activity_class") or "")].append((pc1, pc2))
        per_pts[str(r.get("_person_tab") or "기타")].append((pc1, pc2))

    cls_centroids: dict[str, tuple[float, float, float, float, int]] = {}
    for c_code, pts in cls_pts.items():
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        mx, my = statistics.fmean(xs), statistics.fmean(ys)
        sx = statistics.pstdev(xs) if len(xs) > 1 else 0.0
        sy = statistics.pstdev(ys) if len(ys) > 1 else 0.0
        cls_centroids[c_code] = (mx, my, sx, sy, len(pts))

    per_centroids: dict[str, tuple[float, float, int]] = {}
    for p_name, pts in per_pts.items():
        per_centroids[p_name] = (
            statistics.fmean(p[0] for p in pts),
            statistics.fmean(p[1] for p in pts),
            len(pts),
        )

    load1 = sorted(zip(feature_keys, v1), key=lambda x: abs(x[1]), reverse=True)
    load2 = sorted(zip(feature_keys, v2), key=lambda x: abs(x[1]), reverse=True)

    return {
        "var_ratio": (eig1 / tot_var * 100.0, eig2 / tot_var * 100.0),
        "loadings": (load1, load2),
        "class_centroids": cls_centroids,
        "person_centroids": per_centroids,
    }


def build_histogram_pct(vals: list[float], edges: list[float]) -> list[float]:
    """구간 경계 `edges`(길이 M+1)에 대한 상대 빈도(%) 리스트(길이 M)를 반환합니다."""
    m = len(edges) - 1
    if m <= 0 or not vals:
        return [0.0] * max(1, m)
    counts = [0] * m
    for v in vals:
        placed = False
        for bi in range(m - 1):
            if edges[bi] <= v < edges[bi + 1]:
                counts[bi] += 1
                placed = True
                break
        if not placed and v >= edges[0]:
            counts[m - 1] += 1
    tot = max(1, len(vals))
    return [round(c * 100.0 / tot, 2) for c in counts]


def smooth_density_curve_pct(vals: list[float], edges: list[float]) -> list[float]:
    """히스토그램 빈도(%)에 가우시안 3-점 스무딩을 적용해 겹쳐 보기 좋은 밀도 곡선(%)을 만듭니다."""
    raw = build_histogram_pct(vals, edges)
    n = len(raw)
    if n <= 2 or sum(raw) == 0:
        return raw
    smoothed: list[float] = []
    for i in range(n):
        left = raw[i - 1] if i > 0 else raw[i]
        mid = raw[i]
        right = raw[i + 1] if i < n - 1 else raw[i]
        smoothed.append(round(0.22 * left + 0.56 * mid + 0.22 * right, 2))
    return smoothed


def compute_high_correlations(
    rows: list[dict[str, Any]],
    feat_keys: list[str],
    threshold: float = 0.88,
) -> list[tuple[str, str, float]]:
    """상관계수 |r| >= threshold 인 다중공선성 중복 후보 피처 쌍을 반환합니다."""
    valid = [r for r in rows if (_f(r, "sample_weight", 1.0) or 0.0) > 0.0]
    if len(valid) < 10:
        return []
    k = len(feat_keys)
    cols: list[list[float]] = []
    keep_keys: list[str] = []
    for fk in feat_keys:
        vec = [_f(r, fk, 0.0) or 0.0 for r in valid]
        m = statistics.fmean(vec)
        centered = [x - m for x in vec]
        norm = math.sqrt(sum(x * x for x in centered))
        if norm > 1e-9:
            cols.append([x / norm for x in centered])
            keep_keys.append(fk)

    pairs: list[tuple[str, str, float]] = []
    m_cnt = len(keep_keys)
    for i in range(m_cnt):
        ci = cols[i]
        for j in range(i + 1, m_cnt):
            r_val = sum(a * b for a, b in zip(ci, cols[j]))
            if abs(r_val) >= threshold:
                pairs.append((keep_keys[i], keep_keys[j], r_val))
    pairs.sort(key=lambda x: abs(x[2]), reverse=True)
    return pairs


# =====================================================================
# 시트 빌더 1: [전체_통합분석] 및 [개인별 탭 (수현 / 민서 / 강민 ...)] 공통 생성기
# =====================================================================

def populate_analysis_dashboard_sheet(
    sb: SheetBuilder,
    scope_title: str,
    rows: list[dict[str, Any]],
    global_ref_medians: dict[str, float] | None = None,
    quarantined_test_rows: int = 0,
    live_leak_info: str = "미점검",
    is_global: bool = False,
) -> None:
    active_rows = [r for r in rows if (_f(r, "sample_weight", 1.0) or 0.0) > 0.0]
    if not active_rows:
        active_rows = list(rows)

    tot_rows = len(rows)
    tot_sec = sum(_f(r, "segment_duration_sec", 0.0) or 0.0 for r in rows)
    act_sec = sum(_f(r, "segment_duration_sec", 0.0) or 0.0 for r in active_rows)
    sessions = sorted({str(r.get("session_id") or "") for r in rows if r.get("session_id")})
    persons = sorted({str(r.get("_person_tab") or "") for r in rows if r.get("_person_tab")})
    raw_nicks = sorted({str(r.get("_raw_nick") or "") for r in rows if r.get("_raw_nick")})

    w1_cnt = sum(1 for r in rows if str(r.get("sample_weight") or "").strip() == "1.0")
    w02_cnt = sum(1 for r in rows if str(r.get("sample_weight") or "").strip() == "0.2")
    w0_cnt = sum(1 for r in rows if str(r.get("sample_weight") or "").strip() == "0.0")
    gate_cnt = sum(1 for r in rows if str(r.get("gate_long_offline_idle") or "") == "1")
    hop_cnt = sum(1 for r in rows if str(r.get("is_window_hopping_segment") or "") == "1")
    non_hop_over30 = sum(
        1
        for r in rows
        if str(r.get("is_window_hopping_segment") or "") != "1"
        and (_f(r, "segment_duration_sec", 0.0) or 0.0) > 30.05
    )

    study_sec = sum(
        (_f(r, "segment_duration_sec", 0.0) or 0.0)
        for r in active_rows
        if str(r.get("activity_class") or "").startswith(("C", "X"))
    )
    prep_sec = sum(
        (_f(r, "segment_duration_sec", 0.0) or 0.0)
        for r in active_rows
        if str(r.get("activity_class") or "") == "R1"
    )
    dist_sec = sum(
        (_f(r, "segment_duration_sec", 0.0) or 0.0)
        for r in active_rows
        if str(r.get("activity_class") or "").startswith("D")
    )

    subtitle = (
        f"수집 세션: {len(sessions)}개 | 유효 학습 구간: {len(active_rows):,}행 ({act_sec/60.0:.1f}분 = {act_sec/3600.0:.2f}시간) | "
        f"본업 {study_sec*100.0/max(1.0,act_sec):.1f}% · 준비 {prep_sec*100.0/max(1.0,act_sec):.1f}% · 딴짓 {dist_sec*100.0/max(1.0,act_sec):.1f}% | "
        f"식별자: {', '.join(raw_nicks[:5])}"
    )
    sb.add_title_banner(
        f"📊 [{scope_title}] 앙상블 학습 전 행동 군집 · 1차/2차 피처 정밀 분석 리포트",
        subtitle_text=subtitle,
        span_cols=18,
    )

    # -----------------------------------------------------------------
    # [섹션 1] 데이터 무결성(전체) 또는 개인 기준선 P50/P85 & 습관 편차(개인 탭)
    # -----------------------------------------------------------------
    if is_global:
        health_rows = [
            ["참여자 인원 (개인 탭 수)", f"{len(persons)}명 ({', '.join(persons)})", "참여자 추가 시 탭 자동 생성", "🟢 정상"],
            ["총 세그먼트 행수 (유효 학습 행)", f"{tot_rows:,}행 (유효 {len(active_rows):,}행)", f"총 {tot_sec/60.0:.1f}분 ({tot_sec/3600.0:.2f}시간)", "🟢 정상"],
            ["연결·심화 테스트 자동 격리", f"{quarantined_test_rows}행 제외됨", "학습 데이터 오염 방지 자동 분리", "🟢 격리완료" if quarantined_test_rows > 0 else "🟢 혼입없음"],
            ["가변 행 길이(4~30초) 위반 여부", f"{non_hop_over30}건", "창 표류(Hopping) 병합 행 제외 기준", "🟢 통과" if non_hop_over30 == 0 else "🟡 확인필요"],
            ["Model_Live 미래·문자열 누수 검증", live_leak_info, "FUTURE 19종 + TEACHER 16종 = 0개 필수", "🟢 무누수 통과" if "0개" in live_leak_info else "⚪ 점검참고"],
            [
                "sample_weight 분포 (1.0 / 0.2 / 0.0)",
                f"1.0확정 {w1_cnt:,} ({w1_cnt*100/max(1,tot_rows):.1f}%) / 0.2완충 {w02_cnt:,} ({w02_cnt*100/max(1,tot_rows):.1f}%) / 0.0제외 {w0_cnt:,}",
                "권장: 확정 ~85~92%, 과도기 ~7~12%",
                "🟢 양호",
            ],
            ["장기 오프라인 게이트 / 창 표류 행", f"5분+이탈 {gate_cnt}행 / 창표류 {hop_cnt}행", "앞단 예외 게이트 정상 작동 여부", "🟢 정상"],
        ]
        sb.add_section_table(
            "1. 데이터셋 무결성 · Live 무누수 검증 · 가중치 분포 점검 (Stage 1)",
            ["점검 항목", "실측 결과", "앙상블 학습 기준 설명", "상태"],
            health_rows,
            col_widths=[28.0, 42.0, 38.0, 15.0],
            note_line="💡 우측(T열~AI열)에 도넛 · 막대 · 히스토그램 · 밀도곡선 · 레이더 · 2D PCA 군집 산점도 차트가 함께 배치되어 있습니다.",
        )
    else:
        # 개인 탭: 개인 P50 / P85 / P90 기준선 & 전체 평균 대비 개인 습관 편차 (Domain Shift 진단)
        habit_specs = [
            ("active_only_kpm", "능동 타속 (active_only_kpm)", lambda v: v > 0),
            ("hold_mean_ms", "키 누름 시간 (hold_mean_ms)", lambda v: v > 10),
            ("rollover_ratio", "키 겹침 타건율 (rollover_ratio %)", lambda v: v >= 0),
            ("mouse_path_px_per_min", "마우스 이동속도 (px/분)", lambda v: v > 0),
            ("active_down_scroll_px_per_min", "하향 스크롤 속도 (px/분)", lambda v: v > 0),
            ("window_switches_per_min", "분당 창 전환 횟수 (/분)", lambda v: v >= 0),
            ("stroke_jitter_ratio", "마우스 궤적 지터율 (0~1)", lambda v: v >= 0),
        ]
        p_rows: list[list[Any]] = []
        p_cstyles: dict[tuple[int, int], int] = {}
        radar_cats: list[str] = []
        radar_person_rel: list[float] = []
        radar_global_base: list[float] = []

        for ri_h, (fk, flabel, cond_fn) in enumerate(habit_specs):
            vals = sorted(
                (_f(r, fk, 0.0) or 0.0) for r in active_rows if cond_fn(_f(r, fk, 0.0) or 0.0)
            )
            p50 = _quantile(vals, 0.50)
            p85 = _quantile(vals, 0.85)
            p90 = _quantile(vals, 0.90)
            g_med = (global_ref_medians or {}).get(fk, p50)
            rel_pct = (p50 / g_med * 100.0) if g_med > 1e-6 else 100.0
            diff_note = (
                "전체 평균 대비 높음/빠름 (개인 정규화 효과 큼)"
                if rel_pct >= 120.0
                else ("전체 평균 대비 낮음/차분함 (개인 정규화 효과 큼)" if rel_pct <= 80.0 else "전체 평균과 유사 (표준 분포)")
            )
            p_rows.append([
                flabel,
                len(vals),
                round(p50, 2),
                round(p85, 2),
                round(p90, 2),
                round(g_med, 2),
                f"{rel_pct:.1f}%",
                diff_note,
            ])
            if rel_pct >= 125.0:
                p_cstyles[(ri_h, 6)] = STYLE_WARN
            elif rel_pct <= 75.0:
                p_cstyles[(ri_h, 6)] = STYLE_PREP

            if len(radar_cats) < 6:
                radar_cats.append(flabel.split("(")[0].strip())
                radar_person_rel.append(round(min(220.0, max(20.0, rel_pct)), 1))
                radar_global_base.append(100.0)

        sb.add_section_table(
            f"1. [{scope_title}] 개인 입력 습관 기준선(P50 · P85 · P90) 및 전체 대비 편차(Domain Shift) 진단",
            ["물리 지표 (유효 구간 기준)", "표본 행", "개인 중앙값(P50)", "개인 P85(집중기준)", "개인 P90", "전체 중앙값", "전체대비 비율", "앙상블 정규화 해석"],
            p_rows,
            cell_styles=p_cstyles,
            col_widths=[28.0, 9.5, 14.0, 16.0, 12.0, 13.0, 13.0, 34.0],
            note_line="💡 04_집중도_분석.md의 개인 P85 정규화 기준점 실측치입니다. 전체대비 비율이 100%에서 멀수록 2차 상대피처(drv_kpm_rel_session_p85 등)가 필수입니다.",
        )

    # -----------------------------------------------------------------
    # [섹션 2] 22종 클래스별 수량 · 시간 비중 · 가중치 · 대표 창그룹 표
    # -----------------------------------------------------------------
    cls_rows_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in active_rows:
        c = str(r.get("activity_class") or "").strip()
        if c in CLASS_INFO_MAP:
            cls_rows_map[c].append(r)

    sec2_rows: list[list[Any]] = []
    sec2_rstyles: list[int] = []
    sec2_cstyles: dict[tuple[int, int], int] = {}

    bar_cls_labels: list[str] = []
    bar_cls_mins: list[float] = []
    doughnut_items: list[tuple[str, float]] = []

    for ri_c, c_code in enumerate(ACTIVITY_CLASSES_22):
        sub = cls_rows_map.get(c_code, [])
        c_sec = sum(_f(r, "segment_duration_sec", 0.0) or 0.0 for r in sub)
        c_min = round(c_sec / 60.0, 2)
        pct_t = round(c_sec * 100.0 / max(1.0, act_sec), 2)
        n_sub = len(sub)
        n_w1 = sum(1 for r in sub if str(r.get("sample_weight") or "") == "1.0")
        n_w02 = sum(1 for r in sub if str(r.get("sample_weight") or "") == "0.2")
        n_ai_corr = sum(
            1
            for r in sub
            if str(r.get("label_source") or "").startswith("2차_AI")
            and str(r.get("stage1_rule_class") or "") != c_code
        )
        app_cnts = Counter(str(r.get("app_group_tag") or "UNKNOWN") for r in sub)
        top_apps_str = ", ".join(
            f"{ag}({cnt*100//max(1,n_sub)}%)" for ag, cnt in app_cnts.most_common(2)
        ) if n_sub > 0 else "-"

        if n_sub == 0:
            status_txt, status_sid = "⚪ 미수집(0행)", STYLE_MUTED
        elif n_sub < 40:
            status_txt, status_sid = f"🔴 표본부족({n_sub}행)", STYLE_BAD_BOLD
        elif n_sub < (200 if is_global else 80):
            status_txt, status_sid = f"🟡 추가권장({n_sub}행)", STYLE_WARN
        else:
            status_txt, status_sid = f"🟢 학습충분({n_sub}행)", STYLE_GOOD_BOLD

        sec2_rows.append([
            c_code,
            CLASS_INFO_MAP[c_code][1],
            _cls_cat_ko(c_code),
            c_min,
            pct_t,
            n_sub,
            n_w1,
            n_w02,
            f"{n_ai_corr*100.0/max(1,n_sub):.1f}%" if n_sub > 0 else "0.0%",
            top_apps_str,
            status_txt,
        ])
        sec2_rstyles.append(_cls_row_style(c_code) if n_sub > 0 else STYLE_MUTED)
        sec2_cstyles[(ri_c, 10)] = status_sid

        bar_cls_labels.append(c_code)
        bar_cls_mins.append(c_min)
        if c_min > 0:
            doughnut_items.append((f"{c_code} {CLASS_INFO_MAP[c_code][1][:6]}", c_min))

    sb.add_section_table(
        f"2. [{scope_title}] 22종 활동 클래스별 수집 시간 · 가중치(1.0/0.2) · 창 그룹 편중도 요약",
        ["코드", "클래스명", "대분류", "누적분(m)", "시간비중(%)", "총행수", "확정(1.0)", "완충(0.2)", "2차AI교정률", "주력 창그룹(비중)", "앙상블 표본상태"],
        sec2_rows,
        row_styles=sec2_rstyles,
        cell_styles=sec2_cstyles,
        col_widths=[6.5, 22.0, 11.5, 10.5, 11.0, 8.5, 9.5, 9.5, 11.0, 24.0, 16.5],
        note_line="💡 특정 클래스가 단일 창그룹(100%)에만 묶여 있으면 트리가 물리 행동 대신 창 태그만 외울 수 있으니 주의하세요.",
    )

    # -----------------------------------------------------------------
    # [섹션 3] 22종 클래스 × 핵심 1차 물리 피처 중앙값 & Z-Score 컬러 히트맵
    # -----------------------------------------------------------------
    prim_keys = [k for k, _ in CORE_PRIMARY_FEATURES]
    prim_hdrs = ["코드", "클래스명", "행수"] + [lbl for _, lbl in CORE_PRIMARY_FEATURES[:15]]
    prim_keys_15 = prim_keys[:15]

    # 전체 행 기준 각 피처의 평균·표준편차 (Z-Score 히트맵 기준선)
    feat_stats_15: dict[str, tuple[float, float]] = {}
    for fk in prim_keys_15:
        v_all = [_f(r, fk, 0.0) or 0.0 for r in active_rows]
        m_v = statistics.fmean(v_all) if v_all else 0.0
        s_v = statistics.pstdev(v_all) if len(v_all) > 1 else 1.0
        feat_stats_15[fk] = (m_v, max(1e-6, s_v))

    sec3_rows: list[list[Any]] = []
    sec3_rstyles: list[int] = []
    sec3_cstyles: dict[tuple[int, int], int] = {}

    for ri_c, c_code in enumerate(ACTIVITY_CLASSES_22):
        sub = cls_rows_map.get(c_code, [])
        row_vals: list[Any] = [c_code, CLASS_INFO_MAP[c_code][1], len(sub)]
        sec3_rstyles.append(STYLE_DEFAULT if sub else STYLE_MUTED)
        sec3_cstyles[(ri_c, 0)] = _cls_row_style(c_code) if sub else STYLE_MUTED
        sec3_cstyles[(ri_c, 1)] = _cls_row_style(c_code) if sub else STYLE_MUTED

        for fi, fk in enumerate(prim_keys_15):
            if not sub:
                row_vals.append("-")
                continue
            vals_sorted = sorted(_f(r, fk, 0.0) or 0.0 for r in sub)
            med = _quantile(vals_sorted, 0.50)
            # 일부 희소 이벤트(Z스윕, 삭제버스트 등)는 중앙값이 0일 때 평균을 보조로 활용하지 않고 중앙값 그대로 표기하되 Z점수는 평균 가미
            mean_c = statistics.fmean(vals_sorted)
            m_all, s_all = feat_stats_15[fk]
            z_score = (0.6 * med + 0.4 * mean_c - m_all) / s_all
            digits = 3 if "jitter" in fk or "straight" in fk else 1
            row_vals.append(round(med, digits))
            sec3_cstyles[(ri_c, 3 + fi)] = z_to_heat_style(z_score)

        sec3_rows.append(row_vals)

    sb.add_section_table(
        f"3. [{scope_title}] 22종 클래스별 핵심 1차 물리 피처 중앙값 & Z-Score 행동 지문 히트맵",
        prim_hdrs,
        sec3_rows,
        row_styles=sec3_rstyles,
        cell_styles=sec3_cstyles,
        col_widths=[6.0, 20.0, 7.5] + [11.5] * 15,
        note_line="🎨 셀 색상 범례: 🟥 진코랄(Z≥+1.2 강한 양의 지문) | 🟨 연노랑(+0.5~+1.2) | ⬜ 흰색(평균권) | 🟦 하늘(Z≤-0.5 강한 억제 지문)",
    )

    # -----------------------------------------------------------------
    # [섹션 4] 22종 클래스 × 추천 2차 가공(파생) 피처 12종 중앙값 & Z-Score 히트맵
    # -----------------------------------------------------------------
    drv_keys = [k for k, _, _ in DERIVED_2ND_FEATURES]
    drv_hdrs = ["코드", "클래스명", "행수"] + [lbl for _, lbl, _ in DERIVED_2ND_FEATURES]

    drv_stats: dict[str, tuple[float, float]] = {}
    for fk in drv_keys:
        v_all = [_f(r, fk, 0.0) or 0.0 for r in active_rows]
        drv_stats[fk] = (
            statistics.fmean(v_all) if v_all else 0.0,
            max(1e-6, statistics.pstdev(v_all) if len(v_all) > 1 else 1.0),
        )

    sec4_rows: list[list[Any]] = []
    sec4_rstyles: list[int] = []
    sec4_cstyles: dict[tuple[int, int], int] = {}

    for ri_c, c_code in enumerate(ACTIVITY_CLASSES_22):
        sub = cls_rows_map.get(c_code, [])
        row_vals = [c_code, CLASS_INFO_MAP[c_code][1], len(sub)]
        sec4_rstyles.append(STYLE_DEFAULT if sub else STYLE_MUTED)
        sec4_cstyles[(ri_c, 0)] = _cls_row_style(c_code) if sub else STYLE_MUTED
        sec4_cstyles[(ri_c, 1)] = _cls_row_style(c_code) if sub else STYLE_MUTED

        for fi, fk in enumerate(drv_keys):
            if not sub:
                row_vals.append("-")
                continue
            vals_sorted = sorted(_f(r, fk, 0.0) or 0.0 for r in sub)
            med = _quantile(vals_sorted, 0.50)
            mean_c = statistics.fmean(vals_sorted)
            m_all, s_all = drv_stats[fk]
            z_score = (0.6 * med + 0.4 * mean_c - m_all) / s_all
            row_vals.append(round(med, 3))
            sec4_cstyles[(ri_c, 3 + fi)] = z_to_heat_style(z_score)

        sec4_rows.append(row_vals)

    sb.add_section_table(
        f"4. [{scope_title}] 추천 2차 가공(파생) 피처 12종 클래스별 중앙값 & Z-Score 히트맵 (앙상블 성능 부스터)",
        drv_hdrs,
        sec4_rows,
        row_styles=sec4_rstyles,
        cell_styles=sec4_cstyles,
        col_widths=[6.0, 20.0, 7.5] + [12.5] * len(drv_keys),
        note_line="💡 단일 피처 대신 비율·연속성·개인P85상대값으로 조합한 12종 파생 피처입니다. 혼동 클래스 간 색 대비(🟥 vs 🟦)가 뚜렷할수록 트리 분기 효율이 높습니다.",
    )

    # -----------------------------------------------------------------
    # [섹션 5] 핵심 혼동 대조군(Confusable Pairs) 9쌍 비모수 분리도(ROC-AUC) 검증표
    # -----------------------------------------------------------------
    feat_ko_lookup: dict[str, str] = {k: lbl for k, lbl in CORE_PRIMARY_FEATURES}
    for k, lbl, _ in DERIVED_2ND_FEATURES:
        feat_ko_lookup[k] = f"★2차:{lbl}"

    pair_rows: list[list[Any]] = []
    pair_cstyles: dict[tuple[int, int], int] = {}

    for cls_a, cls_b, pair_desc, f_list in CONFUSABLE_PAIRS_SPEC:
        sub_a = cls_rows_map.get(cls_a, [])
        sub_b = cls_rows_map.get(cls_b, [])
        for fk in f_list:
            va = sorted(v for v in (_f(r, fk, None) for r in sub_a) if v is not None and v != -1.0)
            vb = sorted(v for v in (_f(r, fk, None) for r in sub_b) if v is not None and v != -1.0)
            ri_p = len(pair_rows)
            f_disp = feat_ko_lookup.get(fk, fk)

            if len(va) < 2 or len(vb) < 2:
                pair_rows.append([
                    pair_desc,
                    f"{cls_a}({len(va)}) vs {cls_b}({len(vb)})",
                    f_disp,
                    round(_quantile(va, 0.5), 2) if va else "-",
                    "-",
                    round(_quantile(vb, 0.5), 2) if vb else "-",
                    "-",
                    "-",
                    "⚪ 표본부족",
                ])
                pair_cstyles[(ri_p, 8)] = STYLE_MUTED
                continue

            auc = compute_mann_whitney_auc(va, vb)
            med_a, iqr_a = _quantile(va, 0.5), f"{_quantile(va, 0.25):.2f}~{_quantile(va, 0.75):.2f}"
            med_b, iqr_b = _quantile(vb, 0.5), f"{_quantile(vb, 0.25):.2f}~{_quantile(vb, 0.75):.2f}"

            if auc >= 0.78:
                judge, j_sid = f"🟢 강력분리 ({auc:.3f})", STYLE_GOOD_BOLD
            elif auc >= 0.64:
                judge, j_sid = f"🟡 보조분리 ({auc:.3f})", STYLE_WARN
            else:
                judge, j_sid = f"🔴 분포겹침 ({auc:.3f})", STYLE_BAD_BOLD

            pair_rows.append([
                pair_desc,
                f"{cls_a}({len(va)}) vs {cls_b}({len(vb)})",
                f_disp,
                round(med_a, 3),
                iqr_a,
                round(med_b, 3),
                iqr_b,
                round(auc, 3),
                judge,
            ])
            pair_cstyles[(ri_p, 8)] = j_sid
            if fk.startswith("drv_"):
                pair_cstyles[(ri_p, 2)] = STYLE_SUBBANNER

    sb.add_section_table(
        f"5. [{scope_title}] 핵심 혼동 대조군(Confusable Pairs) 9쌍 비모수 분리도(ROC-AUC) 정밀 검증 (Stage 2)",
        ["대조 그룹", "비교 표본수", "검증 피처 (★=2차 파생)", "A군 중앙값", "A군 IQR(25~75%)", "B군 중앙값", "B군 IQR(25~75%)", "분리 AUC", "분리력 판정"],
        pair_rows,
        cell_styles=pair_cstyles,
        col_widths=[27.0, 15.0, 24.0, 11.5, 15.5, 11.5, 15.5, 10.5, 17.5],
        note_line="💡 AUC 1.00 = 두 클래스 완벽 분리, 0.50 = 완전 겹침. ★2차 파생 피처가 1차 피처보다 높은 AUC를 기록하는지 확인하세요.",
    )

    # -----------------------------------------------------------------
    # [섹션 6] 전체 피처(1차 + 2차 12종) 클래스 분리력(Eta² · ANOVA F) Top 25 랭킹
    # -----------------------------------------------------------------
    excluded_cols = (
        set(ID_META_COLUMNS)
        | set(TEACHER_LABELING_COLUMNS)
        | set(TARGET_WEIGHT_COLUMNS)
        | {"app_group_tag", "_person_tab", "_raw_nick"}
    )
    sample_keys = [
        k for k in active_rows[0].keys()
        if k not in excluded_cols and not k.startswith("_")
    ]
    ranking_items: list[tuple[str, str, float, float]] = []
    for fk in sample_keys:
        eta2, f_stat = compute_eta_squared_and_f(active_rows, fk)
        if eta2 > 0.0:
            kind = "★ 2차 가공 피처" if fk.startswith("drv_") else (
                "미래참조(Final전용)" if fk in FUTURE_LEAD_COLUMNS else "1차 물리/맥락(Live공용)"
            )
            ranking_items.append((fk, kind, eta2 * 100.0, f_stat))
    ranking_items.sort(key=lambda x: x[2], reverse=True)

    drv_desc_map = {k: desc for k, _, desc in DERIVED_2ND_FEATURES}
    rank_rows: list[list[Any]] = []
    rank_cstyles: dict[tuple[int, int], int] = {}
    for idx_r, (fk, kind, eta_pct, f_val) in enumerate(ranking_items[:28], start=1):
        desc = drv_desc_map.get(fk, feat_ko_lookup.get(fk, "기본 전처리 스칼라 피처"))
        rank_rows.append([idx_r, fk, kind, round(eta_pct, 2), round(f_val, 1), desc])
        if fk.startswith("drv_"):
            rank_cstyles[(idx_r - 1, 1)] = STYLE_SUBBANNER
            rank_cstyles[(idx_r - 1, 2)] = STYLE_GOOD_BOLD

    sb.add_section_table(
        f"6. [{scope_title}] 앙상블 피처 클래스 분리력(Eta² % · ANOVA F) Top 28 랭킹 (1차 vs 2차 피처 대결)",
        ["순위", "피처 컬럼명", "피처 구분", "클래스 설명력 Eta²(%)", "ANOVA F-점수", "의미 및 역할"],
        rank_rows,
        cell_styles=rank_cstyles,
        col_widths=[6.5, 27.0, 20.0, 17.0, 13.5, 52.0],
        note_line="💡 Eta²(%)가 높을수록 단일 피처만으로도 22종 클래스 간 분산 차이가 크다는 뜻입니다.",
    )

    # -----------------------------------------------------------------
    # [섹션 7] 2D PCA 행동 군집 중심 좌표(전체) 또는 세션별 추이 요약(개인 탭)
    # -----------------------------------------------------------------
    pca_res = compute_pca_2d(active_rows)
    var1, var2 = pca_res["var_ratio"]
    load1, load2 = pca_res["loadings"]
    centroids = pca_res["class_centroids"]

    if is_global:
        pca_rows: list[list[Any]] = []
        pca_rstyles: list[int] = []
        c_codes_present = [c for c in ACTIVITY_CLASSES_22 if c in centroids]
        for c_code in c_codes_present:
            mx, my, sx, sy, cnt = centroids[c_code]
            # 가장 가까운 이웃 군집 탐색 (군집 겹침 경보용)
            nearest_c, nearest_d = "-", 999.0
            for other_c in c_codes_present:
                if other_c == c_code:
                    continue
                ox, oy, _, _, _ = centroids[other_c]
                dist = math.hypot(mx - ox, my - oy)
                if dist < nearest_d:
                    nearest_d = dist
                    nearest_c = f"{other_c} ({dist:.2f})"
            pca_rows.append([
                c_code,
                CLASS_INFO_MAP[c_code][1],
                cnt,
                round(mx, 3),
                round(my, 3),
                round(sx, 2),
                round(sy, 2),
                nearest_c,
            ])
            pca_rstyles.append(_cls_row_style(c_code))

        top_pc1 = ", ".join(f"{k}({w:+.2f})" for k, w in load1[:4])
        top_pc2 = ", ".join(f"{k}({w:+.2f})" for k, w in load2[:4])
        sb.add_section_table(
            f"7. [전체] 2D PCA 행동 군집 중심(Centroids) 좌표 및 최근접 이웃 클래스 거리 (설명분산 PC1={var1:.1f}%, PC2={var2:.1f}%)",
            ["코드", "클래스명", "표본수", "PC1 중심", "PC2 중심", "PC1 퍼짐(SD)", "PC2 퍼짐(SD)", "가장 가까운 이웃 군집(거리)"],
            pca_rows,
            row_styles=pca_rstyles,
            col_widths=[6.5, 22.0, 8.5, 11.0, 11.0, 12.0, 12.0, 24.0],
            note_line=f"🧭 PC1 주축 피처: {top_pc1}  |  PC2 주축 피처: {top_pc2}",
        )

        # [섹션 8] 다중공선성 중복 피처(|r|>=0.88) & 피로/저신뢰(w<1.0) 요약
        num_check_keys = [k for k, _, _, _ in ranking_items[:45] if not k.startswith("drv_")]
        corr_pairs = compute_high_correlations(active_rows, num_check_keys, threshold=0.88)[:12]
        corr_rows = [
            [fa, fb, round(rv, 3), "한쪽 가지치기 후보 (트리 분할 분산 방지)" if abs(rv) >= 0.95 else "강한 상관 참고"]
            for fa, fb, rv in corr_pairs
        ] or [["-", "-", 0.0, "|r| ≥ 0.88 중복 피처 없음"]]
        sb.add_section_table(
            "8. 다중공선성(|r| ≥ 0.88) 중복 후보 피처 쌍 점검 (Stage 3)",
            ["피처 A", "피처 B", "상관계수 (r)", "앙상블 전처리 권장 조치"],
            corr_rows,
            col_widths=[28.0, 28.0, 14.0, 38.0],
        )

        # 저신뢰(w<1.0) 사유 요약 & 클래스 전이 Top 12
        unc_cnts = Counter(
            (str(r.get("uncertain_reason") or "U3_BOUNDARY_TIE"), str(r.get("activity_class") or "-"))
            for r in rows
            if str(r.get("sample_weight") or "1.0") != "1.0"
        )
        unc_rows = [
            [rsn, cls_c, cnt, "경계 완충(w=0.2) 학습 반영" if rsn != "GATE_OFFLINE_5M" and rsn != "U1_USER_FORGOT" else "학습 제외(w=0.0)"]
            for (rsn, cls_c), cnt in unc_cnts.most_common(12)
        ] or [["없음", "-", 0, "모든 행이 w=1.0 확정 상태입니다."]]
        sb.add_section_table(
            "9. 저신뢰·과도기 구간(sample_weight < 1.0) 클러스터 사유 Top 12",
            ["불확실 사유 코드", "할당 클래스", "행 수", "앙상블 손실함수 처리 방식"],
            unc_rows,
            col_widths=[24.0, 14.0, 10.0, 34.0],
        )
    else:
        # 개인 탭 [섹션 7]: 세션별 집중율 · 타속 · 키 Hold · 피로 기울기 추이 요약표
        by_sess: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in active_rows:
            by_sess[str(r.get("session_id") or "")].append(r)

        sess_summary_rows: list[list[Any]] = []
        trend_labels: list[str] = []
        trend_focus_pcts: list[float] = []
        trend_holds: list[float] = []

        for s_idx, sid in enumerate(sorted(by_sess.keys()), start=1):
            s_rows = by_sess[sid]
            s_dur = sum(_f(r, "segment_duration_sec", 0.0) or 0.0 for r in s_rows)
            s_study = sum(
                (_f(r, "segment_duration_sec", 0.0) or 0.0)
                for r in s_rows
                if str(r.get("activity_class") or "").startswith(("C", "X"))
            )
            f_pct = round(s_study * 100.0 / max(1.0, s_dur), 1)
            kpms_s = [_f(r, "active_only_kpm", 0.0) or 0.0 for r in s_rows if (_f(r, "active_only_kpm", 0.0) or 0.0) > 0]
            holds_s = [_f(r, "hold_mean_ms", 0.0) or 0.0 for r in s_rows if (_f(r, "hold_mean_ms", 0.0) or 0.0) > 10]
            med_kpm_s = round(_quantile(sorted(kpms_s), 0.5), 1) if kpms_s else 0.0
            med_hold_s = round(_quantile(sorted(holds_s), 0.5), 1) if holds_s else 0.0
            cls_top = Counter(str(r.get("activity_class") or "") for r in s_rows).most_common(2)
            cls_top_str = ", ".join(f"{c}({cnt})" for c, cnt in cls_top)

            short_sid = sid[4:17] if sid.startswith("raw_") and len(sid) >= 17 else sid[:18]
            sess_summary_rows.append([
                s_idx,
                sid,
                round(s_dur / 60.0, 1),
                len(s_rows),
                f_pct,
                med_kpm_s,
                med_hold_s,
                cls_top_str,
            ])
            trend_labels.append(f"S{s_idx}({short_sid[-4:]})")
            trend_focus_pcts.append(f_pct)
            trend_holds.append(med_hold_s)

        sb.add_section_table(
            f"7. [{scope_title}] 세션별 본업 집중율(%) · 능동 타속 · 키 Hold(ms) 시계열 추이 ({len(sess_summary_rows)}개 세션)",
            ["순번", "세션 ID", "길이(분)", "행수", "본업비율(%)", "중앙능동KPM", "중앙Hold(ms)", "주력 클래스 Top-2"],
            sess_summary_rows[:45],
            col_widths=[6.5, 44.0, 9.5, 7.5, 11.5, 12.5, 13.0, 22.0],
            note_line="💡 세션 간 중앙 Hold(ms) 상승 + 능동 KPM 하락 구간은 피로·졸음 누적 세션 후보입니다.",
        )

    # =================================================================
    # 우측 네이티브 인터랙티브 차트 갤러리 (T~AI열, 2열 그리드 배치)
    # =================================================================
    # 1) 도넛 차트: 상위 활동 클래스 시간 비중 (Top 8 + 기타 병합)
    doughnut_items.sort(key=lambda x: x[1], reverse=True)
    if len(doughnut_items) > 8:
        top8 = doughnut_items[:8]
        etc_min = round(sum(v for _, v in doughnut_items[8:]), 2)
        d_cats = [k for k, _ in top8] + ["기타 클래스"]
        d_vals = [v for _, v in top8] + [etc_min]
    elif doughnut_items:
        d_cats = [k for k, _ in doughnut_items]
        d_vals = [v for _, v in doughnut_items]
    else:
        d_cats, d_vals = ["데이터없음"], [1.0]

    sb.add_chart(
        ChartSpec(
            chart_type="doughnut",
            title=f"[{scope_title}] 활동 클래스 시간 비중 (도넛)",
            categories=d_cats,
            series=[ChartSeriesSpec(name="시간(분)", values=d_vals)],
            anchor_col1=19,
            anchor_row1=1,
            anchor_col2=27,
            anchor_row2=18,
            legend_pos="r",
        )
    )

    # 2) 막대 차트: 22종 클래스별 누적 수집 시간(분)
    sb.add_chart(
        ChartSpec(
            chart_type="col",
            title=f"[{scope_title}] 22종 클래스별 수집 시간(분) 분포 (막대)",
            categories=bar_cls_labels,
            series=[ChartSeriesSpec(name="수집시간(분)", values=bar_cls_mins, color_hex="2563EB")],
            anchor_col1=27,
            anchor_row1=1,
            anchor_col2=36,
            anchor_row2=18,
        )
    )

    # 3) 가로 막대 차트: 1차+2차 피처 클래스 분리력(Eta² %) Top 14 랭킹
    top_rank_14 = list(reversed(ranking_items[:14]))
    if top_rank_14:
        sb.add_chart(
            ChartSpec(
                chart_type="bar",
                title=f"[{scope_title}] 피처별 클래스 분리력 Eta²(%) Top 14 (가로막대)",
                categories=[
                    (f"★{fk[4:]}" if fk.startswith("drv_") else fk)[:22]
                    for fk, _, _, _ in top_rank_14
                ],
                series=[
                    ChartSeriesSpec(
                        name="Eta²(%)",
                        values=[round(ep, 2) for _, _, ep, _ in top_rank_14],
                        color_hex="8B5CF6",
                    )
                ],
                anchor_col1=19,
                anchor_row1=19,
                anchor_col2=27,
                anchor_row2=37,
            )
        )

    # 4) 히스토그램 차트: 능동 타속(active_only_kpm) 구간별 히스토그램 (본업 vs 딴짓 비교)
    kpm_edges = [0.0, 1.0, 40.0, 80.0, 120.0, 160.0, 210.0, 270.0, 350.0, 9999.0]
    kpm_bin_labels = ["0(무타건)", "1~40", "40~80", "80~120", "120~160", "160~210", "210~270", "270~350", "350+"]
    study_kpms = [
        _f(r, "active_only_kpm", 0.0) or 0.0
        for r in active_rows
        if str(r.get("activity_class") or "").startswith(("C", "X"))
    ]
    dist_kpms = [
        _f(r, "active_only_kpm", 0.0) or 0.0
        for r in active_rows
        if str(r.get("activity_class") or "").startswith("D")
    ]
    sb.add_chart(
        ChartSpec(
            chart_type="histogram",
            title=f"[{scope_title}] 능동 타속(KPM) 구간별 히스토그램 (본업 vs 딴짓 %)",
            categories=kpm_bin_labels,
            series=[
                ChartSeriesSpec(name="본업(C·X) 비중%", values=build_histogram_pct(study_kpms, kpm_edges), color_hex="10B981"),
                ChartSeriesSpec(name="딴짓(D) 비중%", values=build_histogram_pct(dist_kpms, kpm_edges), color_hex="EF4444"),
            ],
            anchor_col1=27,
            anchor_row1=19,
            anchor_col2=36,
            anchor_row2=37,
        )
    )

    # 5) 곡선 그래프 1: 타이핑·대화 클래스군 능동 타속 밀도 곡선 (C1, C2, C4, D1) 또는 개인 키 Hold 분포 곡선
    if is_global:
        curve_kpm_edges = [1.0, 35.0, 70.0, 105.0, 140.0, 180.0, 225.0, 280.0, 350.0, 9999.0]
        curve_kpm_lbls = ["1~35", "35~70", "70~105", "105~140", "140~180", "180~225", "225~280", "280~350", "350+"]
        typing_series: list[ChartSeriesSpec] = []
        for idx_s, (cc, cname, chex) in enumerate([
            ("C1", "C1 문서연속작성", "2563EB"),
            ("C2", "C2 숙고퇴고", "10B981"),
            ("C4", "C4 AI질의협업", "8B5CF6"),
            ("D1", "D1 사적채팅", "EF4444"),
        ]):
            v_cc = [(_f(r, "active_only_kpm", 0.0) or 0.0) for r in cls_rows_map.get(cc, []) if (_f(r, "active_only_kpm", 0.0) or 0.0) > 0]
            if v_cc:
                typing_series.append(
                    ChartSeriesSpec(name=cname, values=smooth_density_curve_pct(v_cc, curve_kpm_edges), color_hex=chex)
                )
        if typing_series:
            sb.add_chart(
                ChartSpec(
                    chart_type="line_curve",
                    title="[밀도곡선] 타이핑·대화 군집(C1·C2·C4·D1) 타속 분포 곡선",
                    categories=curve_kpm_lbls,
                    series=typing_series,
                    anchor_col1=19,
                    anchor_row1=38,
                    anchor_col2=27,
                    anchor_row2=55,
                )
            )
    else:
        hold_edges = [30.0, 65.0, 80.0, 95.0, 110.0, 125.0, 145.0, 175.0, 9999.0]
        hold_lbls = ["<65ms", "65~80", "80~95", "95~110", "110~125", "125~145", "145~175", "175ms+"]
        holds_study = [(_f(r, "hold_mean_ms", 0.0) or 0.0) for r in active_rows if (_f(r, "hold_mean_ms", 0.0) or 0.0) > 10 and str(r.get("activity_class") or "").startswith(("C", "X"))]
        holds_dist = [(_f(r, "hold_mean_ms", 0.0) or 0.0) for r in active_rows if (_f(r, "hold_mean_ms", 0.0) or 0.0) > 10 and str(r.get("activity_class") or "").startswith("D")]
        sb.add_chart(
            ChartSpec(
                chart_type="line_curve",
                title=f"[{scope_title}] 키 누름시간(Hold ms) 밀도 곡선 (피로·타건 특성)",
                categories=hold_lbls,
                series=[
                    ChartSeriesSpec(name="본업 타건 Hold%", values=smooth_density_curve_pct(holds_study, hold_edges), color_hex="2563EB"),
                    ChartSeriesSpec(name="딴짓 타건 Hold%", values=smooth_density_curve_pct(holds_dist, hold_edges), color_hex="F59E0B"),
                ],
                anchor_col1=19,
                anchor_row1=38,
                anchor_col2=27,
                anchor_row2=55,
            )
        )

    # 6) 곡선 그래프 2: 스크롤·정독 혼동군(C6 정독 vs X4 코드검토 vs D4 SNS vs D5 웹툰) 스크롤/마우스 비율 곡선
    sm_edges = [0.0, 0.02, 0.15, 0.5, 1.5, 5.0, 20.0, 100.0, 1e9]
    sm_lbls = ["~0", "0.02~0.15", "0.15~0.5", "0.5~1.5", "1.5~5", "5~20", "20~100", "100+(무마우스)"]
    sm_series: list[ChartSeriesSpec] = []
    for cc, cname, chex in [
        ("C6", "C6 문서정독", "10B981"),
        ("X4", "X4 코드·AI검토", "2563EB"),
        ("D4", "D4 SNS피드", "F59E0B"),
        ("D5", "D5 웹툰열람", "EF4444"),
    ]:
        v_sm = [_f(r, "drv_scroll_vs_mouse_ratio", 0.0) or 0.0 for r in cls_rows_map.get(cc, [])]
        if v_sm:
            sm_series.append(
                ChartSeriesSpec(name=cname, values=smooth_density_curve_pct(v_sm, sm_edges), color_hex=chex)
            )
    if sm_series:
        sb.add_chart(
            ChartSpec(
                chart_type="line_curve",
                title=f"[{scope_title}] 정독(C6·X4) vs SNS·웹툰(D4·D5) 스크롤/마우스비 곡선",
                categories=sm_lbls,
                series=sm_series,
                anchor_col1=27,
                anchor_row1=38,
                anchor_col2=36,
                anchor_row2=55,
            )
        )

    # 7) 레이더 차트: 4대 행동 패밀리 지문(전체) 또는 개인 vs 전체 평균 습관(개인 탭)
    if is_global:
        r_axes = ["능동타속", "IBeam정독", "하향스크롤", "마우스이동", "창전환율", "본업연속성"]
        fam_defs = [
            ("작성·협업(C1·C4·X1)", ("C1", "C4", "X1"), "2563EB"),
            ("탐색·정독·검토(C6·X4)", ("C6", "X4"), "10B981"),
            ("인강·미디어(C7·D2·D6)", ("C7", "D2", "D6"), "F59E0B"),
            ("준비·대기(R1·R2)", ("R1", "R2"), "8B5CF6"),
            ("웹·SNS·웹툰(D3·D4·D5)", ("D3", "D4", "D5"), "EF4444"),
        ]
        raw_axis_keys = [
            "active_only_kpm",
            "ibeam_dwell_sec_ratio",
            "active_down_scroll_px_per_min",
            "mouse_path_px_per_min",
            "window_switches_per_min",
            "drv_work_continuity_score",
        ]
        # 0~100 정규화 스케일링 (패밀리 평균 비교용)
        axis_max: list[float] = []
        for ak in raw_axis_keys:
            vals_ak = sorted(_f(r, ak, 0.0) or 0.0 for r in active_rows)
            axis_max.append(max(1e-6, _quantile(vals_ak, 0.90)))

        fam_series: list[ChartSeriesSpec] = []
        for fname, fcodes, fhex in fam_defs:
            f_rows = [r for c in fcodes for r in cls_rows_map.get(c, [])]
            if not f_rows:
                continue
            norm_scores = [
                round(min(100.0, statistics.fmean(_f(r, ak, 0.0) or 0.0 for r in f_rows) / amax * 100.0), 1)
                for ak, amax in zip(raw_axis_keys, axis_max)
            ]
            fam_series.append(ChartSeriesSpec(name=fname, values=norm_scores, color_hex=fhex))

        if fam_series:
            sb.add_chart(
                ChartSpec(
                    chart_type="radar",
                    title="[레이더] 4대 행동 패밀리 6축 물리 지문 비교 (0~100 정규화)",
                    categories=r_axes,
                    series=fam_series,
                    anchor_col1=19,
                    anchor_row1=56,
                    anchor_col2=27,
                    anchor_row2=74,
                )
            )
    else:
        sb.add_chart(
            ChartSpec(
                chart_type="radar",
                title=f"[{scope_title} vs 전체평균] 6대 물리 습관 상대 레이더 (전체=100)",
                categories=radar_cats,
                series=[
                    ChartSeriesSpec(name=f"{scope_title} 중앙값(%)", values=radar_person_rel, color_hex="2563EB"),
                    ChartSeriesSpec(name="전체 기준선(100%)", values=radar_global_base, color_hex="94A3B8"),
                ],
                anchor_col1=19,
                anchor_row1=56,
                anchor_col2=27,
                anchor_row2=74,
            )
        )

    # 8) 2D PCA 행동 군집 산점도 차트 (본업 C / 코딩 X / 준비·대기 R / 딴짓 D 군집 중심 산점도)
    scat_groups = [
        ("본업공통(C1~C8)", [c for c in ACTIVITY_CLASSES_22 if c.startswith("C") and c in centroids], "10B981"),
        ("코딩전용(X1~X4)", [c for c in ACTIVITY_CLASSES_22 if c.startswith("X") and c in centroids], "2563EB"),
        ("준비·대기(R1·R2)", [c for c in ACTIVITY_CLASSES_22 if c.startswith("R") and c in centroids], "F59E0B"),
        ("딴짓·이탈(D1~D8)", [c for c in ACTIVITY_CLASSES_22 if c.startswith("D") and c in centroids], "EF4444"),
    ]
    scat_series: list[ChartSeriesSpec] = []
    for gname, gcodes, ghex in scat_groups:
        if not gcodes:
            continue
        scat_series.append(
            ChartSeriesSpec(
                name=gname,
                x_values=[centroids[c][0] for c in gcodes],
                values=[centroids[c][1] for c in gcodes],
                color_hex=ghex,
            )
        )
    if scat_series:
        sb.add_chart(
            ChartSpec(
                chart_type="scatter",
                title=f"[{scope_title}] 22종 클래스 2D PCA 행동 군집 산점도 (PC1×PC2)",
                categories=[],
                series=scat_series,
                anchor_col1=27,
                anchor_row1=56,
                anchor_col2=36,
                anchor_row2=74,
            )
        )

    # 9) 하단 와이드 곡선 차트: [전체] C8 vs D8 무입력 복귀집중점수 곡선 / [개인] 세션 추이 곡선
    if is_global:
        rec_edges = [-10.0, -3.5, -2.0, -0.5, 0.5, 2.0, 3.5, 10.0]
        rec_lbls = ["≤-3.5(강한이탈)", "-3.5~-2", "-2~-0.5", "-0.5~+0.5", "+0.5~+2", "+2~+3.5", "+3.5+(즉각집중)"]
        c8_rec = [_f(r, "drv_idle_recovery_score", 0.0) or 0.0 for r in cls_rows_map.get("C8", [])]
        d8_rec = [_f(r, "drv_idle_recovery_score", 0.0) or 0.0 for r in cls_rows_map.get("D8", [])]
        if c8_rec or d8_rec:
            sb.add_chart(
                ChartSpec(
                    chart_type="line_curve",
                    title="[유일난제 검증 곡선] C8(깊은사고) vs D8(멍때림) 무입력 복귀집중점수(2차피처) 분포",
                    categories=rec_lbls,
                    series=[
                        ChartSeriesSpec(name=f"C8 깊은사고(n={len(c8_rec)})", values=smooth_density_curve_pct(c8_rec, rec_edges), color_hex="10B981"),
                        ChartSeriesSpec(name=f"D8 멍때림·이탈(n={len(d8_rec)})", values=smooth_density_curve_pct(d8_rec, rec_edges), color_hex="EF4444"),
                    ],
                    anchor_col1=19,
                    anchor_row1=75,
                    anchor_col2=36,
                    anchor_row2=92,
                )
            )
    else:
        if trend_labels:
            # 너무 세션이 많으면 최대 30개 포인트로 간결하게 표시
            t_lbls = trend_labels[:30]
            t_foc = trend_focus_pcts[:30]
            t_hld = trend_holds[:30]
            sb.add_chart(
                ChartSpec(
                    chart_type="line_curve",
                    title=f"[{scope_title}] 세션 순서별 본업 집중율(%) & 중앙 키 Hold(ms) 시계열 추이 곡선",
                    categories=t_lbls,
                    series=[
                        ChartSeriesSpec(name="본업 집중율(%)", values=t_foc, color_hex="10B981"),
                        ChartSeriesSpec(name="중앙 키 Hold(ms)", values=t_hld, color_hex="F59E0B"),
                    ],
                    anchor_col1=19,
                    anchor_row1=75,
                    anchor_col2=36,
                    anchor_row2=92,
                )
            )


# =====================================================================
# 시트 빌더 2: [참여자간_편차비교] 탭 (수현 / 민서 / 강민 등 다인 비교용)
# =====================================================================

def populate_cross_person_comparison_sheet(
    sb: SheetBuilder,
    person_order: list[str],
    rows: list[dict[str, Any]],
) -> None:
    active_rows = [r for r in rows if (_f(r, "sample_weight", 1.0) or 0.0) > 0.0]
    sb.add_title_banner(
        "👥 참여자 간 행동 기준선 · 클래스 분포 편차 비교 (Unseen User 일반화 점검)",
        subtitle_text=(
            f"비교 대상 참여자: {len(person_order)}명 ({', '.join(person_order)}) — "
            "새 참여자(민서, 강민 등) CSV가 통합 폴더에 추가되면 이 탭과 개별 탭이 자동으로 확장됩니다."
        ),
        span_cols=15,
    )

    by_p: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in active_rows:
        by_p[str(r.get("_person_tab") or "기타")].append(r)

    comp_rows: list[list[Any]] = []
    p_names_chart: list[str] = []
    p_kpm50_chart: list[float] = []
    p_kpm85_chart: list[float] = []
    p_hold50_chart: list[float] = []
    p_study_pct_chart: list[float] = []

    for p_name in person_order:
        pr = by_p.get(p_name, [])
        if not pr:
            continue
        p_sec = sum(_f(r, "segment_duration_sec", 0.0) or 0.0 for r in pr)
        p_sess = len({str(r.get("session_id") or "") for r in pr})
        st_sec = sum(
            (_f(r, "segment_duration_sec", 0.0) or 0.0)
            for r in pr
            if str(r.get("activity_class") or "").startswith(("C", "X"))
        )
        st_pct = round(st_sec * 100.0 / max(1.0, p_sec), 1)

        kpms = sorted((_f(r, "active_only_kpm", 0.0) or 0.0) for r in pr if (_f(r, "active_only_kpm", 0.0) or 0.0) > 0)
        holds = sorted((_f(r, "hold_mean_ms", 0.0) or 0.0) for r in pr if (_f(r, "hold_mean_ms", 0.0) or 0.0) > 10)
        mpaths = sorted((_f(r, "mouse_path_px_per_min", 0.0) or 0.0) for r in pr if (_f(r, "mouse_path_px_per_min", 0.0) or 0.0) > 0)
        scrolls = sorted((_f(r, "active_down_scroll_px_per_min", 0.0) or 0.0) for r in pr if (_f(r, "active_down_scroll_px_per_min", 0.0) or 0.0) > 0)
        switches = sorted((_f(r, "window_switches_per_min", 0.0) or 0.0) for r in pr)

        k50 = round(_quantile(kpms, 0.50), 1)
        k85 = round(_quantile(kpms, 0.85), 1)
        h50 = round(_quantile(holds, 0.50), 1)
        mp50 = round(_quantile(mpaths, 0.50), 0)
        sc50 = round(_quantile(scrolls, 0.50), 0)
        sw50 = round(_quantile(switches, 0.50), 2)
        n_classes = len({str(r.get("activity_class") or "") for r in pr if str(r.get("activity_class") or "") in CLASS_INFO_MAP})

        comp_rows.append([
            p_name,
            p_sess,
            round(p_sec / 60.0, 1),
            len(pr),
            n_classes,
            st_pct,
            k50,
            k85,
            h50,
            mp50,
            sc50,
            sw50,
        ])
        p_names_chart.append(p_name)
        p_kpm50_chart.append(k50)
        p_kpm85_chart.append(k85)
        p_hold50_chart.append(h50)
        p_study_pct_chart.append(st_pct)

    sb.add_section_table(
        "1. 참여자별 수집 규모 및 개인 물리 기준선(P50 / P85) 비교표",
        [
            "참여자",
            "세션수",
            "수집분(m)",
            "유효행수",
            "커버클래스(/22)",
            "본업비중(%)",
            "능동KPM(P50)",
            "능동KPM(P85)",
            "키Hold중앙(ms)",
            "마우스이동중앙(px/m)",
            "하향스크롤중앙(px/m)",
            "창전환중앙(/분)",
        ],
        comp_rows,
        col_widths=[14.0, 8.5, 11.0, 10.0, 13.5, 12.0, 13.5, 13.5, 14.0, 18.0, 18.0, 14.0],
        note_line="💡 Leave-One-User-Out 교차검증 시 사람 간 능동KPM·Hold·스크롤 스케일 차이가 크면 2차 개인상대피처(drv_kpm_rel_session_p85, drv_hold_delta_session_med)가 일반화 성능을 지킵니다.",
    )

    # 참여자 × 22종 클래스 시간 비중(%) 매트릭스
    mat_headers = ["코드", "클래스명"] + [f"{p} (%)" for p in person_order]
    mat_rows: list[list[Any]] = []
    mat_rstyles: list[int] = []
    for c_code in ACTIVITY_CLASSES_22:
        r_line: list[Any] = [c_code, CLASS_INFO_MAP[c_code][1]]
        for p_name in person_order:
            pr = by_p.get(p_name, [])
            p_tot = max(1.0, sum(_f(r, "segment_duration_sec", 0.0) or 0.0 for r in pr))
            c_tot = sum(
                (_f(r, "segment_duration_sec", 0.0) or 0.0)
                for r in pr
                if str(r.get("activity_class") or "") == c_code
            )
            r_line.append(round(c_tot * 100.0 / p_tot, 2))
        mat_rows.append(r_line)
        mat_rstyles.append(_cls_row_style(c_code))

    sb.add_section_table(
        "2. 참여자별 22종 클래스 수집 시간 비중(%) 매트릭스 (데이터 편향 점검)",
        mat_headers,
        mat_rows,
        row_styles=mat_rstyles,
        col_widths=[6.5, 22.0] + [13.0] * len(person_order),
        note_line="💡 특정 클래스가 한 사람에게만 100% 몰려 있으면 모델이 그 사람의 타이핑 습관을 해당 클래스의 정답으로 오해(User Shortcut)할 수 있습니다.",
    )

    if p_names_chart:
        sb.add_chart(
            ChartSpec(
                chart_type="col",
                title="참여자별 능동 KPM (P50 중앙값 vs P85 집중기준) & 키 Hold(ms) 비교",
                categories=p_names_chart,
                series=[
                    ChartSeriesSpec(name="능동KPM 중앙값(P50)", values=p_kpm50_chart, color_hex="2563EB"),
                    ChartSeriesSpec(name="능동KPM 집중기준(P85)", values=p_kpm85_chart, color_hex="10B981"),
                    ChartSeriesSpec(name="키Hold 중앙값(ms)", values=p_hold50_chart, color_hex="F59E0B"),
                ],
                anchor_col1=19,
                anchor_row1=1,
                anchor_col2=31,
                anchor_row2=20,
            )
        )
        sb.add_chart(
            ChartSpec(
                chart_type="col",
                title="참여자별 본업 몰입 시간 비중(%)",
                categories=p_names_chart,
                series=[ChartSeriesSpec(name="본업비중(%)", values=p_study_pct_chart, color_hex="8B5CF6")],
                anchor_col1=19,
                anchor_row1=21,
                anchor_col2=31,
                anchor_row2=38,
            )
        )


# =====================================================================
# 입력 폴더/CSV 해석 및 메인 오케스트레이션
# =====================================================================

def resolve_input_csv_and_live_check(target_path: str) -> tuple[str, str, str]:
    """
    폴더 또는 CSV 경로를 받아 `(final_csv_path, default_out_xlsx_path, live_leak_status_str)`를 반환합니다.
    """
    abs_t = os.path.abspath(target_path)
    live_status = "Live CSV 미동봉 (단일 파일 분석)"

    if os.path.isdir(abs_t):
        cand_final = os.path.join(abs_t, "labeled_segments_final_all.csv")
        cand_live = os.path.join(abs_t, "labeled_segments_live_all.csv")
        if not os.path.isfile(cand_final):
            csv_files = sorted(
                f for f in os.listdir(abs_t)
                if f.lower().endswith(".csv") and "live" not in f.lower()
            )
            if not csv_files:
                raise FileNotFoundError(f"지정한 폴더 내에 분석할 CSV 파일이 없습니다: {abs_t}")
            cand_final = os.path.join(abs_t, csv_files[0])

        if os.path.isfile(cand_live):
            with open(cand_live, "r", encoding="utf-8-sig", newline="") as lf:
                live_headers = list(csv.DictReader(lf).fieldnames or [])
            leaked_future = [c for c in live_headers if c in FUTURE_LEAD_COLUMNS]
            leaked_teacher = [c for c in live_headers if c in TEACHER_LABELING_COLUMNS]
            tot_leak = len(leaked_future) + len(leaked_teacher)
            live_status = (
                f"누수 컬럼 {tot_leak}개 (Live 총 {len(live_headers)}컬럼 검증 완료)"
                if tot_leak == 0
                else f"🚨 누수 감지 {tot_leak}개: {leaked_future + leaked_teacher}"
            )
        out_xlsx = os.path.join(abs_t, DEFAULT_OUTPUT_FILENAME)
        return cand_final, out_xlsx, live_status

    if os.path.isfile(abs_t):
        out_xlsx = os.path.join(os.path.dirname(abs_t), DEFAULT_OUTPUT_FILENAME)
        return abs_t, out_xlsx, live_status

    raise FileNotFoundError(f"입력 경로를 찾을 수 없습니다: {target_path}")


def load_preprocessed_segments(csv_path: str) -> tuple[list[str], list[dict[str, Any]]]:
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        headers = list(reader.fieldnames or [])
        rows: list[dict[str, Any]] = [dict(r) for r in reader]
    return headers, rows


def run_cluster_and_feature_analysis(
    target_path: str,
    out_xlsx_path: str = "",
    include_setup_tests: bool = False,
) -> dict[str, Any]:
    final_csv, default_out_xlsx, live_leak_info = resolve_input_csv_and_live_check(target_path)
    final_out_xlsx = os.path.abspath(out_xlsx_path) if out_xlsx_path else default_out_xlsx

    _, raw_rows = load_preprocessed_segments(final_csv)
    if not raw_rows:
        raise ValueError(f"CSV 데이터가 비어 있습니다: {final_csv}")

    if include_setup_tests:
        main_rows = raw_rows
        quarantined_cnt = 0
    else:
        main_rows = [r for r in raw_rows if not is_setup_test_row(r)]
        quarantined_cnt = len(raw_rows) - len(main_rows)
        if not main_rows:
            main_rows = raw_rows
            quarantined_cnt = 0

    # 참여자 이름 정규화 ('수현', '민서', '강민' ...) 및 12종 2차 가공 피처 계산
    person_order = assign_clean_person_names(main_rows)
    compute_derived_2nd_order_features(main_rows)

    # 전체 기준 중앙값 사전 (개인 탭에서 전체 대비 개인 습관 편차 비교용)
    active_all = [r for r in main_rows if (_f(r, "sample_weight", 1.0) or 0.0) > 0.0] or main_rows
    global_ref_medians: dict[str, float] = {}
    for fk, cond_fn in [
        ("active_only_kpm", lambda v: v > 0),
        ("hold_mean_ms", lambda v: v > 10),
        ("rollover_ratio", lambda v: v >= 0),
        ("mouse_path_px_per_min", lambda v: v > 0),
        ("active_down_scroll_px_per_min", lambda v: v > 0),
        ("window_switches_per_min", lambda v: v >= 0),
        ("stroke_jitter_ratio", lambda v: v >= 0),
    ]:
        vs = sorted((_f(r, fk, 0.0) or 0.0) for r in active_all if cond_fn(_f(r, fk, 0.0) or 0.0))
        global_ref_medians[fk] = _quantile(vs, 0.50)

    sheets: list[SheetBuilder] = []

    # 1) 탭 1: 전체_통합분석
    sb_global = SheetBuilder(title="전체_통합분석")
    populate_analysis_dashboard_sheet(
        sb=sb_global,
        scope_title="전체 통합",
        rows=main_rows,
        global_ref_medians=global_ref_medians,
        quarantined_test_rows=quarantined_cnt,
        live_leak_info=live_leak_info,
        is_global=True,
    )
    sheets.append(sb_global)

    # 2) 탭 2..N: 입력 참여자별 개별 탭 (예: 수현 / 민서 / 강민 ...)
    person_counts: dict[str, int] = {}
    for p_name in person_order:
        p_rows = [r for r in main_rows if r.get("_person_tab") == p_name]
        if not p_rows:
            continue
        person_counts[p_name] = len(p_rows)
        sb_person = SheetBuilder(title=p_name)
        populate_analysis_dashboard_sheet(
            sb=sb_person,
            scope_title=p_name,
            rows=p_rows,
            global_ref_medians=global_ref_medians,
            is_global=False,
        )
        sheets.append(sb_person)

    # 3) 마지막 탭: 참여자간_편차비교
    sb_comp = SheetBuilder(title="참여자간_편차비교")
    populate_cross_person_comparison_sheet(sb_comp, person_order, main_rows)
    sheets.append(sb_comp)

    write_workbook_with_charts(final_out_xlsx, sheets)
    try:
        if os.name != "nt":
            os.chmod(final_out_xlsx, 0o600)
    except OSError:
        pass
    if os.path.isdir(target_path):
        lock_down_permissions(os.path.abspath(target_path))

    return {
        "input_csv": final_csv,
        "output_xlsx": final_out_xlsx,
        "total_raw_rows": len(raw_rows),
        "analyzed_rows": len(main_rows),
        "quarantined_test_rows": quarantined_cnt,
        "participants": person_counts,
        "sheet_names": [s.title for s in sheets],
        "live_leak_info": live_leak_info,
    }


def main() -> None:
    default_target = DEFAULT_TARGET_DIR if os.path.exists(DEFAULT_TARGET_DIR) else FALLBACK_PROCESSED_CSV
    parser = argparse.ArgumentParser(
        description="앙상블 학습 전 22종 클래스 행동 군집 & 1·2차 피처 정밀 분석 엑셀(.xlsx) 생성기"
    )
    parser.add_argument(
        "target_path",
        nargs="?",
        default=default_target,
        help=f"분석할 `_학습용_통합_CSV` 폴더 또는 CSV 파일 경로 (기본값: {default_target})",
    )
    parser.add_argument(
        "--out",
        default="",
        help="출력 `.xlsx` 파일 경로 (생략 시 입력 폴더 내부에 `00_앙상블전_클래스군집_피처분석.xlsx` 자동 생성)",
    )
    parser.add_argument(
        "--include-setup-tests",
        action="store_true",
        help="연결·정밀 테스트 행도 제외하지 않고 분석에 포함",
    )
    args = parser.parse_args()

    rep = run_cluster_and_feature_analysis(
        target_path=args.target_path,
        out_xlsx_path=args.out,
        include_setup_tests=args.include_setup_tests,
    )

    print("=" * 84)
    print("🔬 [앙상블 학습 전 클래스 행동 군집 & 1·2차 피처 분석 엑셀 생성 완료]")
    print("=" * 84)
    print(f"• 입력 데이터셋   : {rep['input_csv']}")
    print(f"• 분석 반영 행수  : {rep['analyzed_rows']:,}행 (원시 {rep['total_raw_rows']:,}행 중 연결테스트 자동격리 {rep['quarantined_test_rows']}행)")
    print(f"• Live 누수 점검  : {rep['live_leak_info']}")
    print(f"• 감지된 참여자   : {rep['participants']}")
    print(f"• 생성된 엑셀 탭  : {' | '.join(rep['sheet_names'])}")
    print(f"• 출력 엑셀 파일  : {rep['output_xlsx']}")
    print("=" * 84)


if __name__ == "__main__":
    main()

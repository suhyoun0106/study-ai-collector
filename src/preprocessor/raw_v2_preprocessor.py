#!/usr/bin/env python3
"""
공부시간 측정 AI 앱 (v2) — 로우데이터 전처리기 (raw_v2_preprocessor.py)

명세 기준:
  - docs/03_3_데이터_전처리.md (가변 행 분할, 분당 정규화, 15~30분 장기 맥락, IBeam Z자 스윕, 복귀 마우스)
  - docs/03_4_데이터_라벨링.md (오프라인 AI 라벨러 Teacher 전용 원본 문맥·설문 치트키 부착 & Student 무누수 분리)

핵심 역할:
  `data/raw/` 하위(중첩 참여자 폴더 포함)의 v2 원시 세션 폴더(`0_session_meta.json` + `1~4_*.csv` + 선택적 `5_survey_hints.jsonl`)를 읽어
  오프라인 AI 라벨러(`Teacher`), 이원화 결정트리(`Model_Final` / `Model_Live`), 사전 데이터 분석기(`preprocessed_analyzer_v2.py`)에 투입할
  **가변 행(4~30초 Segment) 단위 정형 표(CSV)**를 생성합니다.

출력 파일 이원화 규격:
  1. 마스터 전처리표 (`segments_v2_all_sessions.csv` / 단일 세션 `preprocessed_segments_final.csv`):
     - AI 라벨러(`Teacher`) + 사후 확정 결정트리(`Model_Final`) + 사전 분석기 공용
     - [식별자 6종] + [현재·과거 물리 피처] + [미래 참조 물리 피처 `FUTURE_LEAD_COLUMNS`] + [AI 라벨러 전용 문맥·설문 `TEACHER_LABELING_COLUMNS`]
     - ※ `Model_Final` 결정트리 학습 시에는 `ID_META_COLUMNS + TEACHER_LABELING_COLUMNS`만 제외하면 순수 물리 X 행렬 완성!
  2. 실시간 결정트리 전용 무누수 표 (`segments_v2_live_only.csv` / 단일 세션 `preprocessed_segments_live.csv`):
     - `Model_Live` (실시간 0초 예측 결정트리) 전용
     - `FUTURE_LEAD_COLUMNS`(모든 미래 참조 피처)와 `TEACHER_LABELING_COLUMNS`(모든 문자열·도메인·설문 치트키)를 100% 제거하여
       데이터 누수(Data Leakage) 및 사생활 문자열 의존도를 원천 차단!

실행 예시:
  # 1) 전체 세션 일괄 전처리 (기본: 5분 연결 테스트 제외, 본수집 세션만 병합)
  python3 src/preprocessor/raw_v2_preprocessor.py --save-per-session --export-live-csv

  # 2) 특정 단일 세션 폴더만 전처리하여 해당 폴더 내부에 바로 저장
  python3 src/preprocessor/raw_v2_preprocessor.py --session-dir "data/raw/12_51수현_91e69deb/raw_..." --save-in-session-dir
"""

from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict, deque
import csv
from dataclasses import dataclass, field
import json
import math
import os
import statistics
import sys
from typing import Any

PREPROCESSOR_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(PREPROCESSOR_DIR, "..", ".."))
if PREPROCESSOR_DIR not in sys.path:
    sys.path.insert(0, PREPROCESSOR_DIR)

from app_group_map import WORK_CONVERGENCE_GROUPS, lookup_app_group

DEFAULT_RAW_DIR = os.path.join(PROJECT_ROOT, "data", "raw")
DEFAULT_OUT_CSV = os.path.join(
    PROJECT_ROOT, "data", "processed", "segments_v2_all_sessions.csv"
)
DEFAULT_LIVE_ONLY_CSV = os.path.join(
    PROJECT_ROOT, "data", "processed", "segments_v2_live_only.csv"
)
DEFAULT_PER_SESSION_DIR = os.path.join(
    PROJECT_ROOT, "data", "processed", "sessions_v2"
)

# =====================================================================
# 전처리 하이퍼파라미터 상수 (docs/03_3_데이터_전처리.md 기준)
# =====================================================================
MAX_SEGMENT_SEC = 30.0              # 단일 활성창 최대 행 길이(초, 4~30초 가변 행)
MIN_TAIL_MERGE_SEC = 4.0            # 동일 창 분할 시 최소 보장 청크 길이(초)
BRIEF_SWITCH_MAX_SEC = 3.0          # 초단기 스침 창 전환 임계값(초)
HOPPING_RUN_MIN_COUNT = 3           # 미복귀 연속 ≤3초 전환 시 '창 표류 행' 최소 횟수
STROKE_PAUSE_SPLIT_SEC = 0.12       # 마우스 1획(Stroke) 분리 정지 임계값 (120ms)
CLICK_OVERSHOOT_WIN_SEC = 0.20      # 클릭 직전 오버슈팅 검사 창 (200ms)
BROWSER_TABBAR_HEIGHT_PX = 42.0     # 브라우저 최상단 탭바·주소창 클릭 감지 높이 (0~42px)
IDLE_BLOCK_MIN_SEC = 30.0           # 연속 무입력 블록 추적 최소 길이 (30초 미만은 흡수, 30초~5분 판별)
LONG_OFFLINE_GATE_SEC = 300.0       # 앞단 예외 게이트 장기 무입력 임계값 (5분 = 300초)
CONTEXT_WINDOW_SEC = 60.0           # 전후 단기 맥락 요약 창 (60초)
SLOPE_HORIZON_SEC = 300.0           # 전후 5분 타속·피로 기울기 및 단기 복귀 참조 창 (5분 = 300초)
CONVERGENCE_10M_SEC = 600.0         # Model_Final 장기 본업 복귀 수렴 창 (10분 = 600초)
WORK_ACTIVE_15M_SEC = 900.0         # 직전 15분 본업 창+유효 입력 비율 참조 창 (15분 = 900초)
WORK_ELAPSED_MAX_SEC = 1800.0       # 마지막 본업 창 이후 경과 시간 클리핑 상한 (30분 = 1800초)
DWELL_MAX_SEC = 3600.0              # 동일 창 그룹 / 미디어 연속 체류 시간 상한 (60분 = 3600초)

# =====================================================================
# 결정트리(Student) vs AI 라벨러(Teacher) vs 미래 참조 컬럼 엄격 분리 상수
# =====================================================================

# 1) 행 식별자 및 원본 앱 문자열 (결정트리 학습 입력 X에서 제외)
ID_META_COLUMNS: tuple[str, ...] = (
    "session_id",
    "segment_idx",
    "seg_start_sec",
    "seg_end_sec",
    "app_id",
    "app_name",
)

# 2) 미래 시점(t > seg_end_sec)을 참조하는 피처 목록
#    -> Model_Final 및 오프라인 AI 라벨링에서는 100% 활용하되,
#       Model_Live(실시간 0초 예측)에서는 미래 데이터 누수 방지를 위해 완전 제거!
FUTURE_LEAD_COLUMNS: tuple[str, ...] = (
    "next60_kpm",
    "next60_hold_mean_ms",
    "next60_active_sec_ratio",
    "next60_scroll_px_per_min",
    "next60_click_per_min",
    "next60_app_switches_per_min",
    "next60_work_app_ratio",
    "next60_copy_paste_per_min",
    "return_to_work_within_5m",
    "return_to_work_within_10m",
    "converged_paste_within_5m",
    "media_typing_alternation_10m",
    "next_5m_max_kpm",
    "total_idle_run_sec",
    "resume_3s_immediate",
    "post_idle_60s_kpm",
    "post_idle_left_work_app",
    "post_idle_mouse_first_flag",
    "post_idle_mouse_jitter",
)

# 3) 오프라인 AI 라벨러(Teacher) 및 사전 분석기 전용 원본 문맥·동적 설문 봉투 컬럼 목록 (고정 16개)
#    -> 수집기 질문지(최초/사전/사후 문항 수·이름)가 어떻게 바뀌어도 컬럼 구조는 영구 불변!
#    -> 실전 배포되는 Student 결정트리(Model_Live / Model_Final 모두)의 입력 X에는 절대 넣지 않음!
TEACHER_LABELING_COLUMNS: tuple[str, ...] = (
    "teacher_url_domain",
    "teacher_url_path_depth1",
    "teacher_all_domains_in_seg",
    "teacher_sanitized_title",
    "teacher_doc_ext",
    "teacher_focused_ui_role",
    "teacher_is_incognito",
    "teacher_window_intent",
    "subject_nickname",
    "is_setup_test",
    "teacher_gap_label",
    "teacher_profile_json",
    "teacher_pre_survey_json",
    "teacher_post_survey_json",
    "teacher_survey_summary",
    "teacher_extra_meta_json",
)

# AI 라벨러가 사후 부착할 타겟/가중치/감사(Audit) 예약 컬럼명 (결정트리 입력 X 자동 제외용)
TARGET_WEIGHT_COLUMNS: tuple[str, ...] = (
    "stage1_rule_class",
    "stage1_rule_weight",
    "stage1_needs_ai",
    "stage1_rule_tag",
    "label_source",
    "ai_confidence",
    "activity_class",
    "sample_weight",
    "uncertain_reason",
)


# =====================================================================
# 내부 이벤트 데이터 구조체
# =====================================================================

@dataclass(slots=True)
class KeyStrokeItem:
    t_sec: float
    key_token: str
    hand_zone: str
    ime_lang: str
    hold_ms: float | None       # key_up 매칭 성공 시 Hold Time(ms)
    flight_ms: float | None     # 직전 타건과의 Flight Time(ms, 5초 이내 연속 타건만)
    is_rollover: int            # 직전 키 key_up 전에 눌렸으면 1
    is_char_key: int            # 일반 타이핑 키(ALPHA/DIGIT/CODE_SYM/PUNCT/Space) 여부
    is_delete_key: int          # Backspace / ForwardDelete / Cmd_Z 여부
    is_del_burst_start: int     # 3연속 이상 삭제 버스트 시작점이면 1
    chars_before_enter: int     # Enter 타건일 때 직전 누적 글자 타수 (아니면 -1)


@dataclass(slots=True)
class MouseStrokeItem:
    t_start: float
    t_end: float
    t_mid: float
    path_px: float
    net_disp_px: float
    straightness: float         # net_disp_px / path_px (0~1)
    jitter_ratio: float         # 연속 속도벡터 내적 < 0 비율 (0~1)
    mean_jerk_scaled: float     # 평균 저크 스케일 값


@dataclass(slots=True)
class ClickDragItem:
    t_sec: float
    button: str                 # "left" | "right" | "other"
    button_num: int
    hold_ms: float
    drag_px: float
    is_drag: int                # 좌클릭 이동경로 >= 10px 이면 1 (물리 드래그)
    is_overshoot: int           # 클릭 직전 200ms 내 방향 반전 시 1
    cursor_x: float
    cursor_y: float


@dataclass(slots=True)
class ScrollItem:
    t_sec: float
    active_down_px: float       # 능동 하향 스크롤(px)
    active_up_px: float         # 능동 상향 되읽기 스크롤(px)
    momentum_px: float          # 수학적 감쇠 복원 관성 스크롤(px)


@dataclass(slots=True)
class IdleBlockInfo:
    g0: float
    g1: float
    resume_3s_immediate: int    # 1: 3초 내 즉각 타건, 0: 미타건, -1: 세션 종료까지 무입력
    mouse_first_flag: int       # 1: 복귀 첫 동작이 타건보다 마우스 흔들기 먼저, 0: 아님, -1: 미복귀
    recovery_jitter: float | None  # 복귀 직후 5초간 마우스 1획 평균 지터율


@dataclass(slots=True)
class WindowSpan:
    t_start: float
    t_end: float
    app_id: str
    app_name: str
    app_group_tag: str
    win_x: float
    win_y: float
    win_w: float
    win_h: float
    is_fullscreen: int
    is_elevated_window: int = 0
    # (스침 시작 시각, 복사 동반 여부) 리스트 — 60초 분할 시 정확한 시간대 청크에 귀속
    brief_events: list[tuple[float, int]] = field(default_factory=list)
    is_hopping: int = 0

    @property
    def brief_switch_cnt(self) -> int:
        return len(self.brief_events)

    @property
    def brief_copy_in_other(self) -> int:
        return 1 if any(cp == 1 for _, cp in self.brief_events) else 0


# =====================================================================
# 유틸리티 함수
# =====================================================================

def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return default


def _fmt_num(val: float | None, digits: int = 3) -> str:
    if val is None or (isinstance(val, float) and (math.isnan(val) or math.isinf(val))):
        return ""
    return f"{round(val, digits)}"


def _slice_by_time(times: list[float], items: list[Any], t0: float, t1: float) -> list[Any]:
    lo = bisect_left(times, t0)
    hi = bisect_right(times, t1)
    return items[lo:hi]


def _to_rel_sec(ts_ns: int, ep_ms: int, start_ns: int, start_ep_ms: int) -> float:
    if start_ns > 0 and ts_ns > 0:
        rel = (ts_ns - start_ns) / 1e9
        if -60.0 <= rel <= 86400.0:
            return max(0.0, rel)
    if start_ep_ms > 0 and ep_ms > 0:
        return max(0.0, (ep_ms - start_ep_ms) / 1000.0)
    return 0.0


def get_student_feature_columns(headers: list[str], mode: str = "final") -> list[str]:
    """
    결정트리(LightGBM)에 실제 입력 X로 넣을 순수 피처 컬럼 목록만 반환합니다.
      - mode="final": ID_META + TEACHER_LABELING + TARGET_WEIGHT 제외 (미래 물리 피처 포함)
      - mode="live" : 위 제외 항목 + FUTURE_LEAD_COLUMNS까지 모두 제외 (실시간 0초 무누수)
    """
    exclude = set(ID_META_COLUMNS) | set(TEACHER_LABELING_COLUMNS) | set(TARGET_WEIGHT_COLUMNS)
    if mode.lower() == "live":
        exclude |= set(FUTURE_LEAD_COLUMNS)
    return [h for h in headers if h not in exclude]


# =====================================================================
# Step 1: 원시 4-CSV 로드 및 물리 이벤트 선계산
# =====================================================================

CHAR_TOKENS = frozenset({"ALPHA", "DIGIT", "NUMPAD_DIGIT", "CODE_SYM", "PUNCT", "Space"})
DELETE_TOKENS = frozenset({"Backspace", "ForwardDelete", "Primary_Z", "Cmd_Z"})
COPY_TOKENS = frozenset({"Primary_C", "Primary_X", "Cmd_C", "Cmd_X"})
PASTE_TOKENS = frozenset({"Primary_V", "Cmd_V"})
SAVE_TOKENS = frozenset({"Primary_S", "Cmd_S"})
ENTER_TOKENS = frozenset({"Enter", "NumpadEnter"})
SHORTCUT_PREFIXES = ("Primary_", "Cmd_", "Ctrl_")
MOD_ONLY_PREFIX = "Mod_"
EXPLICIT_TAB_PAGE_TOKENS = frozenset(
    {
        # 맥·윈도우 공통 OS 중립 토큰
        "Primary_T",
        "Primary_W",
        "Primary_R",
        "Tab_Switch",
        "Nav_Back",
        "Nav_Forward",
        # 구 macOS 전용 세션 하위 호환 토큰
        "Cmd_T",
        "Cmd_W",
        "Cmd_R",
        "Ctrl_Tab",
        "Cmd_Opt_Arrow",
        "Cmd_LBracket",
        "Cmd_RBracket",
        "Cmd_NavArrow",
    }
)


def _is_tab_or_page_shortcut(tok: str, zone: str, mod_val: int, is_mod_mask: bool) -> bool:
    """
    문자열 열람 없이 순수 키 토큰·조합키 비트만으로 브라우저 탭 전환·생성·닫기·뒤로가기를 판별합니다.
    """
    if tok in EXPLICIT_TAB_PAGE_TOKENS:
        return True
    if is_mod_mask:
        shift_on = bool(mod_val & 1)
        prim_on = bool(mod_val & 2)
        alt_on = bool(mod_val & 4)
        sec_on = bool(mod_val & 8)
    else:
        shift_on = bool(mod_val & 0x00020000)
        prim_on = bool(mod_val & 0x00100000)
        alt_on = bool(mod_val & 0x00080000)
        sec_on = bool(mod_val & 0x00040000)

    if tok == "Cmd_Tab" and sec_on and not prim_on:
        return True
    if tok in ("Cmd_Other", "Primary_Other") and prim_on and alt_on and zone in ("Other", "Nav_Arrow"):
        return True
    if tok in ("Cmd_Other", "Primary_Other") and prim_on and not shift_on and not alt_on and zone == "R_top":
        return True
    return False


def parse_keyboard_stream(
    csv_path: str, start_ns: int, start_ep_ms: int
) -> tuple[list[float], list[KeyStrokeItem], list[float], list[float], int]:
    """
    1_keyboard_events.csv를 읽어 key_down ↔ key_up 매칭(Hold Time), Flight Time,
    Rollover, 3연속 삭제 버스트, Enter당 타수, Enter 시각, 탭·페이지 이동 단축키 시각을 선계산합니다.
    """
    if not os.path.isfile(csv_path):
        return [], [], [], [], 0

    raw_rows: list[tuple[float, str, str, str, int, str, int, bool]] = []
    autorepeat_total = 0
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        has_mod_mask = "mod_mask" in (reader.fieldnames or [])
        for row in reader:
            if _safe_int(row.get("is_secure_input"), 0) == 1:
                continue  # 보안 입력창 구간 Hands-Off
            ts_ns = _safe_int(row.get("timestamp_ns"), 0)
            ep_ms = _safe_int(row.get("epoch_ms"), 0)
            t_sec = _to_rel_sec(ts_ns, ep_ms, start_ns, start_ep_ms)
            ev_type = (row.get("event_type") or "").strip()
            tok = (row.get("key_token") or "").strip()
            zone = (row.get("hand_zone") or "").strip()
            autorep = _safe_int(row.get("is_autorepeat"), 0)
            mod_val = (
                _safe_int(row.get("mod_mask"), 0)
                if has_mod_mask
                else _safe_int(row.get("modifier_flags"), 0)
            )
            ime = (row.get("ime_language") or "").strip()
            if autorep == 1 and ev_type == "key_down":
                autorepeat_total += 1
                continue
            if ev_type in ("key_down", "key_up") and not tok.startswith(MOD_ONLY_PREFIX):
                raw_rows.append((t_sec, ev_type, tok, zone, autorep, ime, mod_val, has_mod_mask))

    key_strokes: list[KeyStrokeItem] = []
    tab_shortcut_times: list[float] = []
    enter_times: list[float] = []
    pending_exact: dict[tuple[str, str], deque[int]] = defaultdict(deque)
    pending_zone: dict[str, deque[int]] = defaultdict(deque)

    prev_down_t: float | None = None
    max_active_up_t: float = -1.0
    pending_down_indices: set[int] = set()
    chars_since_enter = 0
    del_streak = 0

    for t_sec, ev_type, tok, zone, _autorep, ime, mod_val, is_mm in raw_rows:
        if ev_type == "key_down":
            flight_ms: float | None = None
            if prev_down_t is not None:
                dt_ms = (t_sec - prev_down_t) * 1000.0
                if 0.0 <= dt_ms <= 5000.0:
                    flight_ms = dt_ms

            stale = [idx for idx in pending_down_indices if (t_sec - key_strokes[idx].t_sec) > 2.0]
            for idx in stale:
                pending_down_indices.discard(idx)
            is_rollover = 1 if (len(pending_down_indices) > 0 or t_sec < max_active_up_t) else 0

            is_char = 1 if tok in CHAR_TOKENS else 0
            is_del = 1 if tok in DELETE_TOKENS else 0

            if is_del:
                del_streak += 1
            elif is_char or tok in ENTER_TOKENS:
                del_streak = 0

            is_del_burst_start = 1 if del_streak == 3 else 0

            c_before_enter = -1
            if tok in ENTER_TOKENS:
                c_before_enter = chars_since_enter
                chars_since_enter = 0
                enter_times.append(t_sec)
            elif is_char:
                chars_since_enter += 1

            if _is_tab_or_page_shortcut(tok, zone, mod_val, is_mm):
                tab_shortcut_times.append(t_sec)

            idx = len(key_strokes)
            key_strokes.append(
                KeyStrokeItem(
                    t_sec=t_sec,
                    key_token=tok,
                    hand_zone=zone,
                    ime_lang=ime,
                    hold_ms=None,
                    flight_ms=flight_ms,
                    is_rollover=is_rollover,
                    is_char_key=is_char,
                    is_delete_key=is_del,
                    is_del_burst_start=is_del_burst_start,
                    chars_before_enter=c_before_enter,
                )
            )
            pending_exact[(tok, zone)].append(idx)
            pending_zone[zone].append(idx)
            pending_down_indices.add(idx)
            prev_down_t = t_sec

        elif ev_type == "key_up":
            matched_idx: int | None = None
            q_ex = pending_exact.get((tok, zone))
            while q_ex:
                cand = q_ex.popleft()
                if cand in pending_down_indices and 0.0 <= (t_sec - key_strokes[cand].t_sec) <= 2.0:
                    matched_idx = cand
                    break

            if matched_idx is None:
                q_zn = pending_zone.get(zone)
                while q_zn:
                    cand = q_zn.popleft()
                    if cand in pending_down_indices and 0.0 <= (t_sec - key_strokes[cand].t_sec) <= 2.0:
                        matched_idx = cand
                        break

            if matched_idx is not None:
                pending_down_indices.discard(matched_idx)
                hold_ms = (t_sec - key_strokes[matched_idx].t_sec) * 1000.0
                if 3.0 <= hold_ms <= 2000.0:
                    key_strokes[matched_idx].hold_ms = hold_ms
            if t_sec > max_active_up_t:
                max_active_up_t = t_sec

    ks_times = [k.t_sec for k in key_strokes]
    return ks_times, key_strokes, tab_shortcut_times, enter_times, autorepeat_total


def _finalize_stroke(pts: list[tuple[float, float, float, float, float]]) -> MouseStrokeItem | None:
    """
    마우스 1획 포인트 배열 [(t_sec, cx, cy, rdx, rdy), ...]로부터
    직진성(Straightness), 지터(내적<0 반전율), 저크(Jerk)를 계산합니다.
    """
    if len(pts) < 3:
        return None
    t0 = pts[0][0]
    t1 = pts[-1][0]
    if t1 - t0 <= 0.005:
        return None

    step_vecs: list[tuple[float, float, float]] = []
    path_px = 0.0
    dot_neg_cnt = 0
    dot_valid_cnt = 0
    prev_dx = 0.0
    prev_dy = 0.0
    has_prev_vec = False

    for i in range(1, len(pts)):
        dt = pts[i][0] - pts[i - 1][0]
        if dt <= 1e-6:
            continue
        dx = pts[i][3]
        dy = pts[i][4]
        if dx == 0.0 and dy == 0.0:
            dx = pts[i][1] - pts[i - 1][1]
            dy = pts[i][2] - pts[i - 1][2]
        seg_len = math.hypot(dx, dy)
        if seg_len <= 0.01:
            continue
        path_px += seg_len
        if has_prev_vec:
            dot_valid_cnt += 1
            if (prev_dx * dx + prev_dy * dy) < 0.0:
                dot_neg_cnt += 1
        prev_dx, prev_dy = dx, dy
        has_prev_vec = True
        step_vecs.append((dx / dt, dy / dt, dt))

    if path_px < 5.0 or len(step_vecs) < 2:
        return None

    net_disp = math.hypot(pts[-1][1] - pts[0][1], pts[-1][2] - pts[0][2])
    straightness = min(1.0, net_disp / path_px)
    jitter_ratio = (dot_neg_cnt / dot_valid_cnt) if dot_valid_cnt > 0 else 0.0

    accels: list[tuple[float, float]] = []
    for i in range(1, len(step_vecs)):
        dvx = step_vecs[i][0] - step_vecs[i - 1][0]
        dvy = step_vecs[i][1] - step_vecs[i - 1][1]
        dt_m = max(0.004, 0.5 * (step_vecs[i][2] + step_vecs[i - 1][2]))
        accels.append((math.hypot(dvx, dvy) / dt_m, dt_m))

    jerk_vals: list[float] = []
    for i in range(1, len(accels)):
        da = abs(accels[i][0] - accels[i - 1][0])
        dt_a = max(0.004, 0.5 * (accels[i][1] + accels[i - 1][1]))
        jerk_vals.append((da / dt_a) * 1e-5)

    mean_jerk = statistics.fmean(jerk_vals) if jerk_vals else 0.0
    return MouseStrokeItem(
        t_start=t0,
        t_end=t1,
        t_mid=0.5 * (t0 + t1),
        path_px=path_px,
        net_disp_px=net_disp,
        straightness=straightness,
        jitter_ratio=jitter_ratio,
        mean_jerk_scaled=mean_jerk,
    )


def parse_mouse_stream(
    csv_path: str, start_ns: int, start_ep_ms: int
) -> dict[str, Any]:
    """
    2_mouse_events.csv를 읽어 마우스 1획(Stroke), 클릭·물리드래그·오버슈팅,
    관성 분리 스크롤, 커서 형태, 시간 기준 IBeam 체류 스팬, IBeam Z자 정독 스윕,
    좌우 스와이프/측면 4·5번 버튼을 선계산합니다.
    """
    empty_res: dict[str, Any] = {
        "stroke_times": [],
        "strokes": [],
        "click_times": [],
        "clicks": [],
        "scroll_times": [],
        "scrolls": [],
        "cursor_sample_times": [],
        "cursor_shapes": [],
        "ibeam_state_changes": [],
        "z_sweep_times": [],
        "nav_mouse_times": [],
        "human_mouse_times": [],
        "max_t_sec": 0.0,
    }
    if not os.path.isfile(csv_path):
        return empty_res

    strokes: list[MouseStrokeItem] = []
    clicks: list[ClickDragItem] = []
    scrolls: list[ScrollItem] = []
    cursor_sample_times: list[float] = []
    cursor_shapes: list[str] = []
    ibeam_state_changes: list[tuple[float, int]] = []
    z_sweep_times: list[float] = []
    nav_mouse_times: list[float] = []
    human_mouse_times: list[float] = []

    cur_stroke_pts: list[tuple[float, float, float, float, float]] = []
    recent_move_pts: deque[tuple[float, float, float]] = deque()
    active_btn_down: dict[str, tuple[float, float, float, float, int]] = {}
    last_swipe_t = -10.0
    last_cursor_sample_t = -1.0
    prev_ibeam_flag: int | None = None
    max_t_sec = 0.0

    # 수학적 관성 스크롤(Momentum Decay) 판정 상태값
    prev_scroll_t = -10.0
    prev_scroll_dy = 0.0
    decay_streak = 0

    # IBeam Z자 정독 스윕(좌→우 수평 추적 직후 좌하단 줄바꿈 복귀) 상태 머신
    z_anchor: tuple[float, float, float] | None = None  # (t_a, x_a, y_a)
    z_right_peak: tuple[float, float, float] | None = None  # (t_r, x_r, y_r)
    last_ibeam_seen_t = -10.0

    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        has_legacy_momentum = "momentum_phase" in (reader.fieldnames or [])
        for row in reader:
            ts_ns = _safe_int(row.get("timestamp_ns"), 0)
            ep_ms = _safe_int(row.get("epoch_ms"), 0)
            t_sec = _to_rel_sec(ts_ns, ep_ms, start_ns, start_ep_ms)
            if t_sec > max_t_sec:
                max_t_sec = t_sec
            ev = (row.get("event_type") or "").strip()
            cx = _safe_float(row.get("cursor_x"), 0.0)
            cy = _safe_float(row.get("cursor_y"), 0.0)
            rdx = _safe_float(row.get("raw_dx"), 0.0)
            rdy = _safe_float(row.get("raw_dy"), 0.0)
            c_shape = (row.get("cursor_shape") or "Arrow").strip()
            is_ib = 1 if "IBeam" in c_shape else 0
            if is_ib == 1:
                last_ibeam_seen_t = t_sec
            if prev_ibeam_flag is None or is_ib != prev_ibeam_flag:
                ibeam_state_changes.append((t_sec, is_ib))
                prev_ibeam_flag = is_ib

            scroll_unit = _safe_int(
                row.get("scroll_unit_type", row.get("is_continuous_device")), 0
            )

            is_momentum_scroll = False
            if ev == "scroll":
                s_dy_probe = _safe_float(row.get("scroll_px_dy"), 0.0)
                if s_dy_probe == 0.0:
                    s_dy_probe = _safe_float(row.get("scroll_line_dy"), 0.0) * 20.0
                if has_legacy_momentum:
                    is_momentum_scroll = _safe_int(row.get("momentum_phase"), 0) > 0
                elif scroll_unit == 1 and abs(s_dy_probe) > 0.01:
                    dt_sc = t_sec - prev_scroll_t
                    same_dir = (s_dy_probe * prev_scroll_dy) > 0.0
                    if 0.0 < dt_sc <= 0.040 and same_dir and abs(s_dy_probe) <= abs(prev_scroll_dy) * 0.985:
                        decay_streak += 1
                    else:
                        decay_streak = 0
                    is_momentum_scroll = decay_streak >= 2
                prev_scroll_t = t_sec
                prev_scroll_dy = s_dy_probe

            if (t_sec - last_cursor_sample_t) >= 0.10:
                cursor_sample_times.append(t_sec)
                cursor_shapes.append(c_shape)
                last_cursor_sample_t = t_sec

            if ev not in ("ui_entered", "ui_exited") and not (ev == "scroll" and is_momentum_scroll):
                if not human_mouse_times or (t_sec - human_mouse_times[-1]) >= 0.05:
                    human_mouse_times.append(t_sec)

            if ev in ("move", "left_drag", "right_drag", "other_drag"):
                if cur_stroke_pts and (t_sec - cur_stroke_pts[-1][0]) >= STROKE_PAUSE_SPLIT_SEC:
                    st = _finalize_stroke(cur_stroke_pts)
                    if st is not None:
                        strokes.append(st)
                    cur_stroke_pts = []
                cur_stroke_pts.append((t_sec, cx, cy, rdx, rdy))

                recent_move_pts.append((t_sec, cx, cy))
                while recent_move_pts and (t_sec - recent_move_pts[0][0]) > 0.25:
                    recent_move_pts.popleft()

                if ev == "left_drag" and "left" in active_btn_down:
                    bt0, bx0, by0, acc_px, bnum = active_btn_down["left"]
                    step_d = math.hypot(rdx, rdy) if (rdx != 0.0 or rdy != 0.0) else math.hypot(cx - bx0, cy - by0)
                    active_btn_down["left"] = (bt0, cx, cy, acc_px + step_d, bnum)

                # IBeam Z자 스윕 감지 (최근 0.3초 이내 IBeam 문맥 유지 중 좌→우 45px+ 이동 직후 좌하단 복귀)
                if (t_sec - last_ibeam_seen_t) <= 0.30:
                    if z_anchor is None:
                        z_anchor = (t_sec, cx, cy)
                        z_right_peak = (t_sec, cx, cy)
                    else:
                        ta, xa, ya = z_anchor
                        tr, xr, yr = z_right_peak if z_right_peak is not None else z_anchor
                        if (t_sec - ta) > 10.0:
                            z_anchor = (t_sec, cx, cy)
                            z_right_peak = (t_sec, cx, cy)
                        elif (xr - xa) >= 45.0 and 0.04 <= (t_sec - tr) <= 2.0:
                            # 우측 끝(xr, yr) 도달 후 좌하단 줄바꿈 복귀 체크
                            if (cx - xr) <= -35.0 and -10.0 <= (cy - yr) <= 150.0:
                                if not z_sweep_times or (t_sec - z_sweep_times[-1]) >= 0.35:
                                    z_sweep_times.append(t_sec)
                                z_anchor = (t_sec, cx, cy)
                                z_right_peak = (t_sec, cx, cy)
                            elif cx > xr and abs(cy - ya) <= 45.0:
                                z_right_peak = (t_sec, cx, cy)
                            elif (t_sec - tr) > 1.8 or abs(cy - yr) > 160.0:
                                z_anchor = (t_sec, cx, cy)
                                z_right_peak = (t_sec, cx, cy)
                        else:
                            if cx < xa or abs(cy - ya) > 45.0:
                                z_anchor = (t_sec, cx, cy)
                                z_right_peak = (t_sec, cx, cy)
                            elif cx > xr:
                                z_right_peak = (t_sec, cx, cy)
                else:
                    if z_anchor is not None and (t_sec - last_ibeam_seen_t) > 1.0:
                        z_anchor = None
                        z_right_peak = None

            elif ev in ("left_down", "right_down", "other_down"):
                if cur_stroke_pts:
                    st = _finalize_stroke(cur_stroke_pts)
                    if st is not None:
                        strokes.append(st)
                    cur_stroke_pts = []

                b_key = "left" if ev == "left_down" else ("right" if ev == "right_down" else "other")
                b_num = _safe_int(row.get("button_number"), 0)

                is_overshoot = 0
                win_pts = [(pt_t, px, py) for (pt_t, px, py) in recent_move_pts if (t_sec - pt_t) <= CLICK_OVERSHOOT_WIN_SEC]
                if len(win_pts) >= 4:
                    mid_i = len(win_pts) // 2
                    v1x = win_pts[mid_i][1] - win_pts[0][1]
                    v1y = win_pts[mid_i][2] - win_pts[0][2]
                    v2x = cx - win_pts[mid_i][1]
                    v2y = cy - win_pts[mid_i][2]
                    if math.hypot(v1x, v1y) >= 4.0 and math.hypot(v2x, v2y) >= 1.5:
                        if (v1x * v2x + v1y * v2y) < 0.0:
                            is_overshoot = 1

                active_btn_down[b_key] = (t_sec, cx, cy, 0.0, (b_num << 1) | is_overshoot)
                if b_key == "other" and b_num in (3, 4):
                    nav_mouse_times.append(t_sec)

            elif ev in ("left_up", "right_up", "other_up"):
                b_key = "left" if ev == "left_up" else ("right" if ev == "right_up" else "other")
                if b_key in active_btn_down:
                    bt0, _bx, _by, drag_px, packed = active_btn_down.pop(b_key)
                    b_num = packed >> 1
                    is_overshoot = packed & 1
                    hold_ms = max(0.0, (t_sec - bt0) * 1000.0)
                    is_drag = 1 if (b_key == "left" and drag_px >= 10.0) else 0
                    clicks.append(
                        ClickDragItem(
                            t_sec=bt0,
                            button=b_key,
                            button_num=b_num,
                            hold_ms=hold_ms,
                            drag_px=drag_px,
                            is_drag=is_drag,
                            is_overshoot=is_overshoot,
                            cursor_x=cx,
                            cursor_y=cy,
                        )
                    )

            elif ev == "scroll":
                s_dy = _safe_float(row.get("scroll_px_dy"), 0.0)
                if s_dy == 0.0:
                    s_dy = _safe_float(row.get("scroll_line_dy"), 0.0) * 20.0
                if abs(s_dy) > 0.01:
                    if is_momentum_scroll:
                        scrolls.append(ScrollItem(t_sec=t_sec, active_down_px=0.0, active_up_px=0.0, momentum_px=abs(s_dy)))
                    elif s_dy < 0.0:
                        scrolls.append(ScrollItem(t_sec=t_sec, active_down_px=abs(s_dy), active_up_px=0.0, momentum_px=0.0))
                    else:
                        scrolls.append(ScrollItem(t_sec=t_sec, active_down_px=0.0, active_up_px=s_dy, momentum_px=0.0))

            elif ev == "swipe":
                if (t_sec - last_swipe_t) >= 0.40:
                    nav_mouse_times.append(t_sec)
                    last_swipe_t = t_sec

    if cur_stroke_pts:
        st = _finalize_stroke(cur_stroke_pts)
        if st is not None:
            strokes.append(st)

    return {
        "stroke_times": [s.t_mid for s in strokes],
        "strokes": strokes,
        "click_times": [c.t_sec for c in clicks],
        "clicks": clicks,
        "scroll_times": [s.t_sec for s in scrolls],
        "scrolls": scrolls,
        "cursor_sample_times": cursor_sample_times,
        "cursor_shapes": cursor_shapes,
        "ibeam_state_changes": ibeam_state_changes,
        "z_sweep_times": z_sweep_times,
        "nav_mouse_times": nav_mouse_times,
        "human_mouse_times": human_mouse_times,
        "max_t_sec": max_t_sec,
    }


def build_ibeam_dwell_intervals(
    ibeam_state_changes: list[tuple[float, int]], session_dur_sec: float
) -> list[tuple[float, float]]:
    """커서 상태 전환 이벤트로부터 시간 기준(Wall-Clock) IBeam 유지 구간 [s0, s1] 리스트를 생성합니다."""
    if not ibeam_state_changes:
        return []
    intervals: list[tuple[float, float]] = []
    for idx, (t_s, flag) in enumerate(ibeam_state_changes):
        if flag != 1:
            continue
        t_e = (
            ibeam_state_changes[idx + 1][0]
            if (idx + 1) < len(ibeam_state_changes)
            else session_dur_sec
        )
        t_s_clamped = max(0.0, min(t_s, session_dur_sec))
        t_e_clamped = max(t_s_clamped, min(t_e, session_dur_sec))
        if t_e_clamped > t_s_clamped:
            intervals.append((t_s_clamped, t_e_clamped))
    return intervals


def parse_window_and_telemetry(
    win_csv: str, tel_csv: str, start_ns: int, start_ep_ms: int
) -> tuple[list[dict[str, Any]], list[float], list[dict[str, Any]]]:
    """
    3_window_context.csv 및 4_system_telemetry.csv를 로드합니다.
    ※ 창 제목(sanitized_title), URL 도메인/경로, 문서 확장자, UI 역할은 오직
       `TEACHER_LABELING_COLUMNS` 생성에만 격리 사용되며 Student 물리 피처 계산에는 일절 개입하지 않습니다.
    """
    win_rows: list[dict[str, Any]] = []
    if os.path.isfile(win_csv):
        with open(win_csv, "r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                ts_ns = _safe_int(row.get("timestamp_ns"), 0)
                ep_ms = _safe_int(row.get("epoch_ms"), 0)
                t_sec = _to_rel_sec(ts_ns, ep_ms, start_ns, start_ep_ms)
                app_id = (row.get("app_id") or row.get("bundle_id") or "").strip().lower()
                app_name = (row.get("app_name") or "").strip()
                win_rows.append(
                    {
                        "t_sec": t_sec,
                        "change_trigger": (row.get("change_trigger") or "").strip(),
                        "app_id": app_id,
                        "app_name": app_name,
                        "app_group_tag": lookup_app_group(app_id, app_name),
                        "win_x": _safe_float(row.get("win_x"), 0.0),
                        "win_y": _safe_float(row.get("win_y"), 0.0),
                        "win_w": _safe_float(row.get("win_w"), 0.0),
                        "win_h": _safe_float(row.get("win_h"), 0.0),
                        "is_fullscreen": _safe_int(row.get("is_fullscreen"), 0),
                        "is_elevated_window": _safe_int(row.get("is_elevated_window"), 0),
                        "is_doc_edited": _safe_int(row.get("is_doc_edited"), 0),
                        "selected_text_char_len": (
                            None
                            if str(row.get("selected_text_char_len") or "").strip().lower() in ("", "nan", "none")
                            else max(0, _safe_int(row.get("selected_text_char_len"), 0))
                        ),
                        # 아래 필드는 오프라인 AI 라벨러(Teacher) 전용 문맥
                        "sanitized_title": (row.get("sanitized_title") or row.get("window_title") or "").strip(),
                        "url_domain": (row.get("url_domain") or "").strip().lower(),
                        "url_path_depth1": (row.get("url_path_depth1") or "").strip(),
                        "doc_ext": (row.get("doc_ext") or "").strip().lower(),
                        "focused_ui_role": (row.get("focused_ui_role") or "").strip(),
                        "is_incognito": _safe_int(row.get("is_incognito"), 0),
                    }
                )

    if not win_rows:
        win_rows.append(
            {
                "t_sec": 0.0,
                "change_trigger": "fallback",
                "app_id": "",
                "app_name": "Unknown",
                "app_group_tag": "UNKNOWN",
                "win_x": 0.0,
                "win_y": 0.0,
                "win_w": 0.0,
                "win_h": 0.0,
                "is_fullscreen": 0,
                "is_elevated_window": 0,
                "is_doc_edited": 0,
                "selected_text_char_len": 0,
                "sanitized_title": "",
                "url_domain": "",
                "url_path_depth1": "",
                "doc_ext": "",
                "focused_ui_role": "",
                "is_incognito": 0,
            }
        )
    win_rows.sort(key=lambda r: r["t_sec"])
    if win_rows[0]["t_sec"] > 0.0:
        first_copy = dict(win_rows[0])
        first_copy["t_sec"] = 0.0
        win_rows.insert(0, first_copy)

    tel_rows: list[dict[str, Any]] = []
    if os.path.isfile(tel_csv):
        prev_clip_seq: int | None = None
        prev_disk_w: int | None = None
        prev_net_rx: int | None = None
        with open(tel_csv, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            has_ram_pct = "ram_used_pct" in (reader.fieldnames or [])
            for row in reader:
                ts_ns = _safe_int(row.get("timestamp_ns"), 0)
                ep_ms = _safe_int(row.get("epoch_ms"), 0)
                t_sec = _to_rel_sec(ts_ns, ep_ms, start_ns, start_ep_ms)
                clip_seq = _safe_int(row.get("clipboard_change_seq"), 0)
                disk_w = _safe_int(row.get("disk_write_bytes"), 0)
                net_rx = _safe_int(row.get("net_rx_bytes"), 0)

                clip_delta = 1 if (prev_clip_seq is not None and clip_seq != prev_clip_seq) else 0
                disk_w_delta = max(0, disk_w - prev_disk_w) if prev_disk_w is not None else 0
                net_rx_delta = max(0, net_rx - prev_net_rx) if prev_net_rx is not None else 0
                prev_clip_seq = clip_seq
                prev_disk_w = disk_w
                prev_net_rx = net_rx

                ram_pct = (
                    _safe_float(row.get("ram_used_pct"), 0.0)
                    if has_ram_pct
                    else min(95.0, 55.0 + _safe_float(row.get("ram_pressure_level"), 0.0) * 20.0)
                )

                tel_rows.append(
                    {
                        "t_sec": t_sec,
                        "sys_cpu_pct": _safe_float(row.get("sys_cpu_user_pct"), 0.0)
                        + _safe_float(row.get("sys_cpu_sys_pct"), 0.0),
                        "front_cpu_pct": _safe_float(row.get("front_app_cpu_pct"), 0.0),
                        "term_cpu_pct": _safe_float(row.get("terminal_tree_cpu_pct"), 0.0),
                        "term_child_cnt": _safe_int(row.get("terminal_child_cnt"), 0),
                        "gpu_util_pct": _safe_float(row.get("gpu_device_util_pct"), 0.0),
                        "video_dec_on": _safe_int(row.get("gpu_video_decoder_active"), 0),
                        "ram_used_pct": ram_pct,
                        "audio_on": _safe_int(row.get("is_audio_output_active"), 0),
                        "clip_changed": clip_delta,
                        "disk_w_kb": disk_w_delta / 1024.0,
                        "net_rx_kb": net_rx_delta / 1024.0,
                        "localhost_on": 1 if (row.get("active_localhost_ports") or "").strip() not in ("", "none", "0") else 0,
                        "fs_event_on": 1 if (row.get("fs_workspace_event") or "none").strip() != "none" else 0,
                    }
                )
    tel_rows.sort(key=lambda r: r["t_sec"])
    tel_times = [r["t_sec"] for r in tel_rows]
    return win_rows, tel_times, tel_rows


# =====================================================================
# Step 2: 가변 행(Segment) 분할 (≤3초 무복붙 병합 / 3연속 미복귀 표류 분리 / 최대 30초 & ≥30초 무입력 경계 정렬)
# =====================================================================

def build_variable_segments(
    win_rows: list[dict[str, Any]],
    session_dur_sec: float,
    ks_times: list[float],
    key_strokes: list[KeyStrokeItem],
    tel_times: list[float],
    tel_rows: list[dict[str, Any]],
    idle_blocks: list[IdleBlockInfo] | None = None,
) -> tuple[list[WindowSpan], list[float]]:
    raw_spans: list[WindowSpan] = []
    all_app_switch_times: list[float] = []

    for r in win_rows:
        t_s = min(r["t_sec"], session_dur_sec)
        app_key = (r["app_id"], r["app_name"])
        if raw_spans and (raw_spans[-1].app_id, raw_spans[-1].app_name) == app_key:
            raw_spans[-1].win_x = r["win_x"]
            raw_spans[-1].win_y = r["win_y"]
            raw_spans[-1].win_w = r["win_w"]
            raw_spans[-1].win_h = r["win_h"]
            raw_spans[-1].is_fullscreen = max(raw_spans[-1].is_fullscreen, r["is_fullscreen"])
            raw_spans[-1].is_elevated_window = max(
                raw_spans[-1].is_elevated_window, r["is_elevated_window"]
            )
            continue
        if raw_spans:
            raw_spans[-1].t_end = max(raw_spans[-1].t_start, t_s)
            all_app_switch_times.append(t_s)
        raw_spans.append(
            WindowSpan(
                t_start=t_s,
                t_end=session_dur_sec,
                app_id=r["app_id"],
                app_name=r["app_name"],
                app_group_tag=r["app_group_tag"],
                win_x=r["win_x"],
                win_y=r["win_y"],
                win_w=r["win_w"],
                win_h=r["win_h"],
                is_fullscreen=r["is_fullscreen"],
                is_elevated_window=r["is_elevated_window"],
            )
        )
    if raw_spans:
        raw_spans[-1].t_end = max(raw_spans[-1].t_start, session_dur_sec)

    raw_spans = [s for s in raw_spans if (s.t_end - s.t_start) > 0.05]
    if not raw_spans:
        return (
            [WindowSpan(0.0, max(1.0, session_dur_sec), "", "Unknown", "UNKNOWN", 0, 0, 0, 0, 0)],
            [],
        )

    def _has_copy_between(t0: float, t1: float) -> int:
        for k in _slice_by_time(ks_times, key_strokes, t0, t1):
            if k.key_token in COPY_TOKENS:
                return 1
        for tr in _slice_by_time(tel_times, tel_rows, t0, t1):
            if tr["clip_changed"] == 1:
                return 1
        return 0

    merged_spans: list[WindowSpan] = []
    i = 0
    n = len(raw_spans)
    while i < n:
        sp = raw_spans[i]
        dur = sp.t_end - sp.t_start
        if dur > BRIEF_SWITCH_MAX_SEC:
            if (
                merged_spans
                and merged_spans[-1].is_hopping == 0
                and (merged_spans[-1].app_id, merged_spans[-1].app_name) == (sp.app_id, sp.app_name)
            ):
                merged_spans[-1].t_end = sp.t_end
                merged_spans[-1].brief_events.extend(sp.brief_events)
            else:
                merged_spans.append(sp)
            i += 1
            continue

        j = i
        while j < n and (raw_spans[j].t_end - raw_spans[j].t_start) <= BRIEF_SWITCH_MAX_SEC:
            j += 1
        brief_run = raw_spans[i:j]
        run_cnt = len(brief_run)
        t_run_s = brief_run[0].t_start
        t_run_e = brief_run[-1].t_end
        ev_tuples = [(b.t_start, _has_copy_between(b.t_start, b.t_end)) for b in brief_run]

        prev_app = (
            (merged_spans[-1].app_id, merged_spans[-1].app_name)
            if (merged_spans and merged_spans[-1].is_hopping == 0)
            else None
        )
        next_app = (
            (raw_spans[j].app_id, raw_spans[j].app_name)
            if j < n
            else None
        )
        returned_to_origin = (prev_app is not None and prev_app == next_app)

        if run_cnt >= HOPPING_RUN_MIN_COUNT and not returned_to_origin:
            dom = max(brief_run, key=lambda x: x.t_end - x.t_start)
            merged_spans.append(
                WindowSpan(
                    t_start=t_run_s,
                    t_end=t_run_e,
                    app_id=dom.app_id,
                    app_name=dom.app_name,
                    app_group_tag=dom.app_group_tag,
                    win_x=dom.win_x,
                    win_y=dom.win_y,
                    win_w=dom.win_w,
                    win_h=dom.win_h,
                    is_fullscreen=dom.is_fullscreen,
                    is_elevated_window=dom.is_elevated_window,
                    brief_events=ev_tuples,
                    is_hopping=1,
                )
            )
        elif returned_to_origin and merged_spans:
            prev_sp = merged_spans[-1]
            nxt_sp = raw_spans[j]
            prev_sp.t_end = nxt_sp.t_end
            prev_sp.brief_events.extend(ev_tuples)
            j += 1
        elif j < n:
            raw_spans[j].t_start = t_run_s
            raw_spans[j].brief_events = ev_tuples + raw_spans[j].brief_events
        elif merged_spans and merged_spans[-1].is_hopping == 0:
            merged_spans[-1].t_end = t_run_e
            merged_spans[-1].brief_events.extend(ev_tuples)
        else:
            dom = brief_run[0]
            dom.t_end = t_run_e
            dom.brief_events = ev_tuples
            merged_spans.append(dom)
        i = j

    # 30초 미만 무입력은 흡수하고, 30초 이상(30초~5분 및 5분+) 무입력 경계는 앞뒤 타이핑과 섞이지 않도록 우선 정렬 분할
    aligned_spans: list[WindowSpan] = []
    for sp in merged_spans:
        if sp.is_hopping == 1 or not idle_blocks:
            aligned_spans.append(sp)
            continue
        cut_pts = [sp.t_start]
        for ib in idle_blocks:
            for pt in (ib.g0, ib.g1):
                if (sp.t_start + MIN_TAIL_MERGE_SEC) <= pt <= (sp.t_end - MIN_TAIL_MERGE_SEC):
                    if (pt - cut_pts[-1]) >= MIN_TAIL_MERGE_SEC:
                        cut_pts.append(pt)
        if (sp.t_end - cut_pts[-1]) < MIN_TAIL_MERGE_SEC and len(cut_pts) > 1:
            cut_pts.pop()
        cut_pts.append(sp.t_end)

        if len(cut_pts) == 2:
            aligned_spans.append(sp)
        else:
            for idx_c in range(len(cut_pts) - 1):
                as0, as1 = cut_pts[idx_c], cut_pts[idx_c + 1]
                sub_b = [
                    (ev_t, cp)
                    for (ev_t, cp) in sp.brief_events
                    if (as0 - 1e-6) <= ev_t < (as1 + (1e-6 if as1 == sp.t_end else 0.0))
                ]
                aligned_spans.append(
                    WindowSpan(
                        t_start=as0,
                        t_end=as1,
                        app_id=sp.app_id,
                        app_name=sp.app_name,
                        app_group_tag=sp.app_group_tag,
                        win_x=sp.win_x,
                        win_y=sp.win_y,
                        win_w=sp.win_w,
                        win_h=sp.win_h,
                        is_fullscreen=sp.is_fullscreen,
                        is_elevated_window=sp.is_elevated_window,
                        brief_events=sub_b,
                        is_hopping=0,
                    )
                )

    final_segments: list[WindowSpan] = []
    for sp in aligned_spans:
        total_len = sp.t_end - sp.t_start
        if total_len <= MAX_SEGMENT_SEC or sp.is_hopping == 1:
            final_segments.append(sp)
            continue

        chunks: list[tuple[float, float]] = []
        cur = sp.t_start
        while (sp.t_end - cur) > MAX_SEGMENT_SEC + 1e-6:
            rem_after_max = sp.t_end - (cur + MAX_SEGMENT_SEC)
            if 0.0 < rem_after_max < MIN_TAIL_MERGE_SEC:
                half_point = cur + 0.5 * (sp.t_end - cur)
                chunks.append((cur, half_point))
                chunks.append((half_point, sp.t_end))
                cur = sp.t_end
                break
            chunks.append((cur, cur + MAX_SEGMENT_SEC))
            cur += MAX_SEGMENT_SEC
        if cur < sp.t_end - 1e-6:
            chunks.append((cur, sp.t_end))

        for cs, ce in chunks:
            sub_briefs = [
                (ev_t, cp)
                for (ev_t, cp) in sp.brief_events
                if (cs - 1e-6) <= ev_t < (ce + (1e-6 if ce == sp.t_end else 0.0))
            ]
            final_segments.append(
                WindowSpan(
                    t_start=cs,
                    t_end=ce,
                    app_id=sp.app_id,
                    app_name=sp.app_name,
                    app_group_tag=sp.app_group_tag,
                    win_x=sp.win_x,
                    win_y=sp.win_y,
                    win_w=sp.win_w,
                    win_h=sp.win_h,
                    is_fullscreen=sp.is_fullscreen,
                    is_elevated_window=sp.is_elevated_window,
                    brief_events=sub_briefs,
                    is_hopping=0,
                )
            )

    return final_segments, all_app_switch_times


# =====================================================================
# Step 3: 시계열 1초 그리드 · 무입력 복귀 마우스 · 장기 맥락 보조 함수
# =====================================================================

def build_human_idle_blocks(
    ks_times: list[float], mouse_data: dict[str, Any], session_dur_sec: float
) -> list[IdleBlockInfo]:
    """
    세션 전체에서 연속 무입력 블록(>=30초; 30초 미만은 흡수)과 복귀 첫 3~5초 물리 반응(타건 vs 마우스 커서 찾기 흔들림)을 선계산합니다.
    """
    hm_times = mouse_data["human_mouse_times"]
    merged_inputs = sorted(ks_times + hm_times)
    if not merged_inputs:
        if session_dur_sec >= IDLE_BLOCK_MIN_SEC:
            return [IdleBlockInfo(0.0, session_dur_sec, -1, -1, None)]
        return []

    blocks: list[IdleBlockInfo] = []
    pts = [0.0] + merged_inputs + [session_dur_sec]
    st_times = mouse_data["stroke_times"]
    strokes = mouse_data["strokes"]

    for idx in range(len(pts) - 1):
        g0, g1 = pts[idx], pts[idx + 1]
        if (g1 - g0) >= IDLE_BLOCK_MIN_SEC:
            if g1 >= session_dur_sec - 0.5:
                blocks.append(IdleBlockInfo(g0, g1, -1, -1, None))
                continue
            k_lo = bisect_left(ks_times, g1 - 0.05)
            first_k = ks_times[k_lo] if (k_lo < len(ks_times) and ks_times[k_lo] <= g1 + 3.0) else None
            m_lo = bisect_left(hm_times, g1 - 0.05)
            first_m = hm_times[m_lo] if (m_lo < len(hm_times) and hm_times[m_lo] <= g1 + 3.0) else None

            imm_key = 1 if first_k is not None else 0
            mouse_first = 1 if (first_m is not None and (first_k is None or first_m < first_k - 0.05)) else 0

            rec_strokes = _slice_by_time(st_times, strokes, g1 - 0.05, min(session_dur_sec, g1 + 5.0))
            rec_jitter = statistics.fmean(s.jitter_ratio for s in rec_strokes) if rec_strokes else 0.0
            blocks.append(IdleBlockInfo(g0, g1, imm_key, mouse_first, rec_jitter))
    return blocks


def build_second_grid_series(
    session_dur_sec: float,
    segments: list[WindowSpan],
    ks_times: list[float],
    key_strokes: list[KeyStrokeItem],
    mouse_data: dict[str, Any],
    tel_times: list[float],
    tel_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """
    장기 맥락(15분 본업 활동률, 미디어 연속 무조작 시간, 전후 5분 피크 타속, 10분 영상↔타이핑 교대)을
    O(1)/O(W) 고속 산출하기 위한 1초 해상도 시계열 배열을 생성합니다.
    """
    n_sec = max(1, int(math.ceil(session_dur_sec)))
    is_work_sec = [0] * n_sec
    has_human_sec = [0] * n_sec
    has_intentional_ctrl_sec = [0] * n_sec
    video_on_sec = [0] * n_sec
    media_on_sec = [0] * n_sec
    char_keys_per_sec = [0] * n_sec
    all_keys_per_sec = [0] * n_sec

    for sp in segments:
        if sp.app_group_tag in WORK_CONVERGENCE_GROUPS:
            s0 = max(0, int(math.floor(sp.t_start)))
            s1 = min(n_sec, int(math.ceil(sp.t_end)))
            for s in range(s0, s1):
                is_work_sec[s] = 1

    for k in key_strokes:
        b = min(n_sec - 1, max(0, int(k.t_sec)))
        has_human_sec[b] = 1
        has_intentional_ctrl_sec[b] = 1
        all_keys_per_sec[b] += 1
        if k.is_char_key or k.is_delete_key:
            char_keys_per_sec[b] += 1

    for mt in mouse_data["human_mouse_times"]:
        b = min(n_sec - 1, max(0, int(mt)))
        has_human_sec[b] = 1

    # 영상 시청 중 책상 미세 진동(1~2px)으로 미디어 무조작 타이머가 리셋되지 않도록,
    # 클릭·드래그·능동 스크롤·페이지 이동·40px 이상 의도적 커서 이동만 미디어 조작으로 인정
    for c in mouse_data["clicks"]:
        b = min(n_sec - 1, max(0, int(c.t_sec)))
        has_intentional_ctrl_sec[b] = 1
    for sc in mouse_data["scrolls"]:
        if (sc.active_down_px + sc.active_up_px) > 0.0:
            b = min(n_sec - 1, max(0, int(sc.t_sec)))
            has_intentional_ctrl_sec[b] = 1
    for nt in mouse_data["nav_mouse_times"]:
        b = min(n_sec - 1, max(0, int(nt)))
        has_intentional_ctrl_sec[b] = 1
    for st in mouse_data["strokes"]:
        if st.path_px >= 40.0:
            b = min(n_sec - 1, max(0, int(st.t_mid)))
            has_intentional_ctrl_sec[b] = 1

    if tel_rows:
        for s in range(n_sec):
            t_probe = s + 0.5
            idx = bisect_right(tel_times, t_probe) - 1
            if idx < 0:
                idx = 0
            tr = tel_rows[idx]
            if tr["video_dec_on"] == 1:
                video_on_sec[s] = 1
            if tr["audio_on"] == 1 or tr["video_dec_on"] == 1:
                media_on_sec[s] = 1

    # 1) 직전 15분 본업+유효입력 비율용 Prefix Sum (2초 내 인접 입력 허용으로 자연스러운 타이핑 호흡 반영)
    work_active_prefix = [0] * (n_sec + 1)
    for s in range(n_sec):
        near_in = (
            has_human_sec[s]
            or (s > 0 and has_human_sec[s - 1])
            or (s + 1 < n_sec and has_human_sec[s + 1])
        )
        wa = 1 if (is_work_sec[s] == 1 and near_in) else 0
        work_active_prefix[s + 1] = work_active_prefix[s] + wa

    # 2) 연속 비디오 ON 무조작 누적 초 (초 단위 — 순수 오디오 BGM만 켜진 구간은 제외)
    cont_media_no_input = [0] * n_sec
    cur_m_run = 0
    for s in range(n_sec):
        if video_on_sec[s] == 1 and has_intentional_ctrl_sec[s] == 0:
            cur_m_run += 1
        else:
            cur_m_run = 0
        cont_media_no_input[s] = cur_m_run

    # 3) 타속 누적합 (15초 슬라이딩 최고 KPM 고속 계산용)
    key_prefix = [0] * (n_sec + 1)
    char_key_prefix = [0] * (n_sec + 1)
    for s in range(n_sec):
        key_prefix[s + 1] = key_prefix[s] + all_keys_per_sec[s]
        char_key_prefix[s + 1] = char_key_prefix[s] + char_keys_per_sec[s]

    return {
        "n_sec": n_sec,
        "video_on_sec": video_on_sec,
        "media_on_sec": media_on_sec,
        "work_active_prefix": work_active_prefix,
        "cont_media_no_input": cont_media_no_input,
        "key_prefix": key_prefix,
        "char_key_prefix": char_key_prefix,
    }


def compute_peak_kpm_in_range(key_prefix: list[int], n_sec: int, w0: float, w1: float) -> float:
    """지정 시간 범위 [w0, w1] 내 15초(창이 15초 미만이면 전체 창) 단위 최고 분당 타속(Peak KPM)을 산출합니다."""
    s0 = max(0, min(n_sec, int(math.floor(w0))))
    s1 = max(s0, min(n_sec, int(math.ceil(w1))))
    span = s1 - s0
    if span <= 0:
        return 0.0
    win = min(15, span)
    best_cnt = 0
    for st in range(s0, s1 - win + 1):
        cnt = key_prefix[st + win] - key_prefix[st]
        if cnt > best_cnt:
            best_cnt = cnt
    return best_cnt * (60.0 / win)


def compute_media_typing_alternation_10m(
    grid: dict[str, Any], mid_t: float
) -> int:
    """
    전후 10분([mid_t - 300s, mid_t + 300s]) 동안 5초 버킷 단위로
    '비디오 시청(M)' ↔ '필기·타이핑(K)' 상태가 번갈아 교대한 횟수를 산출합니다 (인강 C7 vs 유희 D6 분리, 순수 음악 BGM 제외).
    """
    n_sec = grid["n_sec"]
    media_on = grid["video_on_sec"]
    ck_pref = grid["char_key_prefix"]
    s0 = max(0, int(math.floor(max(0.0, mid_t - 300.0))))
    s1 = min(n_sec, int(math.ceil(mid_t + 300.0)))
    if (s1 - s0) < 10:
        return 0

    compressed_states: list[str] = []
    for b_start in range(s0, s1, 5):
        b_end = min(s1, b_start + 5)
        if b_end <= b_start:
            continue
        c_keys = ck_pref[b_end] - ck_pref[b_start]
        m_secs = sum(media_on[b_start:b_end])
        state = ""
        if c_keys >= 3:
            state = "K"
        elif m_secs >= max(1, (b_end - b_start) // 2):
            state = "M"
        if state and (not compressed_states or compressed_states[-1] != state):
            compressed_states.append(state)

    return max(0, len(compressed_states) - 1)


def compute_context_60s_summary(
    t0: float,
    t1: float,
    prefix: str,
    ks_times: list[float],
    key_strokes: list[KeyStrokeItem],
    mouse_data: dict[str, Any],
    segments: list[WindowSpan],
    seg_starts: list[float],
    all_app_switch_times: list[float],
) -> dict[str, str]:
    """실제 시계 기준 직전 60초(prev60_*) 또는 직후 60초(next60_*) 핵심 정규화 피처 8종을 산출합니다."""
    dur = t1 - t0
    if dur < 5.0:
        return {
            f"{prefix}_kpm": "",
            f"{prefix}_hold_mean_ms": "",
            f"{prefix}_active_sec_ratio": "",
            f"{prefix}_scroll_px_per_min": "",
            f"{prefix}_click_per_min": "",
            f"{prefix}_app_switches_per_min": "",
            f"{prefix}_work_app_ratio": "",
            f"{prefix}_copy_paste_per_min": "",
        }

    scale = 60.0 / dur
    ks_sub = _slice_by_time(ks_times, key_strokes, t0, t1)
    holds = [k.hold_ms for k in ks_sub if k.hold_ms is not None]
    hold_mean = statistics.fmean(holds) if holds else 0.0
    cp_cnt = sum(1 for k in ks_sub if (k.key_token in COPY_TOKENS or k.key_token in PASTE_TOKENS))

    sc_sub = _slice_by_time(mouse_data["scroll_times"], mouse_data["scrolls"], t0, t1)
    tot_scroll_px = sum(s.active_down_px + s.active_up_px + s.momentum_px for s in sc_sub)

    cl_sub = _slice_by_time(mouse_data["click_times"], mouse_data["clicks"], t0, t1)

    n_bins = max(1, int(math.ceil(dur)))
    active_bins: set[int] = set()
    for k in ks_sub:
        active_bins.add(min(n_bins - 1, int(k.t_sec - t0)))
    hm_times = mouse_data["human_mouse_times"]
    for mt in hm_times[bisect_left(hm_times, t0) : bisect_right(hm_times, t1)]:
        active_bins.add(min(n_bins - 1, int(mt - t0)))
    act_ratio = 100.0 * len(active_bins) / n_bins

    raw_sw_cnt = bisect_right(all_app_switch_times, t1) - bisect_left(all_app_switch_times, t0)

    s_idx = max(0, bisect_right(seg_starts, t0) - 1)
    work_dur = 0.0
    for j in range(s_idx, len(segments)):
        sp = segments[j]
        if sp.t_start >= t1:
            break
        ov = max(0.0, min(t1, sp.t_end) - max(t0, sp.t_start))
        if ov > 0.0 and sp.app_group_tag in WORK_CONVERGENCE_GROUPS:
            work_dur += ov

    return {
        f"{prefix}_kpm": _fmt_num(len(ks_sub) * scale, 2),
        f"{prefix}_hold_mean_ms": _fmt_num(hold_mean, 2),
        f"{prefix}_active_sec_ratio": _fmt_num(act_ratio, 2),
        f"{prefix}_scroll_px_per_min": _fmt_num(tot_scroll_px * scale, 1),
        f"{prefix}_click_per_min": _fmt_num(len(cl_sub) * scale, 2),
        f"{prefix}_app_switches_per_min": _fmt_num(raw_sw_cnt * scale, 2),
        f"{prefix}_work_app_ratio": _fmt_num(100.0 * work_dur / dur, 2),
        f"{prefix}_copy_paste_per_min": _fmt_num(cp_cnt * scale, 2),
    }


def extract_teacher_window_context(
    win_rows: list[dict[str, Any]],
    win_times: list[float],
    session_dur_sec: float,
    t0: float,
    t1: float,
) -> dict[str, str]:
    """
    [오프라인 AI 라벨러(Teacher) 전용]
    가변 행 [t0, t1] 구간 동안 체류 시간 가중치로 대표 도메인·경로·창제목·확장자·UI역할을 추출합니다.
    (Student 결정트리 피처에는 절대 포함되지 않습니다.)
    """
    start_idx = max(0, bisect_right(win_times, t0) - 1)
    domain_dwell: Counter[tuple[str, str]] = Counter()
    title_dwell: Counter[str] = Counter()
    ext_dwell: Counter[str] = Counter()
    role_dwell: Counter[str] = Counter()
    incog_max = 0

    for idx in range(start_idx, len(win_rows)):
        r = win_rows[idx]
        rs = r["t_sec"]
        if rs >= t1:
            break
        re = win_rows[idx + 1]["t_sec"] if (idx + 1) < len(win_rows) else session_dur_sec
        ov = max(0.0, min(t1, re) - max(t0, rs))
        if ov <= 0.0:
            continue
        dom = r["url_domain"]
        pth = r["url_path_depth1"]
        ttl = r["sanitized_title"]
        ext = r["doc_ext"]
        rol = r["focused_ui_role"]
        incog_max = max(incog_max, r["is_incognito"])
        if dom:
            domain_dwell[(dom, pth)] += ov
        if ttl:
            title_dwell[ttl] += ov
        if ext:
            ext_dwell[ext] += ov
        if rol:
            role_dwell[rol] += ov

    dom_main, path_main = ("", "")
    all_dom_summary = ""
    if domain_dwell:
        (dom_main, path_main), _ = domain_dwell.most_common(1)[0]
        parts = []
        for (d, p), dw in domain_dwell.most_common(4):
            label = f"{d}{p}" if p else d
            parts.append(f"{label}({round(dw, 1)}s)")
        all_dom_summary = ";".join(parts)

    best_title = title_dwell.most_common(1)[0][0] if title_dwell else ""
    best_ext = ext_dwell.most_common(1)[0][0] if ext_dwell else ""
    best_role = role_dwell.most_common(1)[0][0] if role_dwell else ""

    return {
        "teacher_url_domain": dom_main,
        "teacher_url_path_depth1": path_main,
        "teacher_all_domains_in_seg": all_dom_summary,
        "teacher_sanitized_title": best_title,
        "teacher_doc_ext": best_ext,
        "teacher_focused_ui_role": best_role,
        "teacher_is_incognito": str(incog_max),
    }


_STRUCTURAL_SURVEY_SKIP_KEYS = frozenset(
    {
        "q6_labeled_gaps",
        "labeled_gaps",
        "idle_gaps",
        "window_intents",
        "start_mono_ns",
        "end_mono_ns",
        "start_epoch_ms",
        "end_epoch_ms",
        "hint_id",
        "event",
        "start_wall",
        "end_wall",
    }
)

_KNOWN_SYSTEM_META_KEYS = frozenset(
    {
        "session_id",
        "collection_mode",
        "is_setup_test",
        "setup_checklist",
        "subject_nickname",
        "participant_code",
        "self_app_pid",
        "custom_tag",
        "os_platform",
        "cpu_chip_model",
        "ram_total_gb",
        "timezone_offset_min",
        "date_str",
        "start_wall_time",
        "end_wall_time",
        "start_epoch_ms",
        "start_mono_ns",
        "end_epoch_ms",
        "end_mono_ns",
        "duration_sec",
        "ended_by",
        "capture_engine_mode",
        "survey_hints",
        "ui_contamination_spans",
        "pause_spans",
        "dev_view_planned_tasks",
        "row_counts",
        "post_q6_labeled_gaps",
        "post_window_intents",
    }
)


def _is_non_empty_survey_val(val: Any) -> bool:
    if val is None or val == "" or val == [] or val == {}:
        return False
    if isinstance(val, str) and val.strip() in ("", "Unlabeled_Background"):
        return False
    return True


def _clean_survey_dict(raw_obj: Any) -> dict[str, Any]:
    """문항 수나 키 이름에 구애받지 않고 비어있지 않은 설문 키-값만 정제하여 반환합니다."""
    if not isinstance(raw_obj, dict):
        return {}
    cleaned: dict[str, Any] = {}
    for k, v in raw_obj.items():
        if k in _STRUCTURAL_SURVEY_SKIP_KEYS:
            continue
        if _is_non_empty_survey_val(v):
            cleaned[str(k)] = v
    return cleaned


def _compact_json(data: dict[str, Any]) -> str:
    if not data:
        return ""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _format_survey_brief(
    pre_d: dict[str, Any],
    post_d: dict[str, Any],
    gap_lbl: str,
    win_intent: str,
    is_setup_test: int,
) -> str:
    """임의 구조의 사전·사후·구간·창 설문을 사람이/AI가 한눈에 읽을 수 있는 1줄 텍스트로 요약합니다."""
    parts: list[str] = []
    if is_setup_test:
        parts.append("[연결테스트]")

    def _flat(d: dict[str, Any]) -> str:
        items: list[str] = []
        for k, v in d.items():
            if isinstance(v, list):
                vs = "/".join(str(x) for x in v if x != "")
            elif isinstance(v, dict):
                vs = str(v.get("trajectory_str") or v.get("mode") or _compact_json(v))
            else:
                vs = str(v).strip()
            if vs:
                items.append(f"{k}={vs}")
        return ", ".join(items)

    pre_s = _flat(pre_d)
    if pre_s:
        parts.append(f"[사전] {pre_s}")
    post_s = _flat(post_d)
    if post_s:
        parts.append(f"[사후] {post_s}")
    if gap_lbl:
        parts.append(f"[구간응답] {gap_lbl}")
    if win_intent:
        parts.append(f"[창의도] {win_intent}")
    return " | ".join(parts)


def _extract_gap_spans_generic(
    container: dict[str, Any], start_ns: int, start_ep_ms: int
) -> list[tuple[float, float, str]]:
    """문항 번호(Q6 등)와 무관하게 {start_mono_ns, end_mono_ns, label/selected_label} 형태의 모든 구간 응답을 추출합니다."""
    spans: list[tuple[float, float, str]] = []
    for _k, val in container.items():
        if not isinstance(val, list):
            continue
        for item in val:
            if not isinstance(item, dict):
                continue
            if "start_mono_ns" not in item and "start_epoch_ms" not in item:
                continue
            lbl = str(
                item.get("selected_label")
                or item.get("label")
                or item.get("answer")
                or item.get("choice")
                or ""
            ).strip()
            if not lbl or lbl.startswith("⏭️"):
                continue
            gs = _to_rel_sec(
                _safe_int(item.get("start_mono_ns"), 0),
                _safe_int(item.get("start_epoch_ms"), 0),
                start_ns,
                start_ep_ms,
            )
            ge = _to_rel_sec(
                _safe_int(item.get("end_mono_ns"), 0),
                _safe_int(item.get("end_epoch_ms"), 0),
                start_ns,
                start_ep_ms,
            )
            if ge > gs:
                spans.append((gs, ge, lbl))
    return spans


def _extract_window_intents_generic(
    container: dict[str, Any], hs: float, he: float
) -> list[dict[str, Any]]:
    """문항 이름과 무관하게 창별 의도 리스트(target_key 포함 dict 배열)를 자동 추출합니다."""
    records: list[dict[str, Any]] = []
    for _k, val in container.items():
        if not isinstance(val, list):
            continue
        for item in val:
            if isinstance(item, dict) and ("target_key" in item or "mapped_class_hints" in item):
                records.append({"hs": hs, "he": he, "wi": item})
    return records


def _extract_profile_with_inheritance(session_dir: str, meta: dict[str, Any], subject_nickname: str) -> dict[str, Any]:
    """
    최초 설문(10문항 또는 N문항)을 키 이름에 무관하게 추출하며,
    현재 청크에 없으면 같은 참여자 폴더 내 초기 세션(연결 테스트 등)에서 자동 상속합니다.
    """
    def _from_meta(m: dict[str, Any]) -> dict[str, Any]:
        prof: dict[str, Any] = {}
        for k, v in m.items():
            kl = k.lower()
            if isinstance(v, dict) and any(tag in kl for tag in ("profile", "initial_", "baseline", "onboarding")):
                for pk, pv in v.items():
                    if _is_non_empty_survey_val(pv):
                        prof[str(pk)] = pv
        return prof

    own_prof = _from_meta(meta)
    if own_prof:
        return own_prof

    parent_dir = os.path.dirname(os.path.abspath(session_dir))
    search_roots = [parent_dir]
    # _연결테스트 하위 폴더에 있거나 상위 참여자 폴더에 _연결테스트가 있는 경우 모두 탐색
    if os.path.basename(parent_dir) == "_연결테스트":
        search_roots.append(os.path.dirname(parent_dir))
    conn_sub = os.path.join(parent_dir, "_연결테스트")
    if os.path.isdir(conn_sub):
        search_roots.append(conn_sub)

    for s_root in search_roots:
        prof_cache_p = os.path.join(s_root, "_participant_profile.json")
        if os.path.isfile(prof_cache_p):
            try:
                with open(prof_cache_p, "r", encoding="utf-8") as pf:
                    cached_p = json.load(pf)
                if isinstance(cached_p, dict) and cached_p:
                    return cached_p
            except Exception:
                pass

    for s_root in search_roots:
        if os.path.isdir(s_root) and os.path.basename(s_root) not in ("raw", "2_raw_데이터"):
            try:
                for sib in sorted(os.listdir(s_root)):
                    sib_meta_p = os.path.join(s_root, sib, "0_session_meta.json")
                    if not os.path.isfile(sib_meta_p):
                        continue
                    with open(sib_meta_p, "r", encoding="utf-8") as sf:
                        sm = json.load(sf)
                    if subject_nickname and sm.get("subject_nickname") not in ("", subject_nickname):
                        continue
                    sib_prof = _from_meta(sm)
                    if sib_prof:
                        return sib_prof
            except Exception:
                pass
    return {}


def load_survey_hints_from_session(
    session_dir: str, meta: dict[str, Any], start_ns: int, start_ep_ms: int, session_dur_sec: float
) -> dict[str, Any]:
    """
    [질문지 변경 완전 무결합 로더]
    0_session_meta.json 및 5_survey_hints.jsonl에서 문항 수·질문 키 이름에 상관없이
    프로필, 사전 설문, 사후 설문, 무입력 구간 응답, 창별 의도, 확장 메타를 동적 추출합니다.
    """
    subject_nickname = (meta.get("subject_nickname") or "").strip()
    profile_dict = _extract_profile_with_inheritance(session_dir, meta, subject_nickname)

    gap_spans = _extract_gap_spans_generic(meta, start_ns, start_ep_ms)
    window_intent_records = _extract_window_intents_generic(meta, 0.0, session_dur_sec)

    # 단독 실행 세션(pre_*, post_* 최상위 키 또는 pre_survey/post_survey dict) 동적 추출
    base_pre_dict: dict[str, Any] = {}
    base_post_dict: dict[str, Any] = {}
    extra_meta_dict: dict[str, Any] = {}

    if isinstance(meta.get("pre_survey"), dict):
        base_pre_dict.update(_clean_survey_dict(meta["pre_survey"]))
    if isinstance(meta.get("post_survey"), dict):
        base_post_dict.update(_clean_survey_dict(meta["post_survey"]))

    for k, v in meta.items():
        if k in _KNOWN_SYSTEM_META_KEYS or k in ("pre_survey", "post_survey"):
            continue
        kl = k.lower()
        if any(tag in kl for tag in ("profile", "initial_", "baseline", "onboarding")) and isinstance(v, dict):
            continue
        if kl.startswith("pre_"):
            if _is_non_empty_survey_val(v):
                base_pre_dict[k] = v
        elif kl.startswith("post_") or kl in ("optional_memo", "memo", "session_memo", "notes"):
            if k not in _STRUCTURAL_SURVEY_SKIP_KEYS and _is_non_empty_survey_val(v):
                base_post_dict[k] = v
        else:
            if _is_non_empty_survey_val(v):
                extra_meta_dict[k] = v

    raw_hint_objs: list[dict[str, Any]] = list(meta.get("survey_hints") or [])
    seen_ids = {str(h.get("hint_id") or "") for h in raw_hint_objs if h.get("hint_id")}

    jsonl_path = os.path.join(session_dir, "5_survey_hints.jsonl")
    pending_pre: dict[str, dict[str, Any]] = {}
    if os.path.isfile(jsonl_path):
        with open(jsonl_path, "r", encoding="utf-8") as jf:
            for line in jf:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                hid = str(ev.get("hint_id") or "")
                ev_type = ev.get("event")
                if ev_type == "pre_survey_started" and hid:
                    pending_pre[hid] = ev
                elif ev_type in ("survey_span_completed", "survey_completed"):
                    if hid:
                        pending_pre.pop(hid, None)
                    if not hid or hid not in seen_ids:
                        raw_hint_objs.append(ev)
                        if hid:
                            seen_ids.add(hid)
                elif hid and hid not in seen_ids and ("pre_survey" in ev or "post_survey" in ev):
                    raw_hint_objs.append(ev)
                    seen_ids.add(hid)

    for hid, pre_ev in pending_pre.items():
        if hid not in seen_ids:
            raw_hint_objs.append(
                {
                    "hint_id": hid,
                    "start_mono_ns": pre_ev.get("start_mono_ns", 0),
                    "start_epoch_ms": pre_ev.get("start_epoch_ms", 0),
                    "end_mono_ns": 0,
                    "end_epoch_ms": 0,
                    "pre_survey": pre_ev.get("pre_survey") or {},
                    "post_survey": {},
                }
            )

    parsed_hints: list[dict[str, Any]] = []
    for h in raw_hint_objs:
        hs = _to_rel_sec(
            _safe_int(h.get("start_mono_ns"), 0),
            _safe_int(h.get("start_epoch_ms"), 0),
            start_ns,
            start_ep_ms,
        )
        he = _to_rel_sec(
            _safe_int(h.get("end_mono_ns"), 0),
            _safe_int(h.get("end_epoch_ms"), 0),
            start_ns,
            start_ep_ms,
        )
        if he <= hs:
            he = session_dur_sec
        h_pre_raw = h.get("pre_survey") or {}
        h_post_raw = h.get("post_survey") or {}
        if isinstance(h_post_raw, dict):
            gap_spans.extend(_extract_gap_spans_generic(h_post_raw, start_ns, start_ep_ms))
            window_intent_records.extend(_extract_window_intents_generic(h_post_raw, hs, he))

        pre_clean = _clean_survey_dict(h_pre_raw)
        post_clean = _clean_survey_dict(h_post_raw)
        # 힌트 객체 최상위에 미래 커스텀 질문 키가 직접 달린 경우까지 포섭
        for hk, hv in h.items():
            if hk not in _STRUCTURAL_SURVEY_SKIP_KEYS and hk not in ("pre_survey", "post_survey", "target_sec"):
                if _is_non_empty_survey_val(hv):
                    post_clean.setdefault(str(hk), hv)

        parsed_hints.append(
            {
                "hs": hs,
                "he": he,
                "pre_dict": pre_clean,
                "post_dict": post_clean,
            }
        )

    return {
        "profile_json": _compact_json(profile_dict),
        "base_pre_dict": base_pre_dict,
        "base_post_dict": base_post_dict,
        "extra_meta_json": _compact_json(extra_meta_dict),
        "parsed_hints": parsed_hints,
        "gap_spans": gap_spans,
        "window_intent_records": window_intent_records,
    }


def match_teacher_window_intent(
    mid_t: float,
    app_id: str,
    app_group_tag: str,
    url_domain: str,
    sanitized_title: str,
    window_intent_records: list[dict[str, Any]],
) -> str:
    """종료 설문에서 참여자가 직접 응답한 창별 의도(mapped_class_hints)를 해당 행과 매칭합니다."""
    for rec in window_intent_records:
        if not (rec["hs"] <= mid_t <= rec["he"]):
            continue
        wi = rec["wi"]
        tkey = (wi.get("target_key") or "").strip().lower()
        rep_title = (wi.get("representative_title") or "").strip()
        disp = (wi.get("display_name") or "").strip().lower()
        matched = False
        if tkey.startswith("app:") and app_id and app_id == tkey[4:]:
            matched = True
        elif tkey.startswith("web:") and app_group_tag == "BROWSER":
            if rep_title and sanitized_title and rep_title == sanitized_title:
                matched = True
            elif url_domain:
                dom_core = url_domain.split(".")[0]
                if dom_core and (dom_core in tkey or dom_core in disp):
                    matched = True
        if matched:
            cls_hints = "|".join(wi.get("mapped_class_hints") or [])
            sel_lbls = "|".join(wi.get("selected_labels") or [])
            return f"{cls_hints}:{sel_lbls}" if (cls_hints or sel_lbls) else ""
    return ""


# =====================================================================
# Step 4: 단일 세션 전체 파이프라인 실행
# =====================================================================

def process_single_session(session_dir: str) -> list[dict[str, str]]:
    """단일 v2 세션 폴더를 읽어 가변 행(Segment) 피처 딕셔너리 리스트를 반환합니다."""
    meta_path = os.path.join(session_dir, "0_session_meta.json")
    if not os.path.isfile(meta_path):
        return []

    with open(meta_path, "r", encoding="utf-8") as f:
        meta = json.load(f)

    session_id = meta.get("session_id") or os.path.basename(session_dir)
    subject_nickname = (meta.get("subject_nickname") or "").strip()
    is_setup_test_flag = 1 if bool(meta.get("is_setup_test", False)) else 0
    start_ns = _safe_int(meta.get("start_mono_ns"), 0)
    start_ep_ms = _safe_int(meta.get("start_epoch_ms"), 0)
    raw_meta_dur = _safe_float(meta.get("duration_sec"), 0.0)

    kb_csv = os.path.join(session_dir, "1_keyboard_events.csv")
    ms_csv = os.path.join(session_dir, "2_mouse_events.csv")
    wn_csv = os.path.join(session_dir, "3_window_context.csv")
    tl_csv = os.path.join(session_dir, "4_system_telemetry.csv")

    ks_times, key_strokes, tab_sc_times, enter_times, _autorep_cnt = parse_keyboard_stream(
        kb_csv, start_ns, start_ep_ms
    )
    mouse_data = parse_mouse_stream(ms_csv, start_ns, start_ep_ms)
    win_rows, tel_times, tel_rows = parse_window_and_telemetry(
        wn_csv, tl_csv, start_ns, start_ep_ms
    )
    win_times = [r["t_sec"] for r in win_rows]

    obs_max_t = max(
        ks_times[-1] if ks_times else 0.0,
        mouse_data["max_t_sec"],
        win_times[-1] if win_times else 0.0,
        tel_times[-1] if tel_times else 0.0,
    )
    session_dur_sec = max(1.0, raw_meta_dur if raw_meta_dur > 0.0 else obs_max_t)

    ibeam_intervals = build_ibeam_dwell_intervals(mouse_data["ibeam_state_changes"], session_dur_sec)
    ibeam_starts = [iv[0] for iv in ibeam_intervals]

    idle_blocks = build_human_idle_blocks(ks_times, mouse_data, session_dur_sec)

    segments, all_app_switch_times = build_variable_segments(
        win_rows,
        session_dur_sec,
        ks_times,
        key_strokes,
        tel_times,
        tel_rows,
        idle_blocks=idle_blocks,
    )
    seg_starts = [s.t_start for s in segments]

    sec_grid = build_second_grid_series(
        session_dur_sec, segments, ks_times, key_strokes, mouse_data, tel_times, tel_rows
    )

    # AI_APP 활성 상태에서 발생한 클릭 또는 Enter 전송 시각 목록 (전송 직후 타 앱 전환·조작 대기 R2 감지용, 문자열 열람 0%)
    ai_app_send_times: list[float] = []
    if segments:
        cl_times_all = mouse_data["click_times"]
        for sp_ai in segments:
            if sp_ai.app_group_tag == "AI_APP":
                e_in = enter_times[bisect_left(enter_times, sp_ai.t_start) : bisect_right(enter_times, sp_ai.t_end)]
                c_in = cl_times_all[bisect_left(cl_times_all, sp_ai.t_start) : bisect_right(cl_times_all, sp_ai.t_end)]
                ai_app_send_times.extend(e_in)
                ai_app_send_times.extend(c_in)
        ai_app_send_times.sort()

    is_bg_chunk = meta.get("collection_mode") in (
        "background_rolling_chunk",
        "setup_connection_test_5m",
    )
    excluded_spans: list[tuple[float, float]] = []
    for sp_list_key in ("pause_spans", "ui_contamination_spans"):
        for sp_obj in meta.get(sp_list_key) or []:
            es = _to_rel_sec(_safe_int(sp_obj.get("start_ns"), 0), 0, start_ns, start_ep_ms)
            ee = _to_rel_sec(_safe_int(sp_obj.get("end_ns"), 0), 0, start_ns, start_ep_ms)
            if ee > es:
                excluded_spans.append((es, ee))

    survey_bundle = load_survey_hints_from_session(
        session_dir, meta, start_ns, start_ep_ms, session_dur_sec
    )
    parsed_hints = survey_bundle["parsed_hints"]
    gap_spans = survey_bundle["gap_spans"]
    window_intent_records = survey_bundle["window_intent_records"]
    profile_json_str = survey_bundle["profile_json"]
    base_pre_dict = survey_bundle["base_pre_dict"]
    base_post_dict = survey_bundle["base_post_dict"]
    extra_meta_json_str = survey_bundle["extra_meta_json"]

    out_rows: list[dict[str, str]] = []
    last_work_end_sec: float | None = None
    group_streak_start_sec: float = segments[0].t_start if segments else 0.0
    prev_group_tag: str | None = None

    for seg_idx, sp in enumerate(segments):
        t0, t1 = sp.t_start, sp.t_end
        mid_t = 0.5 * (t0 + t1)

        # 동일 창 그룹 연속 체류 시간 추적 (제외 구간 체크 전에 실제 시간축 연속성 반영)
        if prev_group_tag == sp.app_group_tag and sp.is_hopping == 0:
            pass
        else:
            group_streak_start_sec = t0
            prev_group_tag = sp.app_group_tag
        same_app_dwell_sec = min(DWELL_MAX_SEC, max(0.0, t1 - group_streak_start_sec))

        if excluded_spans and any(es <= mid_t <= ee for es, ee in excluded_spans):
            if sp.app_group_tag in WORK_CONVERGENCE_GROUPS:
                last_work_end_sec = t1
            continue

        dur = max(0.1, t1 - t0)
        per_min_scale = 60.0 / dur

        # 1) 현재 행 키보드 피처 집계
        ks_seg = _slice_by_time(ks_times, key_strokes, t0, t1)
        key_cnt = len(ks_seg)
        kpm = key_cnt * per_min_scale

        holds = [k.hold_ms for k in ks_seg if k.hold_ms is not None]
        flights = [k.flight_ms for k in ks_seg if k.flight_ms is not None]
        hold_mean = statistics.fmean(holds) if holds else 0.0
        hold_p90 = sorted(holds)[int(0.9 * (len(holds) - 1))] if holds else 0.0
        flight_mean = statistics.fmean(flights) if flights else 0.0
        flight_std = statistics.pstdev(flights) if len(flights) >= 2 else 0.0
        rollover_ratio = (100.0 * sum(k.is_rollover for k in ks_seg) / key_cnt) if key_cnt > 0 else 0.0

        del_cnt = sum(k.is_delete_key for k in ks_seg)
        del_ratio = (100.0 * del_cnt / key_cnt) if key_cnt > 0 else 0.0
        del_burst_per_min = sum(k.is_del_burst_start for k in ks_seg) * per_min_scale

        enter_chars = [k.chars_before_enter for k in ks_seg if k.chars_before_enter >= 0]
        enter_cnt = len(enter_chars)
        chars_per_enter = statistics.fmean(enter_chars) if enter_chars else 0.0

        # Enter 전송 직후 60초 내(단, 현재 시점 t1 이하 무누수) 능동 스크롤(>=30px) 또는 물리 드래그 동반 여부
        post_enter_scroll_drag = 0
        recent_enters = enter_times[bisect_left(enter_times, max(0.0, t0 - 60.0)) : bisect_right(enter_times, t1)]
        if recent_enters:
            for te in recent_enters:
                chk_end = min(t1, te + 60.0)
                if chk_end <= te:
                    continue
                sc_after = _slice_by_time(mouse_data["scroll_times"], mouse_data["scrolls"], te, chk_end)
                act_sc_px = sum(s.active_down_px + s.active_up_px for s in sc_after)
                cl_after = _slice_by_time(mouse_data["click_times"], mouse_data["clicks"], te, chk_end)
                has_dr = any(c.is_drag == 1 for c in cl_after)
                if act_sc_px >= 30.0 or has_dr:
                    post_enter_scroll_drag = 1
                    break

        korean_ratio = (
            100.0 * sum(1 for k in ks_seg if "Korean" in k.ime_lang) / key_cnt
            if key_cnt > 0
            else 0.0
        )
        code_sym_ratio = (
            100.0 * sum(1 for k in ks_seg if k.key_token == "CODE_SYM") / key_cnt
            if key_cnt > 0
            else 0.0
        )
        arrow_per_min = sum(1 for k in ks_seg if k.hand_zone == "Nav_Arrow") * per_min_scale
        space_per_min = sum(1 for k in ks_seg if k.key_token == "Space") * per_min_scale
        primary_copy_per_min = sum(1 for k in ks_seg if k.key_token in COPY_TOKENS) * per_min_scale
        primary_paste_per_min = sum(1 for k in ks_seg if k.key_token in PASTE_TOKENS) * per_min_scale
        primary_save_per_min = sum(1 for k in ks_seg if k.key_token in SAVE_TOKENS) * per_min_scale
        primary_shortcut_per_min = (
            sum(1 for k in ks_seg if k.key_token.startswith(SHORTCUT_PREFIXES)) * per_min_scale
        )

        # 2) 현재 행 마우스 1획 · 클릭 · 드래그 · 스크롤 · IBeam Z자 정독 피처 집계
        st_seg = _slice_by_time(mouse_data["stroke_times"], mouse_data["strokes"], t0, t1)
        stroke_per_min = len(st_seg) * per_min_scale
        mouse_path_px_per_min = sum(s.path_px for s in st_seg) * per_min_scale
        straightness_mean = statistics.fmean(s.straightness for s in st_seg) if st_seg else 0.0
        jitter_mean = statistics.fmean(s.jitter_ratio for s in st_seg) if st_seg else 0.0
        jerk_mean = statistics.fmean(s.mean_jerk_scaled for s in st_seg) if st_seg else 0.0

        cl_seg = _slice_by_time(mouse_data["click_times"], mouse_data["clicks"], t0, t1)
        pure_left_clicks = [c for c in cl_seg if c.button == "left" and c.is_drag == 0]
        left_drags = [c for c in cl_seg if c.button == "left" and c.is_drag == 1]
        right_clicks = [c for c in cl_seg if c.button == "right"]

        pure_click_per_min = len(pure_left_clicks) * per_min_scale
        right_click_per_min = len(right_clicks) * per_min_scale
        phys_drag_per_min = len(left_drags) * per_min_scale
        phys_drag_px_per_min = sum(c.drag_px for c in left_drags) * per_min_scale
        click_hold_mean_ms = statistics.fmean(c.hold_ms for c in cl_seg) if cl_seg else 0.0
        overshoot_ratio = (
            100.0 * sum(c.is_overshoot for c in cl_seg) / len(cl_seg) if cl_seg else 0.0
        )

        sc_seg = _slice_by_time(mouse_data["scroll_times"], mouse_data["scrolls"], t0, t1)
        act_down_px = sum(s.active_down_px for s in sc_seg)
        act_up_px = sum(s.active_up_px for s in sc_seg)
        mom_px = sum(s.momentum_px for s in sc_seg)
        tot_act_scroll = act_down_px + act_up_px
        tot_all_scroll = tot_act_scroll + mom_px
        up_scroll_ratio = (100.0 * act_up_px / tot_act_scroll) if tot_act_scroll > 0.0 else 0.0
        momentum_scroll_ratio = (100.0 * mom_px / tot_all_scroll) if tot_all_scroll > 0.0 else 0.0

        # 능동 스크롤 제스처 간격 중앙값 (쇼츠 주기 스크롤 vs 정독 비주기 스크롤 구분)
        act_scroll_bursts: list[float] = []
        for s_item in sc_seg:
            if (s_item.active_down_px + s_item.active_up_px) > 0.0:
                if not act_scroll_bursts or (s_item.t_sec - act_scroll_bursts[-1]) >= 0.08:
                    act_scroll_bursts.append(s_item.t_sec)
        if len(act_scroll_bursts) >= 2:
            sc_intervals_ms = [
                (act_scroll_bursts[i] - act_scroll_bursts[i - 1]) * 1000.0
                for i in range(1, len(act_scroll_bursts))
            ]
            scroll_interval_median_ms = statistics.median(sc_intervals_ms)
        else:
            scroll_interval_median_ms = 0.0

        cs_seg = _slice_by_time(mouse_data["cursor_sample_times"], mouse_data["cursor_shapes"], t0, t1)
        ibeam_ratio = (100.0 * sum(1 for c in cs_seg if "IBeam" in c) / len(cs_seg)) if cs_seg else 0.0
        hand_cursor_ratio = (
            100.0 * sum(1 for c in cs_seg if "PointingHand" in c) / len(cs_seg) if cs_seg else 0.0
        )

        # 시간 기준(Wall-Clock) IBeam 체류율 + IBeam Z자 정독 스윕 속도
        ib_dwell_sec = 0.0
        if ibeam_intervals:
            iv_idx = max(0, bisect_right(ibeam_starts, t0) - 1)
            for j_iv in range(iv_idx, len(ibeam_intervals)):
                ivs, ive = ibeam_intervals[j_iv]
                if ivs >= t1:
                    break
                ov_ib = min(t1, ive) - max(t0, ivs)
                if ov_ib > 0.0:
                    ib_dwell_sec += ov_ib
        ibeam_dwell_sec_ratio = min(100.0, 100.0 * ib_dwell_sec / dur)

        z_times = mouse_data["z_sweep_times"]
        z_cnt = bisect_right(z_times, t1) - bisect_left(z_times, t0)
        text_z_sweep_per_min = z_cnt * per_min_scale

        # 3) 문자열 열람 0% 페이지·탭 이동 추정
        tab_kb_cnt = len(tab_sc_times[bisect_left(tab_sc_times, t0) : bisect_right(tab_sc_times, t1)])
        nav_m_times = mouse_data["nav_mouse_times"]
        nav_m_cnt = len(nav_m_times[bisect_left(nav_m_times, t0) : bisect_right(nav_m_times, t1)])
        top_bar_click_cnt = 0
        if sp.app_group_tag == "BROWSER" and sp.win_w > 0:
            for c in pure_left_clicks:
                if (sp.win_x <= c.cursor_x <= sp.win_x + sp.win_w) and (
                    sp.win_y <= c.cursor_y <= sp.win_y + BROWSER_TABBAR_HEIGHT_PX
                ):
                    top_bar_click_cnt += 1
        est_page_tab_moves_per_min = (tab_kb_cnt + nav_m_cnt + top_bar_click_cnt) * per_min_scale

        raw_win_sw_in_seg = (
            bisect_right(all_app_switch_times, t1) - bisect_left(all_app_switch_times, t0)
        )
        window_switches_per_min = raw_win_sw_in_seg * per_min_scale
        brief_switch_per_min = sp.brief_switch_cnt * per_min_scale

        # 4) 혼합 구간 분리용 1초 버킷 활동률 & 활동 초 전용 KPM & 최장 공백
        n_bins = max(1, int(math.ceil(dur)))
        active_bins: set[int] = set()
        ev_in_seg: list[float] = [t0]
        for k in ks_seg:
            active_bins.add(min(n_bins - 1, int(k.t_sec - t0)))
            ev_in_seg.append(k.t_sec)
        hm_times = mouse_data["human_mouse_times"]
        for mt in hm_times[bisect_left(hm_times, t0) : bisect_right(hm_times, t1)]:
            active_bins.add(min(n_bins - 1, int(mt - t0)))
            ev_in_seg.append(mt)
        ev_in_seg.append(t1)
        ev_in_seg.sort()

        max_idle_in_seg = max(ev_in_seg[idx + 1] - ev_in_seg[idx] for idx in range(len(ev_in_seg) - 1))
        active_sec_cnt = len(active_bins)
        active_sec_ratio = 100.0 * active_sec_cnt / n_bins
        active_only_kpm = (key_cnt * (60.0 / active_sec_cnt)) if active_sec_cnt > 0 else 0.0

        # 5) 창 보조 물리 상태 및 시스템 동적 부하·미디어 집계
        wn_seg = _slice_by_time(win_times, win_rows, t0, t1)
        sel_vals = [r["selected_text_char_len"] for r in wn_seg if r["selected_text_char_len"] is not None]
        max_sel_text_len: int | str = max(sel_vals) if sel_vals else ""
        is_doc_edited = max((r["is_doc_edited"] for r in wn_seg), default=0)

        tl_seg = _slice_by_time(tel_times, tel_rows, t0, t1)
        if not tl_seg and tel_rows:
            near_i = min(len(tel_rows) - 1, bisect_left(tel_times, t0))
            tl_seg = [tel_rows[near_i]]

        sys_cpu = statistics.fmean(r["sys_cpu_pct"] for r in tl_seg) if tl_seg else 0.0
        front_cpu = statistics.fmean(r["front_cpu_pct"] for r in tl_seg) if tl_seg else 0.0
        term_cpu = max((r["term_cpu_pct"] for r in tl_seg), default=0.0)
        gpu_util = statistics.fmean(r["gpu_util_pct"] for r in tl_seg) if tl_seg else 0.0
        ram_used_pct = statistics.fmean(r["ram_used_pct"] for r in tl_seg) if tl_seg else 0.0
        video_dec_on = 1 if any(r["video_dec_on"] == 1 for r in tl_seg) else 0
        audio_on = 1 if any(r["audio_on"] == 1 for r in tl_seg) else 0
        localhost_on = 1 if any(r["localhost_on"] == 1 for r in tl_seg) else 0
        clip_change_per_min = sum(r["clip_changed"] for r in tl_seg) * per_min_scale

        sys_dynamic_load_on = 1 if (
            front_cpu >= 15.0
            or term_cpu >= 5.0
            or gpu_util >= 35.0
            or any(r["term_child_cnt"] > 0 for r in tl_seg)
        ) else 0
        media_audio_video_on = 1 if (audio_on == 1 or video_dec_on == 1) else 0

        # 6) 실제 시계 기준 직전 60초(prev60_*) + 직후 60초(next60_*) 핵심 요약
        prev60 = compute_context_60s_summary(
            max(0.0, t0 - CONTEXT_WINDOW_SEC),
            t0,
            "prev60",
            ks_times,
            key_strokes,
            mouse_data,
            segments,
            seg_starts,
            all_app_switch_times,
        )
        next60 = compute_context_60s_summary(
            t1,
            min(session_dur_sec, t1 + CONTEXT_WINDOW_SEC),
            "next60",
            ks_times,
            key_strokes,
            mouse_data,
            segments,
            seg_starts,
            all_app_switch_times,
        )

        # 7) 4대 장기·인과 스칼라 그룹 산출 (docs/03_3_데이터_전처리.md §3-4)
        n_sec_grid = sec_grid["n_sec"]

        # [그룹 ①] 15~30분 장기 본업 맥락 & 5~10분 사후 수렴
        if sp.app_group_tag in WORK_CONVERGENCE_GROUPS:
            sec_since_work_app = 0.0
            last_work_end_sec = t1
        else:
            raw_elapsed = (t0 - last_work_end_sec) if last_work_end_sec is not None else t0
            sec_since_work_app = min(WORK_ELAPSED_MAX_SEC, max(0.0, raw_elapsed))

        w15_s0 = max(0, int(math.floor(max(0.0, t0 - WORK_ACTIVE_15M_SEC))))
        w15_s1 = min(n_sec_grid, int(math.floor(t0)))
        if (t0 - max(0.0, t0 - WORK_ACTIVE_15M_SEC)) >= 5.0 and w15_s1 > w15_s0:
            wa_cnt = sec_grid["work_active_prefix"][w15_s1] - sec_grid["work_active_prefix"][w15_s0]
            prev_15m_work_active_str = _fmt_num(100.0 * wa_cnt / (w15_s1 - w15_s0), 2)
        else:
            prev_15m_work_active_str = ""

        ret_5m = False
        paste_5m = False
        ret_10m = False
        end_5m = min(session_dur_sec, t1 + SLOPE_HORIZON_SEC)
        end_10m = min(session_dur_sec, t1 + CONVERGENCE_10M_SEC)
        for fut_j in range(seg_idx + 1, len(segments)):
            fsp = segments[fut_j]
            if fsp.t_start > end_10m:
                break
            if fsp.app_group_tag in WORK_CONVERGENCE_GROUPS:
                ret_10m = True
                if fsp.t_start <= end_5m:
                    ret_5m = True
                    f_ks = _slice_by_time(ks_times, key_strokes, fsp.t_start, min(end_5m, fsp.t_end))
                    if any(k.key_token in PASTE_TOKENS for k in f_ks):
                        paste_5m = True

        near_session_tail = (session_dur_sec - t1) < 30.0
        ret_work_5m_str = "1" if ret_5m else ("" if near_session_tail else "0")
        conv_paste_5m_str = ("1" if paste_5m else "0") if ret_5m else ("" if near_session_tail else "0")
        ret_work_10m_str = "1" if ret_10m else ("" if near_session_tail else "0")

        # [그룹 ②] 능동·미디어 지속시간 & 인강 교대 패턴
        seg_s0 = max(0, min(n_sec_grid - 1, int(math.floor(t0))))
        seg_s1 = max(seg_s0 + 1, min(n_sec_grid, int(math.ceil(t1))))
        cont_media_sec = min(
            DWELL_MAX_SEC,
            float(max(sec_grid["cont_media_no_input"][seg_s0:seg_s1], default=0)),
        )

        tl_5m = _slice_by_time(tel_times, tel_rows, max(0.0, t1 - SLOPE_HORIZON_SEC), t1)
        media_toggle_cnt_5m = 0
        if len(tl_5m) >= 2:
            prev_m_state = 1 if (tl_5m[0]["audio_on"] == 1 or tl_5m[0]["video_dec_on"] == 1) else 0
            for tr_item in tl_5m[1:]:
                cur_m_state = 1 if (tr_item["audio_on"] == 1 or tr_item["video_dec_on"] == 1) else 0
                if cur_m_state != prev_m_state:
                    media_toggle_cnt_5m += 1
                    prev_m_state = cur_m_state

        media_typing_alt_10m = compute_media_typing_alternation_10m(sec_grid, mid_t)

        # AI_APP 클릭·Enter 전송 이후 경과 시간 (타 앱 전환·가벼운 조작 대기 R2 판별용, 미발생 시 1800.0)
        ai_idx = bisect_right(ai_app_send_times, t1) - 1
        if ai_idx >= 0:
            last_ai_send_t = ai_app_send_times[ai_idx]
            sec_since_ai_app_send = (
                0.0 if last_ai_send_t >= t0 else min(WORK_ELAPSED_MAX_SEC, max(0.0, t0 - last_ai_send_t))
            )
        else:
            sec_since_ai_app_send = WORK_ELAPSED_MAX_SEC

        # [그룹 ③] 중기 무입력(30초~5분) 전후 앵커 & 복귀 마우스 정밀 피처 (C8 vs D8 분리 핵심)
        idle_run_so_far_sec = max_idle_in_seg
        total_idle_run_sec = max_idle_in_seg
        resume_3s_immediate = -1
        pre_idle_60s_kpm_str = ""
        post_idle_60s_kpm_str = ""
        post_idle_left_work_str = ""
        post_idle_mouse_first_str = ""
        post_idle_mouse_jitter_str = ""

        min_ov_idle = min(4.0, 0.5 * dur)
        for ib in idle_blocks:
            ov = min(t1, ib.g1) - max(t0, ib.g0)
            if ov >= min_ov_idle and (ib.g1 - ib.g0) >= total_idle_run_sec:
                total_idle_run_sec = ib.g1 - ib.g0
                idle_run_so_far_sec = max(idle_run_so_far_sec, min(t1, ib.g1) - ib.g0)
                resume_3s_immediate = ib.resume_3s_immediate
                if ib.mouse_first_flag >= 0:
                    post_idle_mouse_first_str = str(ib.mouse_first_flag)
                if ib.recovery_jitter is not None:
                    post_idle_mouse_jitter_str = _fmt_num(ib.recovery_jitter, 3)

                pre_s = max(0.0, ib.g0 - CONTEXT_WINDOW_SEC)
                if (ib.g0 - pre_s) >= 5.0:
                    ks_pre = _slice_by_time(ks_times, key_strokes, pre_s, ib.g0)
                    pre_idle_60s_kpm_str = _fmt_num(len(ks_pre) * (60.0 / (ib.g0 - pre_s)), 2)

                post_e = min(session_dur_sec, ib.g1 + CONTEXT_WINDOW_SEC)
                if (post_e - ib.g1) >= 5.0:
                    ks_post = _slice_by_time(ks_times, key_strokes, ib.g1, post_e)
                    post_idle_60s_kpm_str = _fmt_num(len(ks_post) * (60.0 / (post_e - ib.g1)), 2)

                    left_work = 0
                    p_idx = max(0, bisect_right(seg_starts, ib.g1) - 1)
                    for pj in range(p_idx, len(segments)):
                        psp = segments[pj]
                        if psp.t_start >= post_e:
                            break
                        if min(post_e, psp.t_end) - max(ib.g1, psp.t_start) > 1.0:
                            if psp.app_group_tag not in WORK_CONVERGENCE_GROUPS:
                                left_work = 1
                                break
                    post_idle_left_work_str = str(left_work)

        # [그룹 ④] 전후 5분 타속·피로 궤적 및 최고 타속
        p5_start = max(0.0, t1 - SLOPE_HORIZON_SEC)
        p5_mid = 0.5 * (p5_start + t1)
        if (t1 - p5_start) >= 60.0:
            ks_half1 = _slice_by_time(ks_times, key_strokes, p5_start, p5_mid)
            ks_half2 = _slice_by_time(ks_times, key_strokes, p5_mid, t1)
            half_dur = max(1.0, p5_mid - p5_start)
            kpm_h1 = len(ks_half1) * (60.0 / half_dur)
            kpm_h2 = len(ks_half2) * (60.0 / half_dur)
            kpm_slope_5m = kpm_h2 - kpm_h1
            h1_holds = [k.hold_ms for k in ks_half1 if k.hold_ms is not None]
            h2_holds = [k.hold_ms for k in ks_half2 if k.hold_ms is not None]
            hold_slope_5m = (
                (statistics.fmean(h2_holds) - statistics.fmean(h1_holds))
                if (h1_holds and h2_holds)
                else 0.0
            )
            hold_kpm_slope_5m = (kpm_slope_5m / 50.0) - (hold_slope_5m / 25.0)
        else:
            kpm_slope_5m = 0.0
            hold_slope_5m = 0.0
            hold_kpm_slope_5m = 0.0

        prev_5m_max_kpm = compute_peak_kpm_in_range(
            sec_grid["key_prefix"], n_sec_grid, max(0.0, t0 - SLOPE_HORIZON_SEC), t1
        )
        if (session_dur_sec - t1) >= 5.0:
            next_5m_max_kpm_str = _fmt_num(
                compute_peak_kpm_in_range(
                    sec_grid["key_prefix"], n_sec_grid, t1, min(session_dur_sec, t1 + SLOPE_HORIZON_SEC)
                ),
                2,
            )
        else:
            next_5m_max_kpm_str = ""

        # 8) 앞단 예외 게이트 (Windows 관리자 권한 UIPI 장벽 보호 포함)
        if sp.is_elevated_window == 1 and active_sec_cnt == 0:
            idle_run_so_far_sec = 0.0
            total_idle_run_sec = 0.0
            max_idle_in_seg = 0.0

        gate_long_offline = (
            1
            if (
                sp.is_elevated_window == 0
                and total_idle_run_sec >= LONG_OFFLINE_GATE_SEC
                and active_sec_cnt == 0
                and sys_dynamic_load_on == 0
                and video_dec_on == 0
            )
            else 0
        )

        # 9) 문항 번호 무관 무입력/북마크 구간 응답 매칭 및 Teacher 문맥 조립
        matched_gap_lbl = ""
        best_gap_ov = 0.0
        for gs, ge, lbl in gap_spans:
            ov = min(t1, ge) - max(t0, gs)
            if ov >= min_ov_idle and ov > best_gap_ov:
                best_gap_ov = ov
                matched_gap_lbl = lbl

        teacher_ctx = extract_teacher_window_context(win_rows, win_times, session_dur_sec, t0, t1)
        teacher_win_intent = match_teacher_window_intent(
            mid_t,
            sp.app_id,
            sp.app_group_tag,
            teacher_ctx["teacher_url_domain"],
            teacher_ctx["teacher_sanitized_title"],
            window_intent_records,
        )

        # =================================================================
        # 행 딕셔너리 조립 (순서: 식별자 -> 현재 물리 -> 과거 단기/장기 -> 미래 참조 -> Teacher 치트키)
        # =================================================================
        row_dict: dict[str, str] = {
            # [A] 식별자 및 원본 앱명 (ID_META_COLUMNS)
            "session_id": session_id,
            "segment_idx": str(seg_idx),
            "seg_start_sec": _fmt_num(t0, 2),
            "seg_end_sec": _fmt_num(t1, 2),
            "app_id": sp.app_id,
            "app_name": sp.app_name,
            # [B] 현재 가변 행 창·전환·게이트 피처 (Student: Live + Final 공용)
            "segment_duration_sec": _fmt_num(dur, 2),
            "app_group_tag": sp.app_group_tag,
            "is_fullscreen": str(sp.is_fullscreen),
            "is_elevated_window": str(sp.is_elevated_window),
            "is_window_hopping_segment": str(sp.is_hopping),
            "brief_switch_cnt": str(sp.brief_switch_cnt),
            "brief_switch_per_min": _fmt_num(brief_switch_per_min, 2),
            "window_switches_per_min": _fmt_num(window_switches_per_min, 2),
            "brief_copy_in_other_win": str(sp.brief_copy_in_other),
            "gate_long_offline_idle": str(gate_long_offline),
            # [C] 현재 행 혼합 분리 & 키보드 분당 정규화 피처 (Student: Live + Final 공용)
            "active_sec_ratio": _fmt_num(active_sec_ratio, 2),
            "max_idle_gap_sec": _fmt_num(max_idle_in_seg, 2),
            "kpm": _fmt_num(kpm, 2),
            "active_only_kpm": _fmt_num(active_only_kpm, 2),
            "hold_mean_ms": _fmt_num(hold_mean, 2),
            "hold_p90_ms": _fmt_num(hold_p90, 2),
            "flight_mean_ms": _fmt_num(flight_mean, 2),
            "flight_std_ms": _fmt_num(flight_std, 2),
            "rollover_ratio": _fmt_num(rollover_ratio, 2),
            "del_ratio": _fmt_num(del_ratio, 2),
            "del_burst_per_min": _fmt_num(del_burst_per_min, 2),
            "enter_per_min": _fmt_num(enter_cnt * per_min_scale, 2),
            "chars_per_enter": _fmt_num(chars_per_enter, 2),
            "post_enter_scroll_drag_flag": str(post_enter_scroll_drag),
            "korean_key_ratio": _fmt_num(korean_ratio, 2),
            "code_sym_ratio": _fmt_num(code_sym_ratio, 2),
            "arrow_per_min": _fmt_num(arrow_per_min, 2),
            "space_per_min": _fmt_num(space_per_min, 2),
            "primary_copy_per_min": _fmt_num(primary_copy_per_min, 2),
            "primary_paste_per_min": _fmt_num(primary_paste_per_min, 2),
            "primary_save_per_min": _fmt_num(primary_save_per_min, 2),
            "primary_shortcut_per_min": _fmt_num(primary_shortcut_per_min, 2),
            # [D] 현재 행 마우스 1획·클릭·드래그·스크롤·IBeam 정독·탭이동 피처 (Student: Live + Final 공용)
            "stroke_per_min": _fmt_num(stroke_per_min, 2),
            "mouse_path_px_per_min": _fmt_num(mouse_path_px_per_min, 1),
            "stroke_straightness": _fmt_num(straightness_mean, 3),
            "stroke_jitter_ratio": _fmt_num(jitter_mean, 3),
            "stroke_jerk_mean": _fmt_num(jerk_mean, 3),
            "pure_click_per_min": _fmt_num(pure_click_per_min, 2),
            "right_click_per_min": _fmt_num(right_click_per_min, 2),
            "phys_drag_per_min": _fmt_num(phys_drag_per_min, 2),
            "phys_drag_px_per_min": _fmt_num(phys_drag_px_per_min, 1),
            "click_hold_mean_ms": _fmt_num(click_hold_mean_ms, 2),
            "click_overshoot_ratio": _fmt_num(overshoot_ratio, 2),
            "active_down_scroll_px_per_min": _fmt_num(act_down_px * per_min_scale, 1),
            "active_up_scroll_px_per_min": _fmt_num(act_up_px * per_min_scale, 1),
            "up_scroll_ratio": _fmt_num(up_scroll_ratio, 2),
            "momentum_scroll_ratio": _fmt_num(momentum_scroll_ratio, 2),
            "scroll_interval_median_ms": _fmt_num(scroll_interval_median_ms, 1),
            "ibeam_cursor_ratio": _fmt_num(ibeam_ratio, 2),
            "ibeam_dwell_sec_ratio": _fmt_num(ibeam_dwell_sec_ratio, 2),
            "text_z_sweep_per_min": _fmt_num(text_z_sweep_per_min, 2),
            "pointing_hand_ratio": _fmt_num(hand_cursor_ratio, 2),
            "estimated_page_tab_moves_per_min": _fmt_num(est_page_tab_moves_per_min, 2),
            # [E] UI 보조 물리 및 시스템 텔레메트리 피처 (Student: Live + Final 공용)
            "max_selected_text_len": str(max_sel_text_len),
            "is_doc_edited": str(is_doc_edited),
            "sys_cpu_pct_mean": _fmt_num(sys_cpu, 2),
            "front_cpu_pct_mean": _fmt_num(front_cpu, 2),
            "term_cpu_pct_max": _fmt_num(term_cpu, 2),
            "gpu_util_pct_mean": _fmt_num(gpu_util, 2),
            "ram_used_pct_mean": _fmt_num(ram_used_pct, 2),
            "sys_dynamic_load_on": str(sys_dynamic_load_on),
            "video_decoder_on": str(video_dec_on),
            "audio_output_on": str(audio_on),
            "media_audio_video_on": str(media_audio_video_on),
            "localhost_port_on": str(localhost_on),
            "clipboard_change_per_min": _fmt_num(clip_change_per_min, 2),
        }

        # [F] 직전 60초 단기 맥락 + 과거/현재 장기·지속시간 스칼라 (Student: Live + Final 공용)
        row_dict.update(prev60)
        row_dict.update(
            {
                "sec_since_work_app": _fmt_num(sec_since_work_app, 1),
                "sec_since_ai_app_send": _fmt_num(sec_since_ai_app_send, 1),
                "prev_15m_work_active_ratio": prev_15m_work_active_str,
                "same_app_dwell_sec": _fmt_num(same_app_dwell_sec, 1),
                "continuous_media_no_input_sec": _fmt_num(cont_media_sec, 1),
                "media_toggle_cnt_5m": str(media_toggle_cnt_5m),
                "idle_run_so_far_sec": _fmt_num(idle_run_so_far_sec, 1),
                "pre_idle_60s_kpm": pre_idle_60s_kpm_str,
                "hold_kpm_slope_5m": _fmt_num(hold_kpm_slope_5m, 3),
                "kpm_slope_5m": _fmt_num(kpm_slope_5m, 2),
                "hold_slope_5m": _fmt_num(hold_slope_5m, 2),
                "prev_5m_max_kpm": _fmt_num(prev_5m_max_kpm, 2),
            }
        )

        # [G] 미래 참조 스칼라 (FUTURE_LEAD_COLUMNS — Model_Final & AI 라벨링 전용, Model_Live 제거)
        row_dict.update(next60)
        row_dict.update(
            {
                "return_to_work_within_5m": ret_work_5m_str,
                "return_to_work_within_10m": ret_work_10m_str,
                "converged_paste_within_5m": conv_paste_5m_str,
                "media_typing_alternation_10m": str(media_typing_alt_10m),
                "next_5m_max_kpm": next_5m_max_kpm_str,
                "total_idle_run_sec": _fmt_num(total_idle_run_sec, 1),
                "resume_3s_immediate": "" if resume_3s_immediate < 0 else str(resume_3s_immediate),
                "post_idle_60s_kpm": post_idle_60s_kpm_str,
                "post_idle_left_work_app": post_idle_left_work_str,
                "post_idle_mouse_first_flag": post_idle_mouse_first_str,
                "post_idle_mouse_jitter": post_idle_mouse_jitter_str,
            }
        )

        # [H] 오프라인 AI 라벨러(Teacher) 전용 문맥 & 가변 설문 동적 봉투 (TEACHER_LABELING_COLUMNS: 16개 고정)
        row_dict.update(teacher_ctx)
        row_dict["teacher_window_intent"] = teacher_win_intent
        row_dict["subject_nickname"] = subject_nickname
        row_dict["is_setup_test"] = str(is_setup_test_flag)

        matched_hint = None
        if parsed_hints:
            for ph in parsed_hints:
                if ph["hs"] <= mid_t <= ph["he"]:
                    matched_hint = ph
                    break

        if matched_hint is not None:
            seg_pre_dict = matched_hint["pre_dict"]
            seg_post_dict = matched_hint["post_dict"]
        elif is_bg_chunk:
            seg_pre_dict = {}
            seg_post_dict = {}
        else:
            seg_pre_dict = base_pre_dict
            seg_post_dict = base_post_dict

        row_dict.update(
            {
                "teacher_gap_label": matched_gap_lbl,
                "teacher_profile_json": profile_json_str,
                "teacher_pre_survey_json": _compact_json(seg_pre_dict),
                "teacher_post_survey_json": _compact_json(seg_post_dict),
                "teacher_survey_summary": _format_survey_brief(
                    seg_pre_dict,
                    seg_post_dict,
                    matched_gap_lbl,
                    teacher_win_intent,
                    is_setup_test_flag,
                ),
                "teacher_extra_meta_json": extra_meta_json_str,
            }
        )
        out_rows.append(row_dict)

    return out_rows


def build_live_only_rows(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    """
    [Model_Live 실시간 0초 예측 결정트리 전용 무누수 데이터셋 변환]
    모든 미래 시점 컬럼(`FUTURE_LEAD_COLUMNS`)과 오프라인 AI 라벨러/설문 전용 치트키 컬럼(`TEACHER_LABELING_COLUMNS`)을
    완전히 제거하여 현재 시점(t <= seg_end_sec)의 순수 물리·맥락 피처만 남깁니다.
    """
    drop_set = set(FUTURE_LEAD_COLUMNS) | set(TEACHER_LABELING_COLUMNS)
    return [{k: v for k, v in r.items() if k not in drop_set} for r in rows]


def build_final_tree_only_rows(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    """
    [Model_Final 사후 확정 결정트리 학습 입력 변환]
    오프라인 AI 라벨러 전용 문자열/설문 치트키(`TEACHER_LABELING_COLUMNS`)만 제거하고
    과거·현재·미래 순수 물리 피처(+ 라벨링 완료 시 타겟/가중치)만 남깁니다.
    """
    drop_set = set(TEACHER_LABELING_COLUMNS)
    return [{k: v for k, v in r.items() if k not in drop_set} for r in rows]


def _is_session_icloud_evicted(session_dir: str) -> bool:
    """iCloud Drive에서 로컬 디스크 블록이 비워진(st_blocks==0) 세션인지 비차단 점검합니다."""
    for fname in (
        "0_session_meta.json",
        "1_keyboard_events.csv",
        "2_mouse_events.csv",
        "3_window_context.csv",
        "4_system_telemetry.csv",
    ):
        fp = os.path.join(session_dir, fname)
        if not os.path.exists(fp):
            continue
        try:
            st = os.stat(fp)
            if st.st_size > 0 and getattr(st, "st_blocks", 1) == 0:
                return True
        except OSError:
            return True
    return False


def discover_v2_session_dirs(
    raw_root: str,
    include_icloud_evicted: bool = False,
    include_setup_test: bool = False,
) -> list[str]:
    """
    `data/raw/` 및 하위 참여자 폴더(`data/raw/<참여자>/raw_...`)를 재귀 탐색하여
    유효한 v2 원시 세션 폴더 목록을 시간·경로순으로 반환합니다.
    """
    if not os.path.isdir(raw_root):
        return []
    dirs: list[str] = []
    skipped_icloud = 0
    skipped_setup = 0

    for cur_root, subdirs, files in os.walk(raw_root):
        subdirs.sort()
        if "0_session_meta.json" in files:
            # 세션 폴더 내부로는 더 이상 재귀 탐색하지 않음
            subdirs[:] = []
            if not include_icloud_evicted and _is_session_icloud_evicted(cur_root):
                skipped_icloud += 1
                continue
            if not include_setup_test:
                try:
                    with open(os.path.join(cur_root, "0_session_meta.json"), "r", encoding="utf-8") as mf:
                        m = json.load(mf)
                    if bool(m.get("is_setup_test", False)):
                        skipped_setup += 1
                        continue
                except Exception:
                    pass
            dirs.append(cur_root)

    if skipped_icloud > 0:
        print(
            f"ℹ️ [iCloud 안내] 클라우드에만 있고 로컬에서 비워진 세션 {skipped_icloud}개는 건너뛰었습니다."
        )
    if skipped_setup > 0:
        print(
            f"ℹ️ [연결 테스트 분리] 5분 연결 테스트 세션 {skipped_setup}개는 본 학습셋에서 자동 제외했습니다. "
            "(--include-setup-test 옵션으로 포함 가능)"
        )
    return sorted(dirs, key=lambda p: (os.path.basename(p), p))


def write_csv_rows(out_path: str, rows: list[dict[str, str]]) -> None:
    if not rows:
        return
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    headers = list(rows[0].keys())
    with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="v2 원시 4-CSV 데이터를 AI 라벨링 및 이원화 결정트리(Model_Final / Model_Live)용 가변 행 CSV로 변환"
    )
    parser.add_argument(
        "--raw-dir",
        default=DEFAULT_RAW_DIR,
        help=f"원시 세션 루트 디렉토리 (기본값: {DEFAULT_RAW_DIR})",
    )
    parser.add_argument(
        "--session-dir",
        default="",
        help="단일 원시 세션 폴더 경로만 지정하여 전처리 실행",
    )
    parser.add_argument(
        "--save-in-session-dir",
        action="store_true",
        help="--session-dir 사용 시 전처리 결과 CSV(final/live)를 해당 세션 폴더 내부에 직접 저장",
    )
    parser.add_argument(
        "--include-setup-test",
        action="store_true",
        help="일괄 탐색 시 5분 연결 테스트(is_setup_test=true) 세션도 함께 포함",
    )
    parser.add_argument(
        "--out",
        default=DEFAULT_OUT_CSV,
        help=f"AI 라벨링 & Model_Final용 마스터 CSV 경로 (기본값: {DEFAULT_OUT_CSV})",
    )
    parser.add_argument(
        "--export-live-csv",
        action="store_true",
        help=f"Model_Live 실시간 0초 예측용 무누수 CSV도 함께 생성 ({DEFAULT_LIVE_ONLY_CSV})",
    )
    parser.add_argument(
        "--save-per-session",
        action="store_true",
        help="세션별 개별 전처리 CSV도 data/processed/sessions_v2/ 하위에 함께 저장",
    )
    args = parser.parse_args()

    # 단일 세션 지정 실행 모드
    if args.session_dir:
        sdir = os.path.abspath(args.session_dir)
        if not os.path.isdir(sdir) or not os.path.isfile(os.path.join(sdir, "0_session_meta.json")):
            raise FileNotFoundError(f"유효한 v2 세션 폴더가 아닙니다 (0_session_meta.json 없음): {sdir}")
        s_rows = process_single_session(sdir)
        if not s_rows:
            print(f"[경고] 생성된 세그먼트 행이 없습니다: {sdir}")
            return
        live_rows = build_live_only_rows(s_rows)
        headers_all = list(s_rows[0].keys())
        headers_live = list(live_rows[0].keys())
        fin_x_cnt = len(get_student_feature_columns(headers_all, mode="final"))
        live_x_cnt = len(get_student_feature_columns(headers_live, mode="live"))

        if args.save_in_session_dir:
            out_final = os.path.join(sdir, "preprocessed_segments_final.csv")
            out_live = os.path.join(sdir, "preprocessed_segments_live.csv")
        else:
            out_final = args.out
            out_live = DEFAULT_LIVE_ONLY_CSV

        write_csv_rows(out_final, s_rows)
        write_csv_rows(out_live, live_rows)

        print("=" * 76)
        print(f"✅ [단일 세션 전처리 완료] {os.path.basename(sdir)} -> {len(s_rows)}개 가변 행(Segment)")
        print("=" * 76)
        print(
            f"1) AI 라벨링 & Model_Final 마스터 표 : {len(s_rows)}행 × {len(headers_all)}컬럼 "
            f"(결정트리 순수 X 피처 {fin_x_cnt}개 + ID 6개 + Teacher/설문 {len(TEACHER_LABELING_COLUMNS)}개)"
        )
        print(f"   -> {out_final}")
        print(
            f"2) Model_Live 실시간 결정트리 무누수 표: {len(live_rows)}행 × {len(headers_live)}컬럼 "
            f"(결정트리 순수 X 피처 {live_x_cnt}개 + ID 6개, 미래/문자열/설문 0%)"
        )
        print(f"   -> {out_live}")
        return

    # 전체 디렉토리 일괄 탐색 실행 모드
    session_dirs = discover_v2_session_dirs(
        args.raw_dir, include_setup_test=args.include_setup_test
    )
    if not session_dirs:
        print(f"[경고] 전처리할 v2 세션 폴더가 없습니다: {args.raw_dir}")
        return

    all_rows: list[dict[str, str]] = []
    print("=" * 76)
    print(f"⚙️ [v2 데이터 전처리기 시작] 대상 세션: {len(session_dirs)}개")
    print("=" * 76)

    for idx, sdir in enumerate(session_dirs, start=1):
        sname = os.path.basename(sdir)
        s_rows = process_single_session(sdir)
        all_rows.extend(s_rows)
        if args.save_per_session and s_rows:
            per_out = os.path.join(DEFAULT_PER_SESSION_DIR, f"{sname}_segments.csv")
            write_csv_rows(per_out, s_rows)
        print(f"  [{idx:02d}/{len(session_dirs):02d}] {sname} -> {len(s_rows)}개 가변 행(Segment) 생성")

    write_csv_rows(args.out, all_rows)
    headers_all = list(all_rows[0].keys()) if all_rows else []
    fin_x_cnt = len(get_student_feature_columns(headers_all, mode="final"))
    print("-" * 76)
    print(
        f"✅ [AI 라벨링 & Model_Final 마스터 CSV] 총 {len(all_rows)}행 × {len(headers_all)}컬럼 "
        f"(순수 X 피처 {fin_x_cnt}개) 저장됨:\n   -> {args.out}"
    )

    if args.export_live_csv and all_rows:
        live_rows = build_live_only_rows(all_rows)
        write_csv_rows(DEFAULT_LIVE_ONLY_CSV, live_rows)
        headers_live = list(live_rows[0].keys())
        live_x_cnt = len(get_student_feature_columns(headers_live, mode="live"))
        print(
            f"✅ [Model_Live 실시간 0초 예측용 CSV] 미래·설문·문자열 컬럼 {len(headers_all) - len(headers_live)}개 제거 "
            f"-> 총 {len(live_rows)}행 × {len(headers_live)}컬럼 (순수 X 피처 {live_x_cnt}개) 저장됨:\n"
            f"   -> {DEFAULT_LIVE_ONLY_CSV}"
        )


if __name__ == "__main__":
    main()

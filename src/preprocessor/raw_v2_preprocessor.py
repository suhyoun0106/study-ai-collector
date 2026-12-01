#!/usr/bin/env python3
"""
공부시간 측정 AI 앱 (v2) — 로우데이터 전처리기 (raw_v2_preprocessor.py)

외부 무거운 의존성 없이 Python 3 표준 라이브러리만으로 고속 동작하며,
`data/raw/` 하위의 v2 원시 세션 폴더(`0_session_meta.json` + `1~4_*.csv`)를 읽어
결정트리(LightGBM) 및 사전 데이터 분석기(`preprocessed_analyzer_v2.py`)에 투입할
**가변 행(Segment) 단위 데이터셋**을 생성합니다.

5대 핵심 보완 설계 100% 반영 명세:
  1. [≤3초 창 전환 무복붙 병합 + 3연속 표류 예외]:
     - 직전 3초 데이터 복붙 절대 금지 (가짜 타수 2배 뻥튀기 및 외부 Cmd+C 단서 증발 방지).
     - `A창 → B창(≤3초) → A창` 복귀 시 행 분할만 안 하고 `A창` 행에 그대로 통합하되,
       스침 발생 시각 기준으로 해당 행에 `brief_switch_cnt`(+ `brief_switch_per_min`)만 정확히 기록.
     - 원래 창 미복귀 상태로 `≤3초` 전환이 3회 이상 연속되면 묶어서 `창 표류(Hopping) 행` 생성.
  2. [가변 행 길이(4~60초) 보정 — 전 횟수 피처 분당 환산율(Rate/min) 통일]:
     - `segment_duration_sec`(`4~60초` 엄수, 동일 창 마지막 자투리 <4초는 마지막 두 청크 균등 분할로 60초 상한 유지)과 함께
       타수·클릭·드래그·스크롤·삭제버스트·단축키·클립보드·창스침·탭이동 등 **모든 횟수/양 피처를 60초 기준 환산율(`_per_min`)로 정규화**.
  3. [절대 시계 기준 `[직전 60초 핵심] + [현재 행] + [직후 60초 핵심]` + 장기 이정표 스칼라 4종]:
     - 가변 행 개수가 아닌 실제 시계 `[t_start-60s, t_start]` 및 `[t_end, t_end+60s]` 요약 사용.
     - 3분 리서치/고민 고립 방지용 장기 이정표 스칼라 4종 정확 탑재:
       ① `sec_since_work_app` (마지막 본업 창 이후 흐른 초, 최대 300초 클리핑)
       ② `return_to_work_within_5m` (향후 5분 내 본업 창 복귀·`Cmd+V` 복붙 수렴 여부 `0/1`, 보조 `converged_paste_within_5m`)
       ③ `total_idle_run_sec` & `resume_3s_immediate` (현재 무입력 구간 전체 연속 길이 및 종료 직후 3초 내 즉각 타건 여부)
       ④ `hold_kpm_slope_5m` (5분 전 대비 타속·Hold Time 변화 복합 기울기 + 개별 `kpm_slope_5m`, `hold_slope_5m`)
  4. [이원화 2개 모델(`Model_Live` + `Model_Final`) 분리 학습 대응 — 가짜 NaN 노이즈 배제]:
     - 단일 모델에 인위적인 30% 빈칸(NaN)을 섞는 대신, 역할별로 2개 모델을 분리 학습하여 양쪽 정확도를 극대화:
       • `Model_Live (실시간 0초 예측용)`: 미래 참조 컬럼(`FUTURE_LEAD_COLUMNS`)을 완전히 제거하고
         오직 `[과거 1분 + 과거 5분 경과·기울기 + 현재 가변 행]`만으로 학습 (`segments_v2_live_only.csv`).
       • `Model_Final (사후 확정용 & 사전 데이터 분석기 공용)`: `[과거 1분 + 현재 가변 행 + 미래 1분 + 5분 수렴·복귀]`
         100% 실측값으로 학습 (`segments_v2_all_sessions.csv`).
     - 두 모델은 출력 22종 로짓 순서·사후 불가능 마스크·개인화 강화학습 잔차(`Δ_RL`) 1벌을 공통 공유하며,
       사후 확정 시 확신도 격차(`15%p+`) 기준 덮어쓰기로 점수 널뛰기(Flip-Flop)를 방지.
  5. [보안 무침해 순수 물리 기반 페이지·탭 이동 횟수 (`estimated_page_tab_moves_per_min`)]:
     - 브라우저 탭 제목·URL 열람 0% 상태에서 ① `Cmd+T/W/R`, `Ctrl+Tab`, `Cmd+Opt+←/→`, `Cmd+[/]` 단축키 +
       ② 트랙패드 좌우 `swipe` + ③ 마우스 측면 4·5번 버튼 + ④ 브라우저 창 최상단 `0~42px`(탭바·주소창) 클릭 횟수 합산.

실행 방법:
  python3 src/preprocessor/raw_v2_preprocessor.py --save-per-session --export-live-csv
"""

from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
import csv
from dataclasses import dataclass, field
import json
import math
import os
import random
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

# 전처리 하이퍼파라미터 상수
MAX_SEGMENT_SEC = 60.0              # 단일 활성창 최대 행 길이(초)
MIN_TAIL_MERGE_SEC = 4.0            # 동일 창 분할 시 최소 보장 청크 길이(초)
BRIEF_SWITCH_MAX_SEC = 3.0          # 초단기 스침 창 전환 임계값(초)
HOPPING_RUN_MIN_COUNT = 3           # 미복귀 연속 ≤3초 전환 시 '창 표류 행' 최소 횟수
STROKE_PAUSE_SPLIT_SEC = 0.12       # 마우스 1획(Stroke) 분리 정지 임계값 (120ms)
CLICK_OVERSHOOT_WIN_SEC = 0.20      # 클릭 직전 오버슈팅 검사 창 (200ms)
BROWSER_TABBAR_HEIGHT_PX = 42.0     # 브라우저 최상단 탭바·주소창 클릭 감지 높이 (0~42px)
IDLE_BLOCK_MIN_SEC = 25.0           # 연속 무입력 블록 추적 최소 길이 (25초 — Q6 기준 동기화, <50초 짧은 멈춤은 현재 행 활동에 흡수)
LONG_OFFLINE_GATE_SEC = 300.0       # 앞단 예외 게이트 장기 무입력 임계값 (5분 = 300초)
CONTEXT_WINDOW_SEC = 60.0           # 전후 단기 맥락 요약 창 (60초)
LONG_HORIZON_SEC = 300.0            # 장기 수렴·기울기 참조 창 (5분 = 300초, 상한 클리핑 기준)

# Model_Final(사후 확정 모델)에서만 사용하며, Model_Live(실시간 모델)에서는 미래 정보 누수 방지를 위해 제외하는 컬럼 목록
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
    "converged_paste_within_5m",
    "total_idle_run_sec",
    "resume_3s_immediate",
    "post_idle_60s_kpm",
    "post_idle_left_work_app",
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
    active_down_px: float       # momentum_phase == 0 하향 스크롤(px)
    active_up_px: float         # momentum_phase == 0 상향 되읽기 스크롤(px)
    momentum_px: float          # momentum_phase > 0 관성 스크롤(px)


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


# =====================================================================
# Step 1: 원시 4-CSV 로드 및 물리 이벤트 선계산
# =====================================================================

CHAR_TOKENS = frozenset({"ALPHA", "DIGIT", "NUMPAD_DIGIT", "CODE_SYM", "PUNCT", "Space"})
DELETE_TOKENS = frozenset({"Backspace", "ForwardDelete", "Primary_Z", "Cmd_Z"})
COPY_TOKENS = frozenset({"Primary_C", "Primary_X", "Cmd_C", "Cmd_X"})
PASTE_TOKENS = frozenset({"Primary_V", "Cmd_V"})
SAVE_TOKENS = frozenset({"Primary_S", "Cmd_S"})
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
    (맥·윈도우 공통 4비트 `mod_mask` 및 구 macOS `modifier_flags` 양방향 호환)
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

    # 구 세션 호환 1: Ctrl+Tab (Cmd 없이 Ctrl만 눌린 Cmd_Tab 토큰)
    if tok == "Cmd_Tab" and sec_on and not prim_on:
        return True
    # 구 세션 호환 2: Cmd+Opt+←/→ 또는 Alt+←/→ 탭·페이지 전환
    if tok in ("Cmd_Other", "Primary_Other") and prim_on and alt_on and zone in ("Other", "Nav_Arrow"):
        return True
    # 구 세션 호환 3: Cmd+[ 또는 Cmd+] 뒤로/앞으로 가기 (R_top 구역 + Shift 해제)
    if tok in ("Cmd_Other", "Primary_Other") and prim_on and not shift_on and not alt_on and zone == "R_top":
        return True
    return False


def parse_keyboard_stream(
    csv_path: str, start_ns: int, start_ep_ms: int
) -> tuple[list[float], list[KeyStrokeItem], list[float], int]:
    """
    1_keyboard_events.csv를 읽어 key_down ↔ key_up 매칭(Hold Time), Flight Time,
    Rollover, 3연속 삭제 버스트, Enter당 타수, 탭·페이지 이동 단축키 시각을 선계산합니다.
    """
    if not os.path.isfile(csv_path):
        return [], [], [], 0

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
            elif is_char or tok in ("Enter", "NumpadEnter"):
                del_streak = 0

            is_del_burst_start = 1 if del_streak == 3 else 0

            c_before_enter = -1
            if tok in ("Enter", "NumpadEnter"):
                c_before_enter = chars_since_enter
                chars_since_enter = 0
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
    return ks_times, key_strokes, tab_shortcut_times, autorepeat_total


def _finalize_stroke(pts: list[tuple[float, float, float, float, float]]) -> MouseStrokeItem | None:
    """
    마우스 1획 포인트 배열 [(t_sec, cx, cy, rdx, rdy), ...]로부터
    실제 미소 이동합 기반 직진성(Straightness), 지터(내적<0 반전율), 저크(Jerk)를 계산합니다.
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
    관성 분리 스크롤(상향 되읽기 vs 하향 vs 관성), 커서 형태, 좌우 스와이프/측면 4·5번 버튼을 선계산합니다.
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
        "nav_mouse_times": [],
        "human_mouse_times": [],
    }
    if not os.path.isfile(csv_path):
        return empty_res

    strokes: list[MouseStrokeItem] = []
    clicks: list[ClickDragItem] = []
    scrolls: list[ScrollItem] = []
    cursor_sample_times: list[float] = []
    cursor_shapes: list[str] = []
    nav_mouse_times: list[float] = []
    human_mouse_times: list[float] = []

    cur_stroke_pts: list[tuple[float, float, float, float, float]] = []
    recent_move_pts: deque[tuple[float, float, float]] = deque()
    active_btn_down: dict[str, tuple[float, float, float, float, int]] = {}
    last_swipe_t = -10.0
    last_cursor_sample_t = -1.0
    # 맥·윈도우 공통 수학적 관성 스크롤(Momentum Decay) 판정 상태값
    prev_scroll_t = -10.0
    prev_scroll_dy = 0.0
    decay_streak = 0

    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        has_legacy_momentum = "momentum_phase" in (reader.fieldnames or [])
        for row in reader:
            ts_ns = _safe_int(row.get("timestamp_ns"), 0)
            ep_ms = _safe_int(row.get("epoch_ms"), 0)
            t_sec = _to_rel_sec(ts_ns, ep_ms, start_ns, start_ep_ms)
            ev = (row.get("event_type") or "").strip()
            cx = _safe_float(row.get("cursor_x"), 0.0)
            cy = _safe_float(row.get("cursor_y"), 0.0)
            rdx = _safe_float(row.get("raw_dx"), 0.0)
            rdy = _safe_float(row.get("raw_dy"), 0.0)
            c_shape = (row.get("cursor_shape") or "Arrow").strip()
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
                    # OS 중립 관성 감쇠 수식: 연속 픽셀 스크롤 장치에서 40ms 이내 동일 방향 & 진폭 단조 감쇠(<=98.5%)가 2스텝 이상 지속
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
                # 마우스 측면 4·5번 버튼 (macOS CGEvent buttonNumber 3, 4) -> 뒤로/앞으로 페이지 이동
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
        "nav_mouse_times": nav_mouse_times,
        "human_mouse_times": human_mouse_times,
    }


def parse_window_and_telemetry(
    win_csv: str, tel_csv: str, start_ns: int, start_ep_ms: int
) -> tuple[list[dict[str, Any]], list[float], list[dict[str, Any]]]:
    """
    3_window_context.csv (창 제목·URL 제외, 앱 식별자·창 좌표·선택글자·수정상태·권한여부만 참조)와
    4_system_telemetry.csv를 로드합니다. (공통 99컬럼 및 구 128컬럼 양방향 호환)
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
                        "selected_text_char_len": max(0, _safe_int(row.get("selected_text_char_len"), 0)),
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
# Step 2: 가변 행(Segment) 분할 (≤3초 무복붙 병합 / 3연속 미복귀 표류 분리 / 최대 60초 엄수)
# =====================================================================

def build_variable_segments(
    win_rows: list[dict[str, Any]],
    session_dur_sec: float,
    ks_times: list[float],
    key_strokes: list[KeyStrokeItem],
    tel_times: list[float],
    tel_rows: list[dict[str, Any]],
) -> tuple[list[WindowSpan], list[float]]:
    """
    반환값:
      - final_segments: 최대 60초(4~60초) 및 >3초 활성창 단위로 정제된 가변 행 리스트
      - all_app_switch_times: 실제 활성창(bundle_id, app_name) 전환이 발생한 모든 원시 시각 리스트
    """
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

    # ≤3초 초단기 창 전환 처리 (데이터 복붙 0% 원칙)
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

        # 연속된 ≤3초 스팬 묶음 추출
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
            # 원래 창 미복귀 상태로 ≤3초 전환이 3회 이상 연속 -> '창 표류(Hopping) 행' 생성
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
            # A창 → B창(≤3초) → 다시 A창 복귀: 복붙 없이 A창 행으로 그대로 흡수 (+스침 횟수 정확히 기록)
            prev_sp = merged_spans[-1]
            nxt_sp = raw_spans[j]
            prev_sp.t_end = nxt_sp.t_end
            prev_sp.brief_events.extend(ev_tuples)
            j += 1  # 뒤이은 A창까지 단일 스팬으로 통합 완료
        elif j < n:
            # A창 → B창(≤3초 거쳐감) → C창(>3초 안착, A != C): 목적지 C창 진입부로 흡수
            raw_spans[j].t_start = t_run_s
            raw_spans[j].brief_events = ev_tuples + raw_spans[j].brief_events
        elif merged_spans and merged_spans[-1].is_hopping == 0:
            # 세션 맨 끝의 ≤3초 스침은 직전 창에 흡수
            merged_spans[-1].t_end = t_run_e
            merged_spans[-1].brief_events.extend(ev_tuples)
        else:
            dom = brief_run[0]
            dom.t_end = t_run_e
            dom.brief_events = ev_tuples
            merged_spans.append(dom)
        i = j

    # 최대 60초 분할 (자투리 <4초 발생 시 마지막 2개 구간 균등 분할로 4~60초 상·하한 완벽 준수)
    final_segments: list[WindowSpan] = []
    for sp in merged_spans:
        total_len = sp.t_end - sp.t_start
        if total_len <= MAX_SEGMENT_SEC or sp.is_hopping == 1:
            final_segments.append(sp)
            continue

        chunks: list[tuple[float, float]] = []
        cur = sp.t_start
        while (sp.t_end - cur) > MAX_SEGMENT_SEC + 1e-6:
            rem_after_60 = sp.t_end - (cur + MAX_SEGMENT_SEC)
            if 0.0 < rem_after_60 < MIN_TAIL_MERGE_SEC:
                # 예: 남은 63초를 60초+3초나 63초(>60초)로 만들지 않고 31.5초 + 31.5초로 분할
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
            # 스침 발생 시각(ev_t)이 현재 [cs, ce] 청크에 속한 이벤트만 정확히 배정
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
# Step 3: 구간 피처 계산 · 전후 60초 맥락 · 5분 장기 이정표 4종 · 앞단 게이트
# =====================================================================

def build_human_idle_blocks(
    ks_times: list[float], human_mouse_times: list[float], session_dur_sec: float
) -> list[tuple[float, float, int]]:
    """
    세션 전체에서 연속 무입력 블록(>=15초) 목록을 선계산합니다.
    반환 원소: (gap_start, gap_end, resume_3s_immediate)
      - resume_3s_immediate: 무입력 종료 직후 첫 3.0초 내에 곧바로 키보드 타건이 나왔으면 1(고민/필기),
        마우스만 흔들거나 타건이 없었으면 0(멍때림/자리이탈). 세션 끝까지 무입력 지속 시 -1.
    """
    merged_inputs = sorted(ks_times + human_mouse_times)
    if not merged_inputs:
        return [(0.0, session_dur_sec, -1)] if session_dur_sec >= IDLE_BLOCK_MIN_SEC else []

    blocks: list[tuple[float, float, int]] = []
    pts = [0.0] + merged_inputs + [session_dur_sec]
    for idx in range(len(pts) - 1):
        g0, g1 = pts[idx], pts[idx + 1]
        if (g1 - g0) >= IDLE_BLOCK_MIN_SEC:
            if g1 >= session_dur_sec - 0.5:
                imm_key = -1
            else:
                k_lo = bisect_left(ks_times, g1 - 0.05)
                imm_key = 1 if (k_lo < len(ks_times) and ks_times[k_lo] <= g1 + 3.0) else 0
            blocks.append((g0, g1, imm_key))
    return blocks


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

    # 원시 앱 전환 횟수 (≤3초 스침 포함 전체 실제 활성창 이동 횟수)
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


def process_single_session(session_dir: str) -> list[dict[str, str]]:
    """단일 v2 세션 폴더를 읽어 가변 행(Segment) 피처 딕셔너리 리스트를 반환합니다."""
    meta_path = os.path.join(session_dir, "0_session_meta.json")
    if not os.path.isfile(meta_path):
        return []

    with open(meta_path, "r", encoding="utf-8") as f:
        meta = json.load(f)

    session_id = meta.get("session_id") or os.path.basename(session_dir)
    start_ns = _safe_int(meta.get("start_mono_ns"), 0)
    start_ep_ms = _safe_int(meta.get("start_epoch_ms"), 0)
    session_dur_sec = max(1.0, _safe_float(meta.get("duration_sec"), 0.0))

    kb_csv = os.path.join(session_dir, "1_keyboard_events.csv")
    ms_csv = os.path.join(session_dir, "2_mouse_events.csv")
    wn_csv = os.path.join(session_dir, "3_window_context.csv")
    tl_csv = os.path.join(session_dir, "4_system_telemetry.csv")

    ks_times, key_strokes, tab_sc_times, _autorep_cnt = parse_keyboard_stream(
        kb_csv, start_ns, start_ep_ms
    )
    mouse_data = parse_mouse_stream(ms_csv, start_ns, start_ep_ms)
    win_rows, tel_times, tel_rows = parse_window_and_telemetry(
        wn_csv, tl_csv, start_ns, start_ep_ms
    )
    win_times = [r["t_sec"] for r in win_rows]

    segments, all_app_switch_times = build_variable_segments(
        win_rows, session_dur_sec, ks_times, key_strokes, tel_times, tel_rows
    )
    seg_starts = [s.t_start for s in segments]

    idle_blocks = build_human_idle_blocks(
        ks_times, mouse_data["human_mouse_times"], session_dur_sec
    )

    q6_spans: list[tuple[float, float, str]] = []
    for g in meta.get("post_q6_labeled_gaps") or []:
        lbl = (g.get("selected_label") or "").strip()
        if not lbl or lbl.startswith("⏭️"):
            continue
        gs = _to_rel_sec(_safe_int(g.get("start_mono_ns"), 0), 0, start_ns, start_ep_ms)
        ge = _to_rel_sec(_safe_int(g.get("end_mono_ns"), 0), 0, start_ns, start_ep_ms)
        if ge > gs:
            q6_spans.append((gs, ge, lbl))

    # 상시 백그라운드 롤링 청크 모드: 일시정지/설문팝업 구간 및 다중 설문 힌트 시간표 파싱
    is_bg_chunk = meta.get("collection_mode") == "background_rolling_chunk"
    excluded_spans: list[tuple[float, float]] = []
    for sp_list_key in ("pause_spans", "ui_contamination_spans"):
        for sp_obj in meta.get(sp_list_key) or []:
            es = _to_rel_sec(_safe_int(sp_obj.get("start_ns"), 0), 0, start_ns, start_ep_ms)
            ee = _to_rel_sec(_safe_int(sp_obj.get("end_ns"), 0), 0, start_ns, start_ep_ms)
            if ee > es:
                excluded_spans.append((es, ee))

    parsed_hints: list[dict[str, Any]] = []
    for h in meta.get("survey_hints") or []:
        hs = _to_rel_sec(_safe_int(h.get("start_mono_ns"), 0), _safe_int(h.get("start_epoch_ms"), 0), start_ns, start_ep_ms)
        he = _to_rel_sec(_safe_int(h.get("end_mono_ns"), 0), _safe_int(h.get("end_epoch_ms"), 0), start_ns, start_ep_ms)
        if he <= hs:
            he = session_dur_sec
        h_pre = h.get("pre_survey") or {}
        h_post = h.get("post_survey") or {}
        for g in h_post.get("q6_labeled_gaps") or []:
            lbl = (g.get("selected_label") or "").strip()
            if lbl and not lbl.startswith("⏭️"):
                gs = _to_rel_sec(_safe_int(g.get("start_mono_ns"), 0), 0, start_ns, start_ep_ms)
                ge = _to_rel_sec(_safe_int(g.get("end_mono_ns"), 0), 0, start_ns, start_ep_ms)
                if ge > gs:
                    q6_spans.append((gs, ge, lbl))
        parsed_hints.append({
            "hs": hs,
            "he": he,
            "q1": (h_pre.get("q1_intent") or "").strip(),
            "q2": " | ".join(h_pre.get("q2_tasks") or []),
            "q3": " | ".join(h_pre.get("q3_offline") or []),
            "q4": (h_pre.get("q4_condition") or "").strip(),
            "q5": (h_post.get("q5_focus") or "").strip(),
            "q7": (h_post.get("q7_stuck") or "").strip(),
            "q8": (h_post.get("q8_fatigue") or "").strip(),
            "memo": (h_post.get("optional_memo") or "").strip(),
        })

    q1_intent = (meta.get("pre_q1_session_intent") or "").strip()
    q2_tasks = " | ".join(meta.get("pre_q2_task_types") or [])
    q3_offline = " | ".join(meta.get("pre_q3_offline_tools") or [])
    q4_cond = (meta.get("pre_q4_pre_condition") or "").strip()
    q5_focus = (meta.get("post_q5_focus_score") or "").strip()
    q7_stuck = (meta.get("post_q7_stuck_level") or "").strip()
    q8_fatigue = (meta.get("post_q8_post_fatigue") or "").strip()
    opt_memo = (meta.get("optional_memo") or "").strip()

    out_rows: list[dict[str, str]] = []
    last_work_end_sec: float | None = None

    for seg_idx, sp in enumerate(segments):
        t0, t1 = sp.t_start, sp.t_end
        mid_t = 0.5 * (t0 + t1)
        if excluded_spans and any(es <= mid_t <= ee for es, ee in excluded_spans):
            continue
        dur = max(0.1, t1 - t0)
        per_min_scale = 60.0 / dur

        # 1) 현재 행 키보드 피처 집계 (모든 횟수 피처 분당 환산율 통일)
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

        # 2) 현재 행 마우스 1획 · 클릭 · 드래그 · 스크롤 피처 집계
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

        cs_seg = _slice_by_time(mouse_data["cursor_sample_times"], mouse_data["cursor_shapes"], t0, t1)
        ibeam_ratio = (100.0 * sum(1 for c in cs_seg if "IBeam" in c) / len(cs_seg)) if cs_seg else 0.0
        hand_cursor_ratio = (
            100.0 * sum(1 for c in cs_seg if "PointingHand" in c) / len(cs_seg) if cs_seg else 0.0
        )

        # 3) 보안 무침해 순수 물리 기반 페이지·탭 이동 추정 (문자열 열람 0%)
        #    ① 단축키(Cmd+T/W/R, Ctrl+Tab, Cmd+Opt+←/→, Cmd+[/])
        #    ② 트랙패드 좌우 swipe + ③ 마우스 측면 4·5번 버튼
        #    ④ 브라우저 최상단 0~42px 탭바·주소창 좌클릭 횟수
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

        # 구간 내 활성창 스침·전환 분당 환산율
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

        # 5) 창 문맥 및 시스템 동적 부하·미디어 집계
        wn_seg = _slice_by_time(win_times, win_rows, t0, t1)
        max_sel_text_len = max((r["selected_text_char_len"] for r in wn_seg), default=0)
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

        # 7) 장기 이정표 스칼라 4종 산출
        # [스칼라 ①] sec_since_work_app: 마지막 본업 창 이후 흐른 초 (최대 300초 클리핑)
        if sp.app_group_tag in WORK_CONVERGENCE_GROUPS:
            sec_since_work_app = 0.0
            last_work_end_sec = t1
        else:
            raw_elapsed = (t0 - last_work_end_sec) if last_work_end_sec is not None else t0
            sec_since_work_app = min(LONG_HORIZON_SEC, max(0.0, raw_elapsed))

        # [스칼라 ②] return_to_work_within_5m (& converged_paste_within_5m): 향후 5분 내 본업 복귀·복붙 수렴
        ret_work_5m_str = "0"
        conv_paste_5m_str = "0"
        horizon_end = min(session_dur_sec, t1 + LONG_HORIZON_SEC)
        ret_found = False
        paste_found = False
        for fut_j in range(seg_idx + 1, len(segments)):
            fsp = segments[fut_j]
            if fsp.t_start > horizon_end:
                break
            if fsp.app_group_tag in WORK_CONVERGENCE_GROUPS:
                ret_found = True
                f_ks = _slice_by_time(ks_times, key_strokes, fsp.t_start, min(horizon_end, fsp.t_end))
                if any(k.key_token in PASTE_TOKENS for k in f_ks):
                    paste_found = True
                    break
        if ret_found:
            ret_work_5m_str = "1"
            conv_paste_5m_str = "1" if paste_found else "0"
        elif (session_dur_sec - t1) < 30.0:
            # 세션 종료 직전 30초 미만이라 미래 5분 확인이 불가능한 경우 NaN(빈값) 처리
            ret_work_5m_str = ""
            conv_paste_5m_str = ""

        # [스칼라 ③] 무입력 블록 스칼라 & 2~5분 중기 무입력 고립 방지용 전후 앵커 3종
        #   - Live+Final 공용: idle_run_so_far_sec, pre_idle_60s_kpm (멈추기 직전 60초 타속 기억)
        #   - Final 전용: total_idle_run_sec, resume_3s_immediate, post_idle_60s_kpm, post_idle_left_work_app
        idle_run_so_far_sec = max_idle_in_seg
        total_idle_run_sec = max_idle_in_seg
        resume_3s_immediate = -1
        pre_idle_60s_kpm_str = ""
        post_idle_60s_kpm_str = ""
        post_idle_left_work_str = ""

        for g0, g1, imm_k in idle_blocks:
            ov = min(t1, g1) - max(t0, g0)
            if ov >= 5.0 and (g1 - g0) >= total_idle_run_sec:
                total_idle_run_sec = g1 - g0
                idle_run_so_far_sec = max(idle_run_so_far_sec, min(t1, g1) - g0)
                resume_3s_immediate = imm_k

                # 멈추기 직전 60초 [g0-60s, g0] 타속
                pre_s = max(0.0, g0 - CONTEXT_WINDOW_SEC)
                if (g0 - pre_s) >= 5.0:
                    ks_pre = _slice_by_time(ks_times, key_strokes, pre_s, g0)
                    pre_idle_60s_kpm_str = _fmt_num(len(ks_pre) * (60.0 / (g0 - pre_s)), 2)

                # 멈춤 종료 직후 60초 [g1, g1+60s] 타속 폭발량 및 타 창 이탈 여부
                post_e = min(session_dur_sec, g1 + CONTEXT_WINDOW_SEC)
                if (post_e - g1) >= 5.0:
                    ks_post = _slice_by_time(ks_times, key_strokes, g1, post_e)
                    post_idle_60s_kpm_str = _fmt_num(len(ks_post) * (60.0 / (post_e - g1)), 2)

                    left_work = 0
                    p_idx = max(0, bisect_right(seg_starts, g1) - 1)
                    for pj in range(p_idx, len(segments)):
                        psp = segments[pj]
                        if psp.t_start >= post_e:
                            break
                        if min(post_e, psp.t_end) - max(g1, psp.t_start) > 1.0:
                            if psp.app_group_tag not in WORK_CONVERGENCE_GROUPS:
                                left_work = 1
                                break
                    post_idle_left_work_str = str(left_work)

        # [스칼라 ④] hold_kpm_slope_5m (5분 전 대비 타속·Hold Time 변화 기울기: 양수=숙고 돌파, 음수=피로 침하)
        p5_start = max(0.0, t1 - LONG_HORIZON_SEC)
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
            # 타속 회복(+)과 Hold 날카로워짐(-hold_slope)을 결합한 활력 돌파 지표
            hold_kpm_slope_5m = (kpm_slope_5m / 50.0) - (hold_slope_5m / 25.0)
        else:
            kpm_slope_5m = 0.0
            hold_slope_5m = 0.0
            hold_kpm_slope_5m = 0.0

        # 8) 앞단 예외 게이트: [5분+ 완전 무입력] AND [동적 부하 OFF] AND [오디오/비디오 OFF]
        #    ※ Windows 관리자 권한 창(is_elevated_window=1)은 UIPI 보안 장벽으로 일반 권한 앱의 입력 수신이
        #       차단되므로, 멍때림(D8)/장기 오프라인으로 억울하게 오판하지 않도록 게이트에서 즉시 제외(0 고정)합니다!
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
                and media_audio_video_on == 0
            )
            else 0
        )

        # 9) Q6 구간 라벨 매칭
        matched_q6 = ""
        best_q6_ov = 0.0
        for gs, ge, lbl in q6_spans:
            ov = min(t1, ge) - max(t0, gs)
            if ov >= 5.0 and ov > best_q6_ov:
                best_q6_ov = ov
                matched_q6 = lbl

        row_dict: dict[str, str] = {
            # 식별자 및 시간·창 기본 정보 (맥·윈도우 OS 중립 공통 명칭)
            "session_id": session_id,
            "segment_idx": str(seg_idx),
            "seg_start_sec": _fmt_num(t0, 2),
            "seg_end_sec": _fmt_num(t1, 2),
            "segment_duration_sec": _fmt_num(dur, 2),
            "app_id": sp.app_id,
            "app_name": sp.app_name,
            "app_group_tag": sp.app_group_tag,
            "is_fullscreen": str(sp.is_fullscreen),
            "is_elevated_window": str(sp.is_elevated_window),
            "is_window_hopping_segment": str(sp.is_hopping),
            "brief_switch_cnt": str(sp.brief_switch_cnt),
            "brief_switch_per_min": _fmt_num(brief_switch_per_min, 2),
            "window_switches_per_min": _fmt_num(window_switches_per_min, 2),
            "brief_copy_in_other_win": str(sp.brief_copy_in_other),
            "gate_long_offline_idle": str(gate_long_offline),
            # 현재 행 혼합 분리 & 키보드 분당 정규화 피처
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
            "korean_key_ratio": _fmt_num(korean_ratio, 2),
            "code_sym_ratio": _fmt_num(code_sym_ratio, 2),
            "arrow_per_min": _fmt_num(arrow_per_min, 2),
            "space_per_min": _fmt_num(space_per_min, 2),
            "primary_copy_per_min": _fmt_num(primary_copy_per_min, 2),
            "primary_paste_per_min": _fmt_num(primary_paste_per_min, 2),
            "primary_save_per_min": _fmt_num(primary_save_per_min, 2),
            "primary_shortcut_per_min": _fmt_num(primary_shortcut_per_min, 2),
            # 현재 행 마우스 1획 · 클릭 · 드래그 · 스크롤 · 탭이동 분당 정규화 피처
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
            "ibeam_cursor_ratio": _fmt_num(ibeam_ratio, 2),
            "pointing_hand_ratio": _fmt_num(hand_cursor_ratio, 2),
            "estimated_page_tab_moves_per_min": _fmt_num(est_page_tab_moves_per_min, 2),
            # UI 보조 및 시스템 텔레메트리 피처 (맥·윈도우 100% 공통 지표)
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

        row_dict.update(prev60)
        row_dict.update(next60)

        # 장기 5분 이정표 스칼라 & 무입력 전후 앵커 결합
        row_dict.update(
            {
                "sec_since_work_app": _fmt_num(sec_since_work_app, 1),
                "idle_run_so_far_sec": _fmt_num(idle_run_so_far_sec, 1),
                "pre_idle_60s_kpm": pre_idle_60s_kpm_str,
                "hold_kpm_slope_5m": _fmt_num(hold_kpm_slope_5m, 3),
                "kpm_slope_5m": _fmt_num(kpm_slope_5m, 2),
                "hold_slope_5m": _fmt_num(hold_slope_5m, 2),
                "return_to_work_within_5m": ret_work_5m_str,
                "converged_paste_within_5m": conv_paste_5m_str,
                "total_idle_run_sec": _fmt_num(total_idle_run_sec, 1),
                "resume_3s_immediate": "" if resume_3s_immediate < 0 else str(resume_3s_immediate),
                "post_idle_60s_kpm": post_idle_60s_kpm_str,
                "post_idle_left_work_app": post_idle_left_work_str,
            }
        )

        # 학습용 설문 라벨 메타데이터 부착 (백그라운드 롤링 청크는 구간별 스탬프 매칭)
        matched_hint = None
        if parsed_hints:
            for ph in parsed_hints:
                if ph["hs"] <= mid_t <= ph["he"]:
                    matched_hint = ph
                    break

        if matched_hint is not None:
            row_dict.update(
                {
                    "q1_session_intent": matched_hint["q1"],
                    "q2_task_types": matched_hint["q2"],
                    "q3_offline_tools": matched_hint["q3"],
                    "q4_pre_condition": matched_hint["q4"],
                    "q5_focus_score": matched_hint["q5"],
                    "q6_gap_label": matched_q6,
                    "q7_stuck_level": matched_hint["q7"],
                    "q8_post_fatigue": matched_hint["q8"],
                    "session_memo": matched_hint["memo"],
                }
            )
        elif is_bg_chunk:
            row_dict.update(
                {
                    "q1_session_intent": "Unlabeled_Background",
                    "q2_task_types": "",
                    "q3_offline_tools": "",
                    "q4_pre_condition": "",
                    "q5_focus_score": "",
                    "q6_gap_label": matched_q6,
                    "q7_stuck_level": "",
                    "q8_post_fatigue": "",
                    "session_memo": "",
                }
            )
        else:
            row_dict.update(
                {
                    "q1_session_intent": q1_intent,
                    "q2_task_types": q2_tasks,
                    "q3_offline_tools": q3_offline,
                    "q4_pre_condition": q4_cond,
                    "q5_focus_score": q5_focus,
                    "q6_gap_label": matched_q6,
                    "q7_stuck_level": q7_stuck,
                    "q8_post_fatigue": q8_fatigue,
                    "session_memo": opt_memo,
                }
            )
        out_rows.append(row_dict)

    return out_rows


def build_live_only_rows(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    """
    [Model_Live 실시간 0초 예측 학습용 데이터셋 변환]
    미래 시점(t > seg_end_sec)을 참조하는 `FUTURE_LEAD_COLUMNS` 12개 컬럼을 완전히 제거하여,
    오직 `[과거 1분(prev60_*) + 과거 5분 경과·기울기 + 현재 행]` 피처만 남긴 무누수(Zero-Leakage) 행 리스트를 반환합니다.
    """
    drop_set = set(FUTURE_LEAD_COLUMNS)
    return [{k: v for k, v in r.items() if k not in drop_set} for r in rows]


def _is_session_icloud_evicted(session_dir: str) -> bool:
    """iCloud Drive에서 로컬 디스크 블록이 비워진(st_blocks==0) 세션인지 비차단(stat)으로 점검합니다."""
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


def discover_v2_session_dirs(raw_root: str, include_icloud_evicted: bool = False) -> list[str]:
    if not os.path.isdir(raw_root):
        return []
    dirs: list[str] = []
    skipped_icloud = 0
    for name in sorted(os.listdir(raw_root)):
        full = os.path.join(raw_root, name)
        if os.path.isdir(full) and os.path.exists(os.path.join(full, "0_session_meta.json")):
            if not include_icloud_evicted and _is_session_icloud_evicted(full):
                skipped_icloud += 1
                continue
            dirs.append(full)
    if skipped_icloud > 0:
        print(
            f"ℹ️ [iCloud 안내] 클라우드에만 있고 로컬에서 비워진 세션 {skipped_icloud}개는 다운로드 대기 방지를 위해 건너뛰었습니다."
        )
    return dirs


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
        description="v2 원시 4-CSV 데이터를 가변 행(Segment) 단위 전처리 데이터셋(Final / Live)으로 변환"
    )
    parser.add_argument(
        "--raw-dir",
        default=DEFAULT_RAW_DIR,
        help=f"원시 세션 루트 디렉토리 (기본값: {DEFAULT_RAW_DIR})",
    )
    parser.add_argument(
        "--out",
        default=DEFAULT_OUT_CSV,
        help=f"Model_Final 사후확정 및 사전 데이터 분석기용 전체 맥락 CSV 경로 (기본값: {DEFAULT_OUT_CSV})",
    )
    parser.add_argument(
        "--export-live-csv",
        action="store_true",
        help=f"Model_Live 실시간 0초 예측용(미래 컬럼 제외) CSV도 함께 생성 ({DEFAULT_LIVE_ONLY_CSV})",
    )
    parser.add_argument(
        "--save-per-session",
        action="store_true",
        help="세션별 개별 전처리 CSV도 data/processed/sessions_v2/ 하위에 함께 저장",
    )
    args = parser.parse_args()

    session_dirs = discover_v2_session_dirs(args.raw_dir)
    if not session_dirs:
        print(f"[경고] 전처리할 v2 세션 폴더가 없습니다: {args.raw_dir}")
        return

    all_rows: list[dict[str, str]] = []
    print("=" * 72)
    print(f"⚙️ [v2 데이터 전처리기 시작] 대상 세션: {len(session_dirs)}개")
    print("=" * 72)

    for idx, sdir in enumerate(session_dirs, start=1):
        sname = os.path.basename(sdir)
        s_rows = process_single_session(sdir)
        all_rows.extend(s_rows)
        if args.save_per_session and s_rows:
            per_out = os.path.join(DEFAULT_PER_SESSION_DIR, f"{sname}_segments.csv")
            write_csv_rows(per_out, s_rows)
        print(f"  [{idx:02d}/{len(session_dirs):02d}] {sname} -> {len(s_rows)}개 가변 행(Segment) 생성")

    write_csv_rows(args.out, all_rows)
    col_cnt = len(all_rows[0].keys()) if all_rows else 0
    print("-" * 72)
    print(f"✅ [Model_Final & 사전 분석기용 전체 맥락 CSV] 총 {len(all_rows)}행 × {col_cnt}컬럼 저장됨:")
    print(f"   -> {args.out}")

    if args.export_live_csv:
        live_rows = build_live_only_rows(all_rows)
        write_csv_rows(DEFAULT_LIVE_ONLY_CSV, live_rows)
        live_col_cnt = len(live_rows[0].keys()) if live_rows else 0
        print(
            f"✅ [Model_Live 실시간 0초 예측용 CSV] 미래 컬럼 {col_cnt - live_col_cnt}개 제거 "
            f"-> 총 {len(live_rows)}행 × {live_col_cnt}컬럼 저장됨:\n   -> {DEFAULT_LIVE_ONLY_CSV}"
        )


if __name__ == "__main__":
    main()

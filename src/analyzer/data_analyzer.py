#!/usr/bin/env python3
"""
공부시간 측정 AI 앱 — 핵심 14개 물리 피처 & ±5분 맥락 기반 데이터 정밀 분석기 (data_analyzer.py)

외부 패키지(matplotlib, pandas, sklearn 등) 설치 없이 Python 3 표준 라이브러리만으로 동작하며,
터미널에 분석할 CSV 경로를 넣으면:
  1) 터미널 핵심 요약 출력
  2) 인터랙티브 시각 대시보드 HTML 리포트 (*_analysis_report.html) — 차트/산점도/타임라인/툴팁/필터 포함
  3) 문서화·AI 협업·노션 공유용 마크다운 요약본 (*_analysis_summary.md)
을 자동 생성합니다.

사용법:
  python3 src/analyzer/data_analyzer.py <CSV_파일_경로>
  python3 src/analyzer/data_analyzer.py data/processed/merged_15_sessions_14features.csv --open
  python3 src/analyzer/data_analyzer.py   # 인자 생략 시 대화형 경로 입력
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
import os
import random
import shlex
import statistics
import sys
import webbrowser
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any


PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DEFAULT_CSV_PATH = os.path.join(
    PROJECT_ROOT, "data", "processed", "merged_15_sessions_14features.csv"
)
DEFAULT_MERGED_NOTES = os.path.join(
    PROJECT_ROOT, "data", "processed", "merged_15_session_notes.csv"
)
DEFAULT_RAW_NOTES = os.path.join(PROJECT_ROOT, "data", "raw", "session_notes.csv")
DEFAULT_REPORT_DIR = os.path.join(PROJECT_ROOT, "data", "processed", "reports")

# 상위 대장 피처 4개 + 세부 정밀 피처 11개 컬럼 (방향키/Enter 분리 보존 = 체류시간 포함 총 15개 수치 컬럼)
FEATURE_SPECS = [
    # (컬럼명, 그룹, 짧은이름, 단위, 설명)
    ("체류_시간(초)", "상위 대장 (Macro)", "체류시간", "초", "한 창에 머무른 구간 길이 (최대 60초 분할)"),
    ("실제_활동_비율(%)", "상위 대장 (Macro)", "활동비율", "%", "구간 내 실제 키보드/마우스 입력이 발생한 시간 비율"),
    ("최장_무입력_공백(초)", "상위 대장 (Macro)", "최장공백", "초", "구간 내 가장 길게 멈춰 있던 연속 무입력 시간"),
    ("타자속도(KPM)", "상위 대장 (Macro)", "타자속도(KPM)", "타/분", "분당 타건수 — 키보드 중심군(≥15) vs 마우스 중심군 분기"),
    ("키_간격_Flight_표준편차(ms)", "키보드 세부", "Flight편차", "ms", "타건 간격 흔들림 — 낮으면 고속 Flow, 높으면 숙고형 타이핑"),
    ("오타수정_비율(%)", "키보드 세부", "오타수정율", "%", "전체 타건 대비 Backspace 비율 — 막힘·수정·피로도 감지"),
    ("Enter_횟수", "키보드 세부", "Enter횟수", "회", "줄바꿈 및 AI 프롬프트/터미널 명령어 전송 신호"),
    ("방향키_횟수", "키보드 세부", "방향키횟수", "회", "커서 이동을 통한 기존 문서·코드 수정 및 리팩토링 신호"),
    ("단축키_조합(Cmd/Ctrl+키)", "마우스·조작 세부", "단축키조합", "회", "복사·붙여넣기·저장 등 의도적 편집/디버깅 조작"),
    ("순수_단발클릭_횟수", "마우스·조작 세부", "순수단발클릭", "회", "좌클릭 - 좌드래그 완료횟수 (드래그 정독 거품을 제거한 순수 클릭)"),
    ("클릭_유지시간_평균(ms)", "마우스·조작 세부", "클릭유지시간", "ms", "클릭 버튼 홀드 시간 — 길면(350ms+) 형광펜식 드래그 정독"),
    ("좌드래그_이동거리(px)", "마우스·조작 세부", "좌드래그거리", "px", "마우스 좌클릭 드래그 이동량 — 능동 정독 및 캔버스 조작 핵심 지표"),
    ("휠_스크롤_이벤트", "마우스·조작 세부", "휠스크롤", "회", "문서 탐색(짧은 체류) vs 스크롤 정독(긴 체류) 구분"),
    ("궤적_직선성(Straightness)", "마우스·조작 세부", "궤적직선성", "0~1", "직선변위/총이동거리 — 목적 있는 이동(높음) vs 배회(낮음)"),
    ("방향_급전환_흔들림(Jitter)", "마우스·조작 세부", "방향흔들림(Jitter)", "회", "마우스 급격한 방향 전환 횟수 — 피로·산만·가짜 활성화 감지"),
]

# 세부 행동 후보 팔레트 및 메타 정의
SUBGROUP_META = {
    "0_초단기전환": {
        "macro": "⚡ 전환 노이즈 (<3초)",
        "label": "0. 초단기 창 전환 (<3초)",
        "color": "#94a3b8",
        "desc": "창 전환 중 스쳐 지나간 3초 미만 구간 (삭제 대신 인접 구간 병합 권장)",
    },
    "1A_고밀도타이핑": {
        "macro": "⌨️ 키보드 중심군",
        "label": "1-A. 고밀도 Flow 타이핑",
        "color": "#2563eb",
        "desc": "KPM ≥ 80 & 일정한 리듬으로 막힘없이 작성하는 고몰입 출력 상태",
    },
    "1B_숙고형타이핑": {
        "macro": "⌨️ 키보드 중심군",
        "label": "1-B. 숙고형(저밀도) 타이핑",
        "color": "#3b82f6",
        "desc": "생각을 정리하며 천천히 치거나 멈췄다 치기를 반복하는 기획·설계 타이핑",
    },
    "1C_문서코드수정": {
        "macro": "⌨️ 키보드 중심군",
        "label": "1-C. 문서·코드 수정/편집",
        "color": "#60a5fa",
        "desc": "방향키 이동 또는 오타수정(Backspace)·단축키 비중이 높은 구조 수정 상태",
    },
    "1D_입력후대기혼합": {
        "macro": "⌨️ 키보드 중심군",
        "label": "1-D. 프롬프트·명령 입력+대기 혼합",
        "color": "#818cf8",
        "desc": "타이핑 후 Enter를 누르고 한 창 안에서 15초 이상 응답/결과를 기다린 복합 구간",
    },
    "2A_능동드래그정독": {
        "macro": "🖱️ 마우스 중심군",
        "label": "2-A. 능동 드래그 정독",
        "color": "#059669",
        "desc": "텍스트에 블록을 씌우거나 길게 누르며(드래그 ≥250px/분) 꼼꼼히 읽는 상태",
    },
    "2B_스크롤정독": {
        "macro": "🖱️ 마우스 중심군",
        "label": "2-B. 스크롤 정독",
        "color": "#10b981",
        "desc": "한 창에 20초 이상 머물며 휠 스크롤로 문서를 읽어 내려가는 상태",
    },
    "2C_빠른탐색스캔": {
        "macro": "🖱️ 마우스 중심군",
        "label": "2-C. 빠른 탐색·창 스캔",
        "color": "#34d399",
        "desc": "3~20초 사이로 빠르게 자료 위치나 탭을 확인하며 넘기는 탐색 행동",
    },
    "2D_UI조작디버깅": {
        "macro": "🖱️ 마우스 중심군",
        "label": "2-D. UI 조작·디버깅·구조화",
        "color": "#f59e0b",
        "desc": "순수 단발클릭이나 단축키(Cmd+C/V 등) 중심의 레이아웃/실행/조작 상태",
    },
    "2E_가짜활성배회": {
        "macro": "🖱️ 마우스 중심군",
        "label": "2-E. 커서 배회·가짜 활성화 의심",
        "color": "#ef4444",
        "desc": "직선성이 매우 낮고(<0.12) 흔들림(Jitter)만 많은 무목적 마우스 움직임",
    },
    "2F_미세마우스숙고": {
        "macro": "🖱️ 마우스 중심군",
        "label": "2-F. 저강도 마우스·눈으로 읽기",
        "color": "#14b8a6",
        "desc": "마우스를 살짝만 건드리며 화면을 눈으로 읽거나 생각하는 반정지 구간",
    },
    "3A_실행응답대기": {
        "macro": "⏸️ 무입력 정지군",
        "label": "3-A. AI·실행 응답 대기 (Lag 맥락)",
        "color": "#8b5cf6",
        "desc": "직전 구간 Enter 입력 또는 AI/터미널 직후 이어진 무입력 대기 구간",
    },
    "3B_깊은숙고노트필기": {
        "macro": "⏸️ 무입력 정지군",
        "label": "3-B. 깊은 숙고·묵독·손필기 (Lead 맥락)",
        "color": "#a855f7",
        "desc": "연속 무입력 <180초이면서 앞뒤 5분 내 활발한 타이핑/정독이 이어지는 생산적 정지",
    },
    "3C_멍때리기피로정체": {
        "macro": "⏸️ 무입력 정지군",
        "label": "3-C. 멍때리기·피로 정체 의심",
        "color": "#f97316",
        "desc": "무입력이 길어지면서 앞뒤 5분 작업 밀도도 함께 떨어진 집중 저하 의심 구간",
    },
    "3D_장기자리이탈": {
        "macro": "⏸️ 무입력 정지군",
        "label": "3-D. 장기 자리이탈 (≥180초 Rule)",
        "color": "#dc2626",
        "desc": "연속 무입력 블록이 3분(180초) 이상 이어진 물리적 자리비움 구간",
    },
}


def safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


def safe_int(val: Any, default: int = 0) -> int:
    return int(round(safe_float(val, default)))


def quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def normalize_input_path(raw_input: str) -> str:
    s = raw_input.strip()
    if not s:
        return DEFAULT_CSV_PATH
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        s = s[1:-1]
    else:
        try:
            parts = shlex.split(s)
            if len(parts) == 1:
                s = parts[0]
        except ValueError:
            pass
    return os.path.abspath(os.path.expanduser(s))


def load_session_notes(csv_path: str) -> dict[str, dict[str, str]]:
    """
    통합 session_notes 또는 원본 session_notes를 찾아 세션_ID 및 원본 파일명 기준 맵으로 반환합니다.
    """
    notes_by_key: dict[str, dict[str, str]] = {}
    candidates = [
        os.path.join(os.path.dirname(csv_path), "merged_15_session_notes.csv"),
        os.path.join(os.path.dirname(csv_path), "session_notes.csv"),
        DEFAULT_MERGED_NOTES,
        DEFAULT_RAW_NOTES,
    ]
    seen = set()
    for path in candidates:
        if path in seen or not os.path.exists(path):
            continue
        seen.add(path)
        try:
            with open(path, encoding="utf-8-sig", newline="") as f:
                raw_rows = list(csv.reader(f))
            if not raw_rows:
                continue
            header = raw_rows[0]
            if "세션_ID" in header:
                for row in raw_rows[1:]:
                    if not row:
                        continue
                    rec = dict(zip(header, row))
                    sid = rec.get("세션_ID", "").strip()
                    fname = rec.get("원본_CSV_파일명", "").strip()
                    if sid and sid not in notes_by_key:
                        notes_by_key[sid] = rec
                    if fname and fname not in notes_by_key:
                        notes_by_key[fname] = rec
            else:
                for row in raw_rows[1:]:
                    if not row:
                        continue
                    if len(row) == 10 and row[8].startswith("raw_"):
                        date_s, st, et, dur, rcnt, topic, focus, dist, fname, fpath = row
                        bnote = "미입력"
                    elif len(row) >= 11:
                        date_s, st, et, dur, rcnt, topic, focus, dist, bnote, fname, fpath = row[:11]
                    else:
                        continue
                    fname_clean = os.path.basename(fname.strip())
                    if fname_clean not in notes_by_key:
                        notes_by_key[fname_clean] = {
                            "날짜": date_s.strip(),
                            "시작_시간": st.strip(),
                            "종료_시간": et.strip(),
                            "총_측정_시간(분)": dur.strip(),
                            "사전_목적(1h_목적)": topic.strip(),
                            "체감_집중도": focus.strip(),
                            "집중풀림_이탈_구간": dist.strip(),
                            "작업내용_및_동작_특이사항": bnote.strip().replace("\n", " / "),
                            "원본_CSV_파일명": fname_clean,
                        }
        except Exception:
            continue
    return notes_by_key


def load_and_enrich_csv(csv_path: str) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
    """
    통합 28컬럼 CSV와 원본 64컬럼 CSV 모두 호환하여 로드한 뒤,
    분당 정규화 수치, 연속 무입력 누적 시간, ±5분(300초) Lag/Lead 맥락, 계층적 행동 분류를 계산합니다.
    """
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        raw_rows = list(reader)

    if not raw_rows:
        raise ValueError("CSV 파일에 데이터 행이 없습니다.")

    is_raw_64 = "좌클릭_횟수" in fieldnames and "순수_단발클릭_횟수" not in fieldnames
    csv_basename = os.path.basename(csv_path)

    # 원본 64컬럼 파일일 경우 죽은 피처 / 노이즈 피처 진단 정보 수집
    raw_noise_audit = None
    if "시스템_미디어키_이벤트" in fieldnames:
        valid_raw = [r for r in raw_rows if safe_float(r.get("체류_시간(초)")) >= 3.0] or raw_rows
        denom = len(valid_raw)
        media_vals = [safe_float(r.get("시스템_미디어키_이벤트")) for r in valid_raw]
        media_nz = sum(1 for v in media_vals if v > 0) / denom * 100.0
        dead_cols = []
        text_set = {
            "순번", "전체_순번", "세션_ID", "세션내_순번", "사전_목적", "날짜",
            "시작_시간", "종료_시간", "세션_경과_분", "활성_앱(active_app)",
            "서비스_구분(YouTube/Netflix등)", "창_탭_제목(window_title)", "도메인(domain)", "사파리_URL",
        }
        for col in fieldnames:
            if col in text_set:
                continue
            nz_rate = sum(1 for r in valid_raw if safe_float(r.get(col)) > 0) / denom * 100.0
            if nz_rate < 4.0:
                dead_cols.append((col, round(nz_rate, 1)))
        raw_noise_audit = {
            "media_key_nonzero_pct": round(media_nz, 1),
            "media_key_median": round(quantile(sorted(media_vals), 0.5), 1),
            "dead_columns": dead_cols,
        }

    rows: list[dict[str, Any]] = []
    cum_by_session: dict[str, float] = defaultdict(float)

    for idx, r in enumerate(raw_rows, 1):
        sid = (r.get("세션_ID") or "").strip() or "S01"
        dur = max(0.01, safe_float(r.get("체류_시간(초)"), 0.0))

        if "세션_경과_분" in r and r["세션_경과_분"] != "":
            elapsed_min = safe_float(r["세션_경과_분"])
        else:
            elapsed_min = round(cum_by_session[sid] / 60.0, 2)
        cum_by_session[sid] += dur

        if "순수_단발클릭_횟수" in r and r["순수_단발클릭_횟수"] != "":
            pure_clicks = safe_int(r["순수_단발클릭_횟수"])
        else:
            pure_clicks = max(
                0, safe_int(r.get("좌클릭_횟수")) - safe_int(r.get("좌클릭_드래그_완료횟수"))
            )

        scale_per_min = 60.0 / max(dur, 1.0)

        active_pct = safe_float(r.get("실제_활동_비율(%)"))
        max_idle = safe_float(r.get("최장_무입력_공백(초)"))
        kpm = safe_float(r.get("타자속도(KPM)"))
        flight_std = safe_float(r.get("키_간격_Flight_표준편차(ms)"))
        typo_pct = safe_float(r.get("오타수정_비율(%)"))
        enter_cnt = safe_int(r.get("Enter_횟수"))
        arrow_cnt = safe_int(r.get("방향키_횟수"))
        shortcut_cnt = safe_int(r.get("단축키_조합(Cmd/Ctrl+키)"))
        click_hold_ms = safe_float(r.get("클릭_유지시간_평균(ms)"))
        drag_px = safe_float(r.get("좌드래그_이동거리(px)"))
        scroll_cnt = safe_int(r.get("휠_스크롤_이벤트"))
        straightness = safe_float(r.get("궤적_직선성(Straightness)"))
        jitter_cnt = safe_int(r.get("방향_급전환_흔들림(Jitter)"))

        app_name = (r.get("활성_앱(active_app)") or "Unknown").strip()
        domain = (r.get("도메인(domain)") or "").strip()
        service = (r.get("서비스_구분(YouTube/Netflix등)") or app_name).strip()
        win_title = (r.get("창_탭_제목(window_title)") or app_name).strip()

        app_display = f"{app_name} ({domain})" if app_name == "Safari" and domain else app_name

        item: dict[str, Any] = {
            "전체_순번": safe_int(r.get("전체_순번"), idx),
            "세션_ID": sid,
            "세션내_순번": safe_int(r.get("세션내_순번") or r.get("순번"), idx),
            "사전_목적": (r.get("사전_목적") or csv_basename).strip(),
            "날짜": (r.get("날짜") or "").strip(),
            "시작_시간": (r.get("시작_시간") or "").strip(),
            "종료_시간": (r.get("종료_시간") or "").strip(),
            "세션_경과_분": elapsed_min,
            "활성_앱": app_name,
            "앱_세부표시": app_display,
            "서비스_구분": service,
            "창_탭_제목": win_title,
            "도메인": domain,
            # 원본 15개 수치 (체류시간 + 14 HID)
            "체류_시간(초)": dur,
            "실제_활동_비율(%)": active_pct,
            "최장_무입력_공백(초)": max_idle,
            "타자속도(KPM)": kpm,
            "키_간격_Flight_표준편차(ms)": flight_std,
            "오타수정_비율(%)": typo_pct,
            "Enter_횟수": enter_cnt,
            "방향키_횟수": arrow_cnt,
            "단축키_조합(Cmd/Ctrl+키)": shortcut_cnt,
            "순수_단발클릭_횟수": pure_clicks,
            "클릭_유지시간_평균(ms)": click_hold_ms,
            "좌드래그_이동거리(px)": drag_px,
            "휠_스크롤_이벤트": scroll_cnt,
            "궤적_직선성(Straightness)": straightness,
            "방향_급전환_흔들림(Jitter)": jitter_cnt,
            # 구간 길이 보정(분당 환산) 파생치
            "방향키_분당": arrow_cnt * scale_per_min,
            "단축키_분당": shortcut_cnt * scale_per_min,
            "단발클릭_분당": pure_clicks * scale_per_min,
            "좌드래그_분당": drag_px * scale_per_min,
            "휠스크롤_분당": scroll_cnt * scale_per_min,
            "Jitter_분당": jitter_cnt * scale_per_min,
        }
        rows.append(item)

    # 세션별 그룹화하여 ±5분(300초) Lag/Lead 맥락 및 연속 무입력 누적초 계산
    by_session: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in rows:
        by_session[item["세션_ID"]].append(item)

    for sid, srows in by_session.items():
        n = len(srows)
        # 1) 연속 무입력 블록 총 시간 계산 (활동비율 < 5% 구간들이 연속될 때 합산)
        i = 0
        while i < n:
            if srows[i]["실제_활동_비율(%)"] < 5.0:
                j = i
                block_sec = 0.0
                while j < n and srows[j]["실제_활동_비율(%)"] < 5.0:
                    block_sec += srows[j]["체류_시간(초)"]
                    j += 1
                for k in range(i, j):
                    srows[k]["연속_무입력_블록(초)"] = round(block_sec, 1)
                i = j
            else:
                srows[i]["연속_무입력_블록(초)"] = round(srows[i]["최장_무입력_공백(초)"], 1)
                i += 1

        # 2) 직전/직후 300초(5분) 시간 가중 물리 맥락 계산
        for idx in range(n):
            # 직전 유의미 구간(>=3초)에서의 Enter 유무
            prev_enter = 0
            prev_ai_or_term = False
            for p in range(idx - 1, -1, -1):
                if srows[p]["체류_시간(초)"] >= 2.0:
                    prev_enter = srows[p]["Enter_횟수"]
                    prev_app = srows[p]["활성_앱"].lower()
                    prev_dom = srows[p]["도메인"].lower()
                    prev_ai_or_term = (
                        "gemini" in prev_app
                        or "gemini" in prev_dom
                        or "claude" in prev_dom
                        or "chatgpt" in prev_dom
                        or "antigravity" in prev_app
                        or "터미널" in prev_app
                        or "terminal" in prev_app
                        or "code" in prev_app
                    )
                    break

            # Lag 300s
            lag_sec = 0.0
            lag_kpm_w = 0.0
            lag_act_w = 0.0
            lag_drag_w = 0.0
            for p in range(idx - 1, -1, -1):
                if lag_sec >= 300.0:
                    break
                take = min(srows[p]["체류_시간(초)"], 300.0 - lag_sec)
                lag_sec += take
                lag_kpm_w += srows[p]["타자속도(KPM)"] * take
                lag_act_w += srows[p]["실제_활동_비율(%)"] * take
                lag_drag_w += srows[p]["좌드래그_분당"] * take

            # Lead 300s
            lead_sec = 0.0
            lead_kpm_w = 0.0
            lead_act_w = 0.0
            lead_drag_w = 0.0
            for q in range(idx + 1, n):
                if lead_sec >= 300.0:
                    break
                take = min(srows[q]["체류_시간(초)"], 300.0 - lead_sec)
                lead_sec += take
                lead_kpm_w += srows[q]["타자속도(KPM)"] * take
                lead_act_w += srows[q]["실제_활동_비율(%)"] * take
                lead_drag_w += srows[q]["좌드래그_분당"] * take

            srows[idx]["직전_Enter_횟수"] = prev_enter
            srows[idx]["직전_AI_코딩창여부"] = prev_ai_or_term
            srows[idx]["Lag5m_평균KPM"] = round(lag_kpm_w / lag_sec, 1) if lag_sec > 0 else 0.0
            srows[idx]["Lag5m_활동비율"] = round(lag_act_w / lag_sec, 1) if lag_sec > 0 else 0.0
            srows[idx]["Lead5m_평균KPM"] = round(lead_kpm_w / lead_sec, 1) if lead_sec > 0 else 0.0
            srows[idx]["Lead5m_활동비율"] = round(lead_act_w / lead_sec, 1) if lead_sec > 0 else 0.0
            srows[idx]["Lead5m_드래그분당"] = round(lead_drag_w / lead_sec, 1) if lead_sec > 0 else 0.0

    # 3) 계층적 2단계 행동 후보 분류 (상위 4개 피처 -> 세부 10개 피처 + Lag/Lead)
    for item in rows:
        sub_code = classify_hierarchical_pattern(item)
        item["세부패턴_코드"] = sub_code
        item["대그룹"] = SUBGROUP_META[sub_code]["macro"]
        item["세부패턴_이름"] = SUBGROUP_META[sub_code]["label"]
        item["세부패턴_색상"] = SUBGROUP_META[sub_code]["color"]

    meta = {
        "is_raw_64": is_raw_64,
        "raw_noise_audit": raw_noise_audit,
        "csv_basename": csv_basename,
        "total_columns": len(fieldnames),
    }
    return rows, fieldnames, meta


def classify_hierarchical_pattern(r: dict[str, Any]) -> str:
    """
    1단계 상위 4개 피처로 [초단기 전환 / 키보드 중심 / 마우스 중심 / 무입력 정지]를 가르고,
    2단계 세부 피처와 ±5분(Lag/Lead) 맥락으로 세분화합니다.
    """
    dur = r["체류_시간(초)"]
    act = r["실제_활동_비율(%)"]
    idle = r["최장_무입력_공백(초)"]
    kpm = r["타자속도(KPM)"]

    # 0) 3초 미만 초단기 창 전환 노이즈
    if dur < 3.0:
        return "0_초단기전환"

    # 1) 키보드 중심군 (마우스를 안 건드리고 순수 타건만 하면 활동비율이 2~4%로 찍히므로 KPM 우선 검사!)
    if kpm >= 15.0:
        if r["Enter_횟수"] >= 1 and idle >= 15.0 and dur >= 25.0:
            return "1D_입력후대기혼합"
        if r["방향키_분당"] >= 10.0 or (r["오타수정_비율(%)"] >= 25.0 and kpm < 110.0):
            return "1C_문서코드수정"
        if kpm >= 80.0 and (r["키_간격_Flight_표준편차(ms)"] < 350.0 or idle < 8.0):
            return "1A_고밀도타이핑"
        return "1B_숙고형타이핑"

    # 2) 무입력 정지군 (활동 비율 < 5% & KPM < 15)
    if act < 5.0:
        idle_block = r["연속_무입력_블록(초)"]
        if idle_block >= 180.0:
            return "3D_장기자리이탈"
        if (r["직전_Enter_횟수"] >= 1 or r["직전_AI_코딩창여부"]) and idle_block < 90.0:
            return "3A_실행응답대기"
        context_vigor = max(r["Lead5m_활동비율"], r["Lag5m_활동비율"])
        if idle_block < 180.0 and (context_vigor >= 18.0 or r["Lead5m_평균KPM"] >= 20.0 or r["Lead5m_드래그분당"] >= 180.0):
            return "3B_깊은숙고노트필기"
        return "3C_멍때리기피로정체"

    # 3) 마우스 중심군 (활동비율 >= 5%, KPM < 15)
    drag_pm = r["좌드래그_분당"]
    hold_ms = r["클릭_유지시간_평균(ms)"]
    pure_click_pm = r["단발클릭_분당"]
    shortcut_pm = r["단축키_분당"]
    scroll_pm = r["휠스크롤_분당"]
    straight = r["궤적_직선성(Straightness)"]
    jitter_pm = r["Jitter_분당"]

    if drag_px_is_reading(drag_pm, hold_ms, r["좌드래그_이동거리(px)"]):
        return "2A_능동드래그정독"
    if straight < 0.12 and jitter_pm >= 35.0 and drag_pm < 150.0 and scroll_pm < 25.0 and pure_click_pm < 10.0:
        return "2E_가짜활성배회"
    if dur < 20.0 and (scroll_pm >= 20.0 or pure_click_pm >= 4.0 or act >= 20.0):
        return "2C_빠른탐색스캔"
    if pure_click_pm >= 6.0 or shortcut_pm >= 2.0 or r["단축키_조합(Cmd/Ctrl+키)"] >= 2:
        return "2D_UI조작디버깅"
    if dur >= 20.0 and scroll_pm >= 30.0:
        return "2B_스크롤정독"
    return "2F_미세마우스숙고"


def drag_px_is_reading(drag_pm: float, hold_ms: float, raw_drag_px: float) -> bool:
    if drag_pm >= 250.0:
        return True
    if raw_drag_px >= 120.0 and hold_ms >= 350.0:
        return True
    return False


def run_pure_kmeans_clustering(rows: list[dict[str, Any]], k: int = 8) -> list[dict[str, Any]]:
    """
    외부 라이브러리 없이 3초 이상 유효 구간에 대해:
      1) 분당 환산(Rate) 피처 + ±5분 맥락 피처 선택
      2) log1p 변환 (왜도 완화)
      3) 중앙값/IQR (RobustScaler) 정규화
      4) K-Means++ 초기화 및 반복 수렴 (다중 시드 중 최적 관성 선택)
    을 수행하여 데이터 자체에서 자연스럽게 형성되는 행동 군집을 도출합니다.
    """
    valid_rows = [r for r in rows if r["체류_시간(초)"] >= 3.0]
    if len(valid_rows) < k:
        k = max(1, len(valid_rows))

    cluster_feats = [
        ("실제_활동_비율(%)", False),
        ("최장_무입력_공백(초)", True),
        ("타자속도(KPM)", True),
        ("키_간격_Flight_표준편차(ms)", True),
        ("오타수정_비율(%)", True),
        ("방향키_분당", True),
        ("단축키_분당", True),
        ("단발클릭_분당", True),
        ("클릭_유지시간_평균(ms)", True),
        ("좌드래그_분당", True),
        ("휠스크롤_분당", True),
        ("궤적_직선성(Straightness)", False),
        ("Jitter_분당", True),
        ("연속_무입력_블록(초)", True),
        ("Lead5m_활동비율", False),
    ]

    # 1) log1p 변환 행렬
    raw_mat: list[list[float]] = []
    for r in valid_rows:
        vec = []
        for fname, use_log in cluster_feats:
            v = max(0.0, float(r[fname]))
            vec.append(math.log1p(v) if use_log else v)
        raw_mat.append(vec)

    dim = len(cluster_feats)
    n = len(raw_mat)

    # 2) Robust IQR 스케일링
    medians = []
    scales = []
    for d in range(dim):
        col = sorted(raw_mat[i][d] for i in range(n))
        med = quantile(col, 0.5)
        iqr = quantile(col, 0.75) - quantile(col, 0.25)
        if iqr < 1e-6:
            std = statistics.pstdev(col) if len(col) > 1 else 1.0
            scale = std if std > 1e-6 else 1.0
        else:
            scale = iqr
        medians.append(med)
        scales.append(scale)

    mat = [
        [max(-4.0, min(4.0, (raw_mat[i][d] - medians[d]) / scales[d])) for d in range(dim)]
        for i in range(n)
    ]

    def sq_dist(a: list[float], b: list[float]) -> float:
        return sum((a[d] - b[d]) ** 2 for d in range(dim))

    best_labels = [0] * n
    best_inertia = float("inf")

    rng = random.Random(42)
    for _trial in range(8):
        # K-Means++ 초기화
        centroids = [ list(mat[rng.randrange(n)]) ]
        while len(centroids) < k:
            dists = [min(sq_dist(mat[i], c) for c in centroids) for i in range(n)]
            total_d = sum(dists)
            if total_d <= 1e-12:
                centroids.append(list(mat[rng.randrange(n)]))
                continue
            pick = rng.random() * total_d
            acc = 0.0
            chosen = n - 1
            for i, dv in enumerate(dists):
                acc += dv
                if acc >= pick:
                    chosen = i
                    break
            centroids.append(list(mat[chosen]))

        labels = [0] * n
        for _it in range(40):
            changed = False
            for i in range(n):
                best_c = min(range(k), key=lambda c: sq_dist(mat[i], centroids[c]))
                if labels[i] != best_c:
                    labels[i] = best_c
                    changed = True
            if not changed:
                break
            for c in range(k):
                members = [mat[i] for i in range(n) if labels[i] == c]
                if members:
                    centroids[c] = [
                        sum(m[d] for m in members) / len(members) for d in range(dim)
                    ]

        inertia = sum(sq_dist(mat[i], centroids[labels[i]]) for i in range(n))
        if inertia < best_inertia:
            best_inertia = inertia
            best_labels = list(labels)

    # 각 군집별 통계 요약 및 자동 해석 이름 부여
    clusters_raw = defaultdict(list)
    for r, cid in zip(valid_rows, best_labels):
        clusters_raw[cid].append((r, mat[valid_rows.index(r)]))

    total_valid_sec = sum(r["체류_시간(초)"] for r in valid_rows) or 1.0
    cluster_summaries = []

    for cid, pairs in clusters_raw.items():
        c_rows = [p[0] for p in pairs]
        c_vecs = [p[1] for p in pairs]
        c_sec = sum(r["체류_시간(초)"] for r in c_rows)
        center = [sum(v[d] for v in c_vecs) / len(c_vecs) for d in range(dim)]

        # 중심에서 가장 가까운 대표 실제 샘플 3개 추출
        ranked_pairs = sorted(pairs, key=lambda p: sq_dist(p[1], center))
        rep_samples = [
            f"#{p[0]['전체_순번']} ({p[0]['세션_ID']} {p[0]['시작_시간']} {p[0]['활성_앱']})"
            for p in ranked_pairs[:3]
        ]

        med_act = round(quantile(sorted(r["실제_활동_비율(%)"] for r in c_rows), 0.5), 1)
        med_kpm = round(quantile(sorted(r["타자속도(KPM)"] for r in c_rows), 0.5), 1)
        med_flight = round(quantile(sorted(r["키_간격_Flight_표준편차(ms)"] for r in c_rows), 0.5), 1)
        med_drag = round(quantile(sorted(r["좌드래그_분당"] for r in c_rows), 0.5), 1)
        med_hold = round(quantile(sorted(r["클릭_유지시간_평균(ms)"] for r in c_rows), 0.5), 1)
        med_click = round(quantile(sorted(r["단발클릭_분당"] for r in c_rows), 0.5), 1)
        med_scroll = round(quantile(sorted(r["휠스크롤_분당"] for r in c_rows), 0.5), 1)
        med_jitter = round(quantile(sorted(r["Jitter_분당"] for r in c_rows), 0.5), 1)
        med_idle_blk = round(quantile(sorted(r["연속_무입력_블록(초)"] for r in c_rows), 0.5), 1)
        med_dur = round(quantile(sorted(r["체류_시간(초)"] for r in c_rows), 0.5), 1)
        med_arrow = round(quantile(sorted(r["방향키_분당"] for r in c_rows), 0.5), 1)
        med_sc = round(quantile(sorted(r["단축키_분당"] for r in c_rows), 0.5), 1)

        top_apps = Counter(r["앱_세부표시"] for r in c_rows).most_common(3)
        top_sub = Counter(r["세부패턴_이름"] for r in c_rows).most_common(2)

        # 물리 수치 기반 자연 군집 자동 네이밍
        if med_kpm >= 95.0:
            auto_tag = "순수 키보드 고속 Flow 타이핑 군집"
        elif med_kpm >= 20.0:
            if med_arrow >= 3.0 or med_sc >= 1.5 or med_drag >= 300.0:
                auto_tag = "문서·코드 편집 및 구조화(타이핑+조작) 군집"
            else:
                auto_tag = "숙고형 중저속 작성 타이핑 군집"
        elif med_act < 5.0 and med_kpm < 5.0:
            if med_idle_blk >= 120.0:
                auto_tag = "장기 무입력 정지(노트필기·자리이탈) 군집"
            else:
                auto_tag = "단기 무입력 숙고·응답대기 군집"
        elif med_drag >= 1500.0:
            auto_tag = "고강도 형광펜 드래그 정독 군집"
        elif med_drag >= 300.0 or med_hold >= 400.0:
            if med_kpm >= 10.0:
                auto_tag = "정독 + 짧은 메모·복붙 병행 군집"
            else:
                auto_tag = "사색형 간헐 드래그·정독 군집"
        elif med_dur < 18.0:
            auto_tag = "빠른 창 전환·탐색 스캔 군집"
        elif med_scroll >= 40.0 or med_click >= 5.0:
            auto_tag = "마우스 스크롤·UI 조작 군집"
        else:
            auto_tag = "저강도 마우스·화면 응시 군집"

        cluster_summaries.append(
            {
                "raw_id": cid,
                "auto_tag": auto_tag,
                "row_count": len(c_rows),
                "minutes": round(c_sec / 60.0, 1),
                "time_pct": round(c_sec / total_valid_sec * 100.0, 1),
                "med_dur": med_dur,
                "med_act": med_act,
                "med_kpm": med_kpm,
                "med_flight": med_flight,
                "med_drag": med_drag,
                "med_hold": med_hold,
                "med_click": med_click,
                "med_scroll": med_scroll,
                "med_jitter": med_jitter,
                "med_idle_blk": med_idle_blk,
                "top_apps": ", ".join(f"{a}({cnt})" for a, cnt in top_apps),
                "dominant_rule": " / ".join(f"{nm}" for nm, _ in top_sub),
                "rep_samples": rep_samples,
            }
        )

    cluster_summaries.sort(key=lambda x: x["minutes"], reverse=True)
    for idx, c in enumerate(cluster_summaries, 1):
        c["cluster_no"] = f"C{idx:02d}"
    return cluster_summaries


def compute_full_analysis(
    rows: list[dict[str, Any]],
    notes_map: dict[str, dict[str, str]],
    meta: dict[str, Any],
) -> dict[str, Any]:
    total_rows = len(rows)
    total_sec = sum(r["체류_시간(초)"] for r in rows) or 1.0
    total_min = round(total_sec / 60.0, 1)

    valid_rows = [r for r in rows if r["체류_시간(초)"] >= 3.0]
    valid_sec = sum(r["체류_시간(초)"] for r in valid_rows) or 1.0

    # 1) 구간 길이(체류_시간) 티어 분포
    dur_buckets = [
        ("초단기 전환 (< 3초)", lambda d: d < 3.0, "#94a3b8"),
        ("빠른 탐색 (3 ~ 10초)", lambda d: 3.0 <= d < 10.0, "#38bdf8"),
        ("중기 작업 (10 ~ 30초)", lambda d: 10.0 <= d < 30.0, "#6366f1"),
        ("장기 체류 (30 ~ 60초+)", lambda d: d >= 30.0, "#10b981"),
    ]
    duration_breakdown = []
    for label, pred, color in dur_buckets:
        matched = [r for r in rows if pred(r["체류_시간(초)"])]
        sec = sum(r["체류_시간(초)"] for r in matched)
        duration_breakdown.append(
            {
                "label": label,
                "rows": len(matched),
                "row_pct": round(len(matched) / total_rows * 100.0, 1),
                "minutes": round(sec / 60.0, 1),
                "time_pct": round(sec / total_sec * 100.0, 1),
                "color": color,
            }
        )

    # 2) 앱 / 도메인별 시간 점유율
    app_sec: dict[str, float] = defaultdict(float)
    app_cnt: dict[str, int] = defaultdict(int)
    for r in rows:
        app_sec[r["앱_세부표시"]] += r["체류_시간(초)"]
        app_cnt[r["앱_세부표시"]] += 1

    app_breakdown = []
    for app_label, sec in sorted(app_sec.items(), key=lambda x: x[1], reverse=True):
        app_breakdown.append(
            {
                "app": app_label,
                "rows": app_cnt[app_label],
                "minutes": round(sec / 60.0, 1),
                "time_pct": round(sec / total_sec * 100.0, 1),
            }
        )

    # 3) 대그룹 & 세부 행동 후보 비율
    macro_order = [
        ("⌨️ 키보드 중심군", "#2563eb"),
        ("🖱️ 마우스 중심군", "#059669"),
        ("⏸️ 무입력 정지군", "#8b5cf6"),
        ("⚡ 전환 노이즈 (<3초)", "#94a3b8"),
    ]
    macro_breakdown = []
    for m_name, m_color in macro_order:
        matched = [r for r in rows if r["대그룹"] == m_name]
        sec = sum(r["체류_시간(초)"] for r in matched)
        macro_breakdown.append(
            {
                "macro": m_name,
                "rows": len(matched),
                "row_pct": round(len(matched) / total_rows * 100.0, 1),
                "minutes": round(sec / 60.0, 1),
                "time_pct": round(sec / total_sec * 100.0, 1),
                "color": m_color,
            }
        )

    sub_breakdown = []
    for code, smeta in SUBGROUP_META.items():
        matched = [r for r in rows if r["세부패턴_코드"] == code]
        sec = sum(r["체류_시간(초)"] for r in matched)
        sub_breakdown.append(
            {
                "code": code,
                "macro": smeta["macro"],
                "label": smeta["label"],
                "color": smeta["color"],
                "desc": smeta["desc"],
                "rows": len(matched),
                "row_pct": round(len(matched) / total_rows * 100.0, 1),
                "minutes": round(sec / 60.0, 1),
                "time_pct": round(sec / total_sec * 100.0, 1),
            }
        )

    # 4) 15개 핵심 수치 피처 분위수 통계 (유효 구간 >= 3초 기준)
    base_for_stats = valid_rows if valid_rows else rows
    feature_quantiles = []
    for col_name, grp, short_nm, unit, desc in FEATURE_SPECS:
        vals = sorted(float(r[col_name]) for r in base_for_stats)
        nz_cnt = sum(1 for v in vals if v > 0)
        nz_vals = [v for v in vals if v > 0]
        feature_quantiles.append(
            {
                "col": col_name,
                "group": grp,
                "short": short_nm,
                "unit": unit,
                "desc": desc,
                "nonzero_pct": round(nz_cnt / len(vals) * 100.0, 1),
                "min": round(vals[0], 2),
                "p10": round(quantile(vals, 0.10), 2),
                "p25": round(quantile(vals, 0.25), 2),
                "p50": round(quantile(vals, 0.50), 2),
                "p75": round(quantile(vals, 0.75), 2),
                "p90": round(quantile(vals, 0.90), 2),
                "max": round(vals[-1], 2),
                "mean": round(sum(vals) / len(vals), 2),
                "nz_p50": round(quantile(nz_vals, 0.50), 2) if nz_vals else 0.0,
            }
        )

    # 5) 비지도 K-Means++ 자연 군집화 (K=8)
    clusters = run_pure_kmeans_clustering(rows, k=8)

    # 6) 세션별 타임라인 요약 + 회고 메모 결합
    sessions_grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        sessions_grouped[r["세션_ID"]].append(r)

    session_summaries = []
    for sid in sorted(sessions_grouped.keys()):
        srows = sessions_grouped[sid]
        s_sec = sum(r["체류_시간(초)"] for r in srows) or 1.0
        note = notes_map.get(sid) or notes_map.get(meta["csv_basename"]) or {}

        kb_sec = sum(r["체류_시간(초)"] for r in srows if r["대그룹"].startswith("⌨️"))
        ms_sec = sum(r["체류_시간(초)"] for r in srows if r["대그룹"].startswith("🖱️"))
        id_sec = sum(r["체류_시간(초)"] for r in srows if r["대그룹"].startswith("⏸️"))

        segments_compact = [
            {
                "seq": r["전체_순번"],
                "s_seq": r["세션내_순번"],
                "st": r["시작_시간"],
                "et": r["종료_시간"],
                "emin": r["세션_경과_분"],
                "dur": round(r["체류_시간(초)"], 1),
                "app": r["앱_세부표시"],
                "sub": r["세부패턴_이름"],
                "color": r["세부패턴_색상"],
                "act": round(r["실제_활동_비율(%)"], 1),
                "kpm": round(r["타자속도(KPM)"], 1),
                "drag": round(r["좌드래그_이동거리(px)"], 0),
                "idle": round(r["최장_무입력_공백(초)"], 1),
            }
            for r in srows
        ]

        session_summaries.append(
            {
                "sid": sid,
                "date": srows[0]["날짜"],
                "start": srows[0]["시작_시간"],
                "end": srows[-1]["종료_시간"],
                "topic": note.get("사전_목적(1h_목적)") or srows[0]["사전_목적"],
                "rows": len(srows),
                "row_range": f"{srows[0]['전체_순번']}~{srows[-1]['전체_순번']}",
                "minutes": round(s_sec / 60.0, 1),
                "focus": note.get("체감_집중도", "-"),
                "distract_note": note.get("집중풀림_이탈_구간", "-"),
                "behavior_note": note.get("작업내용_및_동작_특이사항", "-"),
                "kb_pct": round(kb_sec / s_sec * 100.0, 1),
                "ms_pct": round(ms_sec / s_sec * 100.0, 1),
                "idle_pct": round(id_sec / s_sec * 100.0, 1),
                "segments": segments_compact,
            }
        )

    # 7) 2D 산점도 & 인터랙티브 탐색기용 경량 레코드 배열 (유효 구간 >= 3초)
    explorer_points = [
        {
            "seq": r["전체_순번"],
            "sid": r["세션_ID"],
            "time": f"{r['시작_시간']}~{r['종료_시간']}",
            "emin": r["세션_경과_분"],
            "app": r["앱_세부표시"],
            "macro": r["대그룹"],
            "sub_code": r["세부패턴_코드"],
            "sub": r["세부패턴_이름"],
            "color": r["세부패턴_색상"],
            "dur": round(r["체류_시간(초)"], 1),
            "act": round(r["실제_활동_비율(%)"], 1),
            "idle": round(r["최장_무입력_공백(초)"], 1),
            "idle_blk": round(r["연속_무입력_블록(초)"], 1),
            "kpm": round(r["타자속도(KPM)"], 1),
            "flight": round(r["키_간격_Flight_표준편차(ms)"], 1),
            "typo": round(r["오타수정_비율(%)"], 1),
            "enter": r["Enter_횟수"],
            "arrow": r["방향키_횟수"],
            "sc": r["단축키_조합(Cmd/Ctrl+키)"],
            "click": r["순수_단발클릭_횟수"],
            "hold": round(r["클릭_유지시간_평균(ms)"], 1),
            "drag": round(r["좌드래그_이동거리(px)"], 1),
            "drag_pm": round(r["좌드래그_분당"], 1),
            "scroll": r["휠_스크롤_이벤트"],
            "straight": round(r["궤적_직선성(Straightness)"], 3),
            "jitter_pm": round(r["Jitter_분당"], 1),
            "lead_act": r["Lead5m_활동비율"],
        }
        for r in valid_rows
    ]

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source_csv": meta["csv_basename"],
        "total_rows": total_rows,
        "valid_rows": len(valid_rows),
        "short_rows": total_rows - len(valid_rows),
        "total_minutes": total_min,
        "total_hours": round(total_min / 60.0, 2),
        "session_count": len(session_summaries),
        "duration_breakdown": duration_breakdown,
        "app_breakdown": app_breakdown,
        "macro_breakdown": macro_breakdown,
        "sub_breakdown": sub_breakdown,
        "feature_quantiles": feature_quantiles,
        "clusters": clusters,
        "sessions": session_summaries,
        "points": explorer_points,
        "raw_noise_audit": meta["raw_noise_audit"],
    }


def render_markdown_summary(data: dict[str, Any], csv_path: str) -> str:
    lines = [
        f"# 📊 행동 데이터 정밀 분석 리포트 (`{data['source_csv']}`)",
        "",
        f"- **생성 시각**: `{data['generated_at']}`",
        f"- **원본 파일**: `{csv_path}`",
        f"- **전체 규모**: 총 **{data['session_count']}개 세션**, **{data['total_rows']}행** (유효 `≥3초` **{data['valid_rows']}행** + `<3초` 전환 **{data['short_rows']}행**), 총 **{data['total_minutes']}분 ({data['total_hours']}시간)**",
        "",
        "---",
        "",
        "## 1. 상위 대그룹 비율 (행 개수 vs 실제 시간 비중)",
        "",
        "| 대그룹 | 구간 수(행) | 행 비율(%) | 누적 시간(분) | 실제 시간 비중(%) |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ]
    for m in data["macro_breakdown"]:
        lines.append(
            f"| **{m['macro']}** | {m['rows']}행 | {m['row_pct']}% | {m['minutes']}분 | **{m['time_pct']}%** |"
        )

    lines.extend(
        [
            "",
            "## 2. 14개 핵심 피처 + ±5분 맥락 기반 세부 행동 후보 분포",
            "",
            "| 세부 행동 후보 | 상위 그룹 | 구간 수(행) | 누적 시간(분) | 시간 비중(%) | 물리적 분기 특징 |",
            "| :--- | :--- | ---: | ---: | ---: | :--- |",
        ]
    )
    for s in data["sub_breakdown"]:
        if s["rows"] == 0:
            continue
        lines.append(
            f"| **{s['label']}** | {s['macro']} | {s['rows']}행 | {s['minutes']}분 | **{s['time_pct']}%** | {s['desc']} |"
        )

    lines.extend(
        [
            "",
            "## 3. 구간 길이(체류 시간) 분포 점검",
            "",
            "| 체류 시간 구간 | 구간 수(행) | 행 비율(%) | 누적 시간(분) | 시간 비중(%) |",
            "| :--- | ---: | ---: | ---: | ---: |",
        ]
    )
    for d in data["duration_breakdown"]:
        lines.append(
            f"| {d['label']} | {d['rows']}행 | {d['row_pct']}% | {d['minutes']}분 | {d['time_pct']}% |"
        )

    lines.extend(
        [
            "",
            "## 4. 핵심 물리 피처 분위수 기준표 (`≥3초` 유효 구간 기준 — 임계값 설정용)",
            "",
            "| 피처명 | 그룹 | 출현율(>0) | P25 | 중앙값(P50) | P75 | 상위10%(P90) | 최댓값 | 유입력시 중앙값 |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for fq in data["feature_quantiles"]:
        lines.append(
            f"| `{fq['col']}` | {fq['group']} | {fq['nonzero_pct']}% | {fq['p25']} | **{fq['p50']}** | {fq['p75']} | **{fq['p90']}** | {fq['max']} | {fq['nz_p50']} |"
        )

    lines.extend(
        [
            "",
            "## 5. 비지도 자연 군집화 (Rate → log1p → IQR 스케일링 K-Means++, K=8)",
            "",
            "| 군집 | 자동 해석 프로파일 | 시간 비중 | 행 수 | 활동비율(중) | KPM(중) | 드래그/분(중) | 클릭유지(중) | 주요 앱 | 대표 행 샘플 |",
            "| :---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- | :--- |",
        ]
    )
    for c in data["clusters"]:
        reps = ", ".join(c["rep_samples"][:2])
        lines.append(
            f"| **{c['cluster_no']}** | {c['auto_tag']} | **{c['time_pct']}%** ({c['minutes']}분) | {c['row_count']}행 | "
            f"{c['med_act']}% | {c['med_kpm']} | {c['med_drag']}px | {c['med_hold']}ms | {c['top_apps']} | {reps} |"
        )

    lines.extend(
        [
            "",
            "## 6. 활성 앱 및 도메인 점유율",
            "",
            "| 순위 | 앱 / 도메인 | 구간 수(행) | 누적 시간(분) | 시간 비중(%) |",
            "| :---: | :--- | ---: | ---: | ---: |",
        ]
    )
    for idx, a in enumerate(data["app_breakdown"][:12], 1):
        lines.append(
            f"| {idx} | `{a['app']}` | {a['rows']}행 | {a['minutes']}분 | **{a['time_pct']}%** |"
        )

    if data.get("raw_noise_audit"):
        na = data["raw_noise_audit"]
        dead_str = ", ".join(f"`{col}`({pct}%)" for col, pct in na["dead_columns"])
        lines.extend(
            [
                "",
                "## 7. 원본 64컬럼 노이즈 & 죽은 피처 자동 진단",
                f"- ⚠️ **`시스템_미디어키_이벤트` 함정 노이즈**: 유효 구간의 **{na['media_key_nonzero_pct']}%**(중앙값 `{na['media_key_median']}회`)에서 백그라운드 신호 검출됨 → 제거 필수",
                f"- 🗑️ **출현율 4% 미만 희소/죽은 피처 ({len(na['dead_columns'])}개)**: {dead_str}",
            ]
        )

    return "\n".join(lines) + "\n"


def render_html_dashboard(data: dict[str, Any], csv_path: str) -> str:
    """
    외부 CDN 없이 오프라인에서도 즉시 열리는 단일 파일 인터랙티브 HTML 대시보드를 생성합니다.
    """
    json_payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    esc_src = html.escape(data["source_csv"])
    esc_path = html.escape(csv_path)

    # 도넛 SVG 조각 생성 헬퍼 (대그룹 시간 비율)
    donut_svg_parts = []
    cum_pct = 0.0
    radius = 62.0
    circum = 2.0 * math.pi * radius
    for m in data["macro_breakdown"]:
        pct = m["time_pct"]
        if pct <= 0:
            continue
        dash = (pct / 100.0) * circum
        offset = -(cum_pct / 100.0) * circum
        donut_svg_parts.append(
            f'<circle cx="90" cy="90" r="{radius}" fill="transparent" '
            f'stroke="{m["color"]}" stroke-width="26" '
            f'stroke-dasharray="{dash:.2f} {circum:.2f}" stroke-dashoffset="{offset:.2f}" />'
        )
        cum_pct += pct
    donut_svg = (
        '<svg viewBox="0 0 180 180" width="180" height="180" style="transform: rotate(-90deg);">'
        + "".join(donut_svg_parts)
        + "</svg>"
    )

    # 대그룹 범례 HTML
    macro_legend_rows = []
    for m in data["macro_breakdown"]:
        macro_legend_rows.append(
            f"""
            <div class="legend-item">
              <span class="dot" style="background:{m['color']}"></span>
              <div class="legend-text">
                <div class="legend-title">{html.escape(m['macro'])}</div>
                <div class="legend-sub">시간 <b>{m['time_pct']}%</b> ({m['minutes']}분) · 행 {m['row_pct']}% ({m['rows']}행)</div>
              </div>
            </div>
            """
        )

    # 세부 행동 후보 가로 막대 차트
    max_sub_pct = max((s["time_pct"] for s in data["sub_breakdown"]), default=1.0) or 1.0
    sub_bars_html = []
    for s in data["sub_breakdown"]:
        w_pct = max(1.5, (s["time_pct"] / max_sub_pct) * 100.0) if s["rows"] > 0 else 0.0
        opacity = "1" if s["rows"] > 0 else "0.42"
        sub_bars_html.append(
            f"""
            <div class="bar-row" style="opacity:{opacity}">
              <div class="bar-label">
                <span class="badge-dot" style="background:{s['color']}"></span>
                <div>
                  <div class="bar-name">{html.escape(s['label'])}</div>
                  <div class="bar-desc">{html.escape(s['desc'])}</div>
                </div>
              </div>
              <div class="bar-track-wrap">
                <div class="bar-track">
                  <div class="bar-fill" style="width:{w_pct:.1f}%; background:{s['color']}"></div>
                </div>
              </div>
              <div class="bar-stat">
                <b>{s['time_pct']}%</b>
                <span>{s['minutes']}분 ({s['rows']}행)</span>
              </div>
            </div>
            """
        )

    # 체류시간 티어 비교 바 (행 비율 vs 시간 비율)
    dur_rows_html = []
    for d in data["duration_breakdown"]:
        dur_rows_html.append(
            f"""
            <div class="dual-row">
              <div class="dual-title">{html.escape(d['label'])}</div>
              <div class="dual-bars">
                <div class="mini-line">
                  <span class="mini-tag">행 비율</span>
                  <div class="mini-track"><div style="width:{d['row_pct']}%; background:#64748b"></div></div>
                  <span class="mini-val">{d['row_pct']}% ({d['rows']}행)</span>
                </div>
                <div class="mini-line">
                  <span class="mini-tag">시간 비중</span>
                  <div class="mini-track"><div style="width:{d['time_pct']}%; background:{d['color']}"></div></div>
                  <span class="mini-val"><b>{d['time_pct']}%</b> ({d['minutes']}분)</span>
                </div>
              </div>
            </div>
            """
        )

    # 앱 점유율 바
    max_app_pct = max((a["time_pct"] for a in data["app_breakdown"]), default=1.0) or 1.0
    app_rows_html = []
    for a in data["app_breakdown"][:10]:
        w = (a["time_pct"] / max_app_pct) * 100.0
        app_rows_html.append(
            f"""
            <div class="app-row">
              <div class="app-name">{html.escape(a['app'])}</div>
              <div class="mini-track"><div style="width:{w:.1f}%; background:#0f766e"></div></div>
              <div class="app-val"><b>{a['time_pct']}%</b> ({a['minutes']}분 · {a['rows']}행)</div>
            </div>
            """
        )

    # 14+1 핵심 피처 분위수 표 & 스케일 박스바
    quantile_rows_html = []
    for fq in data["feature_quantiles"]:
        denom = fq["p90"] * 1.25 if fq["p90"] > 0 else (fq["max"] or 1.0)
        p25_pos = min(100.0, (fq["p25"] / denom) * 100.0)
        p50_pos = min(100.0, (fq["p50"] / denom) * 100.0)
        p75_pos = min(100.0, (fq["p75"] / denom) * 100.0)
        p90_pos = min(100.0, (fq["p90"] / denom) * 100.0)
        iqr_w = max(2.0, p75_pos - p25_pos)
        quantile_rows_html.append(
            f"""
            <tr>
              <td>
                <div class="f-name">{html.escape(fq['col'])}</div>
                <div class="f-sub">{html.escape(fq['group'])} · {html.escape(fq['desc'])}</div>
              </td>
              <td class="num">{fq['nonzero_pct']}%</td>
              <td class="num">{fq['p25']}</td>
              <td class="num"><b>{fq['p50']}</b></td>
              <td class="num">{fq['p75']}</td>
              <td class="num highlight">{fq['p90']}</td>
              <td class="num">{fq['max']}</td>
              <td class="num">{fq['nz_p50']}</td>
              <td style="min-width:150px">
                <div class="q-box-track" title="P25={fq['p25']} | P50={fq['p50']} | P75={fq['p75']} | P90={fq['p90']}">
                  <div class="q-whisker" style="left:0%; width:{p90_pos:.1f}%"></div>
                  <div class="q-iqr" style="left:{p25_pos:.1f}%; width:{iqr_w:.1f}%"></div>
                  <div class="q-med" style="left:{p50_pos:.1f}%"></div>
                </div>
              </td>
            </tr>
            """
        )

    # K-Means++ 자연 군집 카드
    cluster_cards_html = []
    for c in data["clusters"]:
        reps_html = " · ".join(html.escape(s) for s in c["rep_samples"])
        cluster_cards_html.append(
            f"""
            <div class="cluster-card">
              <div class="cluster-head">
                <span class="cluster-badge">{c['cluster_no']}</span>
                <div class="cluster-title">{html.escape(c['auto_tag'])}</div>
                <div class="cluster-share">{c['time_pct']}% <span>({c['minutes']}분 / {c['row_count']}행)</span></div>
              </div>
              <div class="cluster-metrics">
                <div><span>활동비율</span><b>{c['med_act']}%</b></div>
                <div><span>KPM</span><b>{c['med_kpm']}</b></div>
                <div><span>드래그/분</span><b>{c['med_drag']}px</b></div>
                <div><span>클릭유지</span><b>{c['med_hold']}ms</b></div>
                <div><span>단발클릭/분</span><b>{c['med_click']}</b></div>
                <div><span>연속무입력</span><b>{c['med_idle_blk']}초</b></div>
              </div>
              <div class="cluster-meta"><b>주요 앱:</b> {html.escape(c['top_apps'])}</div>
              <div class="cluster-meta"><b>대응 규칙 패턴:</b> {html.escape(c['dominant_rule'])}</div>
              <div class="cluster-meta rep"><b>대표 행:</b> {reps_html}</div>
            </div>
            """
        )

    noise_banner = ""
    if data.get("raw_noise_audit"):
        na = data["raw_noise_audit"]
        noise_banner = f"""
        <div class="alert-box">
          <b>⚠️ 원본 64컬럼 노이즈 자동 감지:</b>
          <code>시스템_미디어키_이벤트</code>가 전체 유효 구간의 <b>{na['media_key_nonzero_pct']}%</b>(중앙값 {na['media_key_median']}회)에서 백그라운드 노이즈로 찍혀 분석에서 자동 배제되었습니다.
          또한 출현율 4% 미만 희소 피처 <b>{len(na['dead_columns'])}개</b>가 제외되었습니다.
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>행동 데이터 정밀 분석 리포트 — {esc_src}</title>
<style>
  :root {{
    --bg: #f8fafc;
    --card: #ffffff;
    --border: #e2e8f0;
    --text: #0f172a;
    --muted: #64748b;
    --accent: #2563eb;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Pretendard", sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
    font-variant-numeric: tabular-nums;
  }}
  .container {{ max-width: 1360px; margin: 0 auto; padding: 28px 24px 64px; }}
  header {{
    background: linear-gradient(135deg, #0f172a 0%, #1e293b 100%);
    color: #fff;
    padding: 28px 32px;
    border-radius: 16px;
    margin-bottom: 22px;
    box-shadow: 0 10px 25px rgba(15,23,42,0.08);
  }}
  header h1 {{ margin: 0 0 6px; font-size: 24px; font-weight: 700; }}
  header .sub {{ color: #cbd5e1; font-size: 13.5px; word-break: break-all; }}
  .kpi-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 14px;
    margin-bottom: 22px;
  }}
  .kpi {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 18px 20px;
  }}
  .kpi .k-label {{ font-size: 12.5px; color: var(--muted); font-weight: 600; }}
  .kpi .k-val {{ font-size: 26px; font-weight: 800; margin: 4px 0 2px; color: #0f172a; }}
  .kpi .k-sub {{ font-size: 12px; color: var(--muted); }}
  .alert-box {{
    background: #fffbeb;
    border: 1px solid #fde68a;
    color: #92400e;
    padding: 14px 18px;
    border-radius: 12px;
    margin-bottom: 22px;
    font-size: 13.5px;
  }}
  .section {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 24px 26px;
    margin-bottom: 22px;
  }}
  .section h2 {{
    margin: 0 0 6px;
    font-size: 18px;
    font-weight: 700;
    display: flex;
    align-items: center;
    gap: 8px;
  }}
  .section .sec-desc {{ margin: 0 0 18px; font-size: 13.5px; color: var(--muted); }}
  .grid-2 {{ display: grid; grid-template-columns: 1fr 1.25fr; gap: 24px; align-items: center; }}
  @media (max-width: 960px) {{ .grid-2 {{ grid-template-columns: 1fr; }} }}
  .donut-box {{ display: flex; align-items: center; gap: 24px; flex-wrap: wrap; justify-content: center; }}
  .donut-wrap {{ position: relative; width: 180px; height: 180px; }}
  .donut-center {{
    position: absolute; inset: 0; display: flex; flex-direction: column;
    align-items: center; justify-content: center; text-align: center; pointer-events: none;
  }}
  .donut-center b {{ font-size: 22px; font-weight: 800; }}
  .donut-center span {{ font-size: 11.5px; color: var(--muted); }}
  .legend-list {{ display: flex; flex-direction: column; gap: 10px; min-width: 230px; }}
  .legend-item {{ display: flex; align-items: center; gap: 10px; }}
  .dot {{ width: 12px; height: 12px; border-radius: 4px; flex-shrink: 0; }}
  .legend-title {{ font-size: 13.5px; font-weight: 700; }}
  .legend-sub {{ font-size: 12px; color: var(--muted); }}

  .bar-row {{
    display: grid;
    grid-template-columns: minmax(240px, 1.3fr) 1.6fr 135px;
    gap: 14px;
    align-items: center;
    padding: 9px 0;
    border-bottom: 1px dashed #f1f5f9;
  }}
  @media (max-width: 820px) {{ .bar-row {{ grid-template-columns: 1fr; gap: 6px; }} }}
  .bar-label {{ display: flex; align-items: flex-start; gap: 9px; }}
  .badge-dot {{ width: 10px; height: 10px; border-radius: 50%; margin-top: 5px; flex-shrink: 0; }}
  .bar-name {{ font-size: 13.5px; font-weight: 700; }}
  .bar-desc {{ font-size: 11.5px; color: var(--muted); }}
  .bar-track {{ height: 12px; background: #f1f5f9; border-radius: 999px; overflow: hidden; }}
  .bar-fill {{ height: 100%; border-radius: 999px; }}
  .bar-stat {{ text-align: right; font-size: 13px; }}
  .bar-stat span {{ display: block; font-size: 11.5px; color: var(--muted); }}

  .dual-row {{ padding: 10px 0; border-bottom: 1px solid #f1f5f9; }}
  .dual-title {{ font-size: 13px; font-weight: 700; margin-bottom: 6px; }}
  .mini-line {{ display: grid; grid-template-columns: 62px 1fr 125px; gap: 10px; align-items: center; margin-bottom: 4px; }}
  .mini-tag {{ font-size: 11.5px; color: var(--muted); }}
  .mini-track {{ height: 9px; background: #f1f5f9; border-radius: 999px; overflow: hidden; }}
  .mini-track > div {{ height: 100%; border-radius: 999px; }}
  .mini-val {{ font-size: 12px; text-align: right; }}

  .app-row {{ display: grid; grid-template-columns: 190px 1fr 165px; gap: 12px; align-items: center; padding: 6px 0; }}
  .app-name {{ font-size: 13px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
  .app-val {{ font-size: 12.5px; text-align: right; }}

  .table-wrap {{ overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ padding: 10px 10px; border-bottom: 1px solid var(--border); text-align: left; }}
  th {{ background: #f8fafc; font-weight: 700; color: #334155; font-size: 12px; white-space: nowrap; }}
  td.num, th.num {{ text-align: right; }}
  td.highlight {{ color: var(--accent); font-weight: 700; }}
  .f-name {{ font-weight: 700; color: #0f172a; }}
  .f-sub {{ font-size: 11.5px; color: var(--muted); }}
  .q-box-track {{ position: relative; height: 14px; background: #f1f5f9; border-radius: 4px; }}
  .q-whisker {{ position: absolute; top: 6px; height: 2px; background: #94a3b8; }}
  .q-iqr {{ position: absolute; top: 2px; height: 10px; background: #93c5fd; border-radius: 2px; }}
  .q-med {{ position: absolute; top: 0; width: 3px; height: 14px; background: #1d4ed8; border-radius: 1px; }}

  .scatter-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(460px, 1fr)); gap: 18px; }}
  @media (max-width: 600px) {{ .scatter-grid {{ grid-template-columns: 1fr; }} }}
  .scatter-card {{ border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; background: #fcfdff; }}
  .scatter-card h3 {{ margin: 0 0 4px; font-size: 14.5px; }}
  .scatter-card p {{ margin: 0 0 10px; font-size: 12px; color: var(--muted); }}
  canvas.scatter-canvas {{ width: 100%; height: 280px; display: block; background: #fff; border: 1px solid #f1f5f9; border-radius: 8px; cursor: crosshair; }}

  .cluster-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 14px; }}
  .cluster-card {{ border: 1px solid var(--border); border-radius: 12px; padding: 16px; background: #fff; }}
  .cluster-head {{ display: flex; align-items: center; gap: 8px; margin-bottom: 10px; }}
  .cluster-badge {{ background: #0f172a; color: #fff; font-weight: 800; font-size: 12px; padding: 3px 8px; border-radius: 6px; }}
  .cluster-title {{ font-weight: 700; font-size: 14px; flex: 1; }}
  .cluster-share {{ font-weight: 800; font-size: 14px; color: var(--accent); }}
  .cluster-share span {{ font-weight: 400; font-size: 11.5px; color: var(--muted); }}
  .cluster-metrics {{
    display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px;
    background: #f8fafc; padding: 10px; border-radius: 8px; margin-bottom: 10px;
  }}
  .cluster-metrics div span {{ display: block; font-size: 11px; color: var(--muted); }}
  .cluster-metrics div b {{ font-size: 13px; }}
  .cluster-meta {{ font-size: 12px; color: #334155; margin-top: 4px; }}
  .cluster-meta.rep {{ color: var(--muted); font-size: 11.5px; }}

  .timeline-item {{ padding: 14px 0; border-bottom: 1px solid var(--border); }}
  .timeline-item:last-child {{ border-bottom: none; }}
  .tl-head {{ display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 8px; margin-bottom: 6px; }}
  .tl-title {{ font-weight: 700; font-size: 14px; }}
  .tl-meta {{ font-size: 12px; color: var(--muted); }}
  .tl-strip {{
    display: flex; width: 100%; height: 22px; border-radius: 6px; overflow: hidden;
    background: #e2e8f0; margin-bottom: 7px; border: 1px solid #cbd5e1;
  }}
  .tl-seg {{ height: 100%; transition: opacity 0.12s; cursor: pointer; }}
  .tl-seg:hover {{ opacity: 0.72; }}
  .tl-notes {{ font-size: 12px; color: #334155; background: #f8fafc; padding: 8px 12px; border-radius: 8px; }}

  .filter-bar {{ display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 14px; align-items: center; }}
  .filter-bar select, .filter-bar input {{
    padding: 7px 11px; border: 1px solid #cbd5e1; border-radius: 8px; font-size: 13px; background: #fff;
  }}
  #tooltip {{
    position: fixed; display: none; z-index: 9999; pointer-events: none;
    background: rgba(15, 23, 42, 0.95); color: #fff; padding: 10px 13px;
    border-radius: 9px; font-size: 12px; max-width: 340px; box-shadow: 0 8px 20px rgba(0,0,0,0.22);
    line-height: 1.45;
  }}
  @media print {{
    body {{ background: #fff; }}
    .section, .kpi {{ break-inside: avoid; box-shadow: none; }}
  }}
</style>
</head>
<body>
<div id="tooltip"></div>
<div class="container">
  <header>
    <h1>📊 공부시간 AI — 핵심 14개 물리 피처 &amp; 행동 클래스 분석 대시보드</h1>
    <div class="sub">분석 파일: {esc_path} &nbsp;|&nbsp; 생성 시각: {html.escape(data['generated_at'])}</div>
  </header>

  {noise_banner}

  <div class="kpi-grid">
    <div class="kpi">
      <div class="k-label">총 분석 시간</div>
      <div class="k-val">{data['total_minutes']}분</div>
      <div class="k-sub">약 {data['total_hours']}시간 ({data['session_count']}개 세션)</div>
    </div>
    <div class="kpi">
      <div class="k-label">전체 기록 구간(행)</div>
      <div class="k-val">{data['total_rows']}행</div>
      <div class="k-sub">유효(≥3초) {data['valid_rows']}행 · 전환(&lt;3초) {data['short_rows']}행</div>
    </div>
    <div class="kpi">
      <div class="k-label">유입력 활동 시간 비중</div>
      <div class="k-val">{round(data['macro_breakdown'][0]['time_pct'] + data['macro_breakdown'][1]['time_pct'], 1)}%</div>
      <div class="k-sub">키보드 {data['macro_breakdown'][0]['time_pct']}% + 마우스 {data['macro_breakdown'][1]['time_pct']}%</div>
    </div>
    <div class="kpi">
      <div class="k-label">무입력 정지 시간 비중</div>
      <div class="k-val">{data['macro_breakdown'][2]['time_pct']}%</div>
      <div class="k-sub">대기 · 깊은 숙고/손필기 · 멍때리기 · 이탈 포함</div>
    </div>
  </div>

  <!-- 1. 상위 대그룹 도넛 + 체류시간/앱 비율 -->
  <div class="section">
    <h2>1. 전체 데이터 대그룹 비율 &amp; 체류 시간·앱 점유율</h2>
    <p class="sec-desc">상위 4개 피처(<code>실제_활동_비율</code>, <code>최장_무입력_공백</code>, <code>타자속도 KPM</code>, <code>체류_시간</code>)가 전체 시간을 어떻게 양분하는지 보여줍니다.</p>
    <div class="grid-2">
      <div class="donut-box">
        <div class="donut-wrap">
          {donut_svg}
          <div class="donut-center">
            <b>{data['total_minutes']}m</b>
            <span>전체 시간 기준</span>
          </div>
        </div>
        <div class="legend-list">
          {"".join(macro_legend_rows)}
        </div>
      </div>
      <div>
        <h3 style="margin:0 0 8px; font-size:14px;">⏱️ 구간 체류 시간 분포 (행 개수 비율 vs 실제 시간 비중)</h3>
        {"".join(dur_rows_html)}
      </div>
    </div>
    <div style="margin-top:22px; padding-top:18px; border-top:1px solid var(--border);">
      <h3 style="margin:0 0 10px; font-size:14px;">💻 활성 앱 및 도메인별 실제 시간 점유율 (Top 10)</h3>
      {"".join(app_rows_html)}
    </div>
  </div>

  <!-- 2. 세부 행동 후보 15종 비율 -->
  <div class="section">
    <h2>2. 계층적 물리 피처 분기 결과 — 세부 행동 후보 비율</h2>
    <p class="sec-desc">상위 대그룹 내부에서 10개 정밀 피처 및 ±5분(Lag/Lead) 물리 맥락으로 분기된 세부 행동 분포입니다. 클래스 재정의 시 각 행동의 데이터 충분성을 바로 판단할 수 있습니다.</p>
    {"".join(sub_bars_html)}
  </div>

  <!-- 3. 2D 인터랙티브 산점도 4종 -->
  <div class="section">
    <h2>3. 핵심 피처 쌍 2D 인터랙티브 산점도 (마우스를 올리면 실제 행 정보 표시)</h2>
    <p class="sec-desc">점 위에 커서를 올리면 해당 구간의 <code>#전체_순번</code>, <code>세션_ID</code>, <code>시각</code>, <code>활성 앱</code>, <code>피처 수치</code>를 즉시 확인할 수 있습니다.</p>
    <div class="scatter-grid">
      <div class="scatter-card">
        <h3>① 타이핑 리듬 분기: 타자속도(KPM) vs Flight 표준편차(ms)</h3>
        <p>우측 하단(고속·일정 리듬 Flow) vs 좌측 상단(생각하며 멈췄다 치는 숙고형 타이핑)</p>
        <canvas id="sc1" class="scatter-canvas"></canvas>
      </div>
      <div class="scatter-card">
        <h3>② 정독 vs 조작 분기: 분당 좌드래그(px, log) vs 클릭 유지시간(ms, log)</h3>
        <p>우측 상단(블록 씌우며 능동 정독) vs 좌측 하단(단발 클릭 UI 조작/탐색)</p>
        <canvas id="sc2" class="scatter-canvas"></canvas>
      </div>
      <div class="scatter-card">
        <h3>③ 목적성 vs 가짜 활성화: 궤적 직선성 vs 분당 흔들림(Jitter)</h3>
        <p>좌측 상단(직선성 낮고 흔들림 높은 무목적 커서 배회·피로 의심 구간)</p>
        <canvas id="sc3" class="scatter-canvas"></canvas>
      </div>
      <div class="scatter-card">
        <h3>④ 무입력 정지군 분기: 연속 무입력 누적(초) vs 직후 5분 활동비율(%)</h3>
        <p>상단(고민/손필기 후 활발한 작업 재개) vs 우측 하단(피로 정체 및 ≥180초 장기 이탈)</p>
        <canvas id="sc4" class="scatter-canvas"></canvas>
      </div>
    </div>
  </div>

  <!-- 4. 14+1 피처 분위수 테이블 -->
  <div class="section">
    <h2>4. 핵심 물리 피처 실측 분위수 기준표 (유효 ≥3초 구간 기준)</h2>
    <p class="sec-desc">본인 데이터의 실제 리듬 분포입니다. 클래스 규칙이나 초기 경계값을 정할 때 P50(중앙값)과 P75~P90을 기준으로 삼으세요.</p>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th scope="col">피처명 및 역할</th>
            <th scope="col" class="num">출현율(&gt;0)</th>
            <th scope="col" class="num">P25</th>
            <th scope="col" class="num">중앙값(P50)</th>
            <th scope="col" class="num">P75</th>
            <th scope="col" class="num">상위10%(P90)</th>
            <th scope="col" class="num">최댓값</th>
            <th scope="col" class="num">유입력 P50</th>
            <th scope="col">분포 (P25~P75 박스 / P90 선)</th>
          </tr>
        </thead>
        <tbody>
          {"".join(quantile_rows_html)}
        </tbody>
      </table>
    </div>
  </div>

  <!-- 5. 비지도 자연 군집화 -->
  <div class="section">
    <h2>5. 비지도 자연 군집화 결과 (Rate → log1p → Robust IQR 스케일링 + K-Means++, K=8)</h2>
    <p class="sec-desc">사전 클래스 정의 없이 순수 물리 데이터 유사도만으로 묶었을 때 자연 발생하는 8개 행동 덩어리와 대표 행 번호입니다.</p>
    <div class="cluster-grid">
      {"".join(cluster_cards_html)}
    </div>
  </div>

  <!-- 6. 세션별 시계열 타임라인 + 회고 노트 대조 -->
  <div class="section">
    <h2>6. 세션별 행동 타임라인 스트립 &amp; 회고 노트(session_notes) 대조</h2>
    <p class="sec-desc">컬러 막대의 각 구간에 마우스를 올리면 해당 시각과 경과 분(<code>세션_경과_분</code>)이 표시되어 아래 회고 메모와 즉시 대조할 수 있습니다.</p>
    <div id="timeline-container"></div>
  </div>

  <!-- 7. 라벨링 보조용 구간 탐색 테이블 -->
  <div class="section">
    <h2>7. 라벨링 보조용 구간 필터 &amp; 상세 조회기 (최대 150행 미리보기)</h2>
    <p class="sec-desc">세션이나 행동 패턴별로 실제 구간 데이터를 필터링하여 라벨링 기준을 검증하세요.</p>
    <div class="filter-bar">
      <select id="f-session"><option value="ALL">모든 세션</option></select>
      <select id="f-sub"><option value="ALL">모든 세부 행동 패턴</option></select>
      <input type="text" id="f-search" placeholder="앱 이름 검색 (예: Notion, Safari, Code)..." />
      <span id="f-count" style="font-size:12.5px; color:var(--muted); font-weight:600;"></span>
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th scope="col">#순번</th>
            <th scope="col">세션</th>
            <th scope="col">시각 (경과분)</th>
            <th scope="col">활성 앱</th>
            <th scope="col">세부 행동 후보</th>
            <th scope="col" class="num">체류(초)</th>
            <th scope="col" class="num">활동(%)</th>
            <th scope="col" class="num">공백(초)</th>
            <th scope="col" class="num">KPM</th>
            <th scope="col" class="num">Flight편차</th>
            <th scope="col" class="num">드래그(px)</th>
            <th scope="col" class="num">클릭유지</th>
            <th scope="col" class="num">단발클릭</th>
            <th scope="col" class="num">스크롤</th>
            <th scope="col" class="num">직선성</th>
            <th scope="col" class="num">Jitter/분</th>
          </tr>
        </thead>
        <tbody id="explorer-tbody"></tbody>
      </table>
    </div>
  </div>
</div>

<script>
const DATA = {json_payload};
const tooltip = document.getElementById('tooltip');

function esc(s) {{
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}}

function showTip(ev, htmlContent) {{
  tooltip.innerHTML = htmlContent;
  tooltip.style.display = 'block';
  const pad = 14;
  let x = ev.clientX + pad;
  let y = ev.clientY + pad;
  if (x + 340 > window.innerWidth) x = ev.clientX - 350;
  if (y + 180 > window.innerHeight) y = ev.clientY - 180;
  tooltip.style.left = Math.max(8, x) + 'px';
  tooltip.style.top = Math.max(8, y) + 'px';
}}

function hideTip() {{
  tooltip.style.display = 'none';
}}

// 세션별 타임라인 렌더링
(function renderTimelines() {{
  const wrap = document.getElementById('timeline-container');
  const htmlParts = DATA.sessions.map(sess => {{
    const totalDur = sess.segments.reduce((a, b) => a + b.dur, 0) || 1;
    const segBars = sess.segments.map(sg => {{
      const w = Math.max(0.15, (sg.dur / totalDur) * 100);
      const tip = `<b>#${{sg.seq}} (${{esc(sess.sid)}} · 경과 ${{sg.emin}}분)</b><br>` +
                  `${{esc(sg.st)}} ~ ${{esc(sg.et)}} (${{sg.dur}}초)<br>` +
                  `앱: <b>${{esc(sg.app)}}</b><br>` +
                  `패턴: <b>${{esc(sg.sub)}}</b><br>` +
                  `활동 ${{sg.act}}% | KPM ${{sg.kpm}} | 드래그 ${{sg.drag}}px | 공백 ${{sg.idle}}초`;
      return `<div class="tl-seg" style="width:${{w.toFixed(3)}}%; background:${{sg.color}}" data-tip="${{esc(tip)}}"></div>`;
    }}).join('');

    return `
      <div class="timeline-item">
        <div class="tl-head">
          <div class="tl-title">${{esc(sess.sid)}} · ${{esc(sess.topic)}} <span style="font-weight:500; color:#64748b;">(행 ${{esc(sess.row_range)}}, ${{sess.minutes}}분)</span></div>
          <div class="tl-meta">${{esc(sess.date)}} ${{esc(sess.start)}}~${{esc(sess.end)}} | 체감집중: <b>${{esc(sess.focus)}}</b> | 키보드 ${{sess.kb_pct}}% · 마우스 ${{sess.ms_pct}}% · 무입력 ${{sess.idle_pct}}%</div>
        </div>
        <div class="tl-strip">${{segBars}}</div>
        <div class="tl-notes">
          <b>집중풀림/이탈 메모:</b> ${{esc(sess.distract_note)}} &nbsp;|&nbsp;
          <b>작업/동작 특이사항:</b> ${{esc(sess.behavior_note)}}
        </div>
      </div>
    `;
  }});
  wrap.innerHTML = htmlParts.join('');
  wrap.addEventListener('mousemove', ev => {{
    const t = ev.target.closest('.tl-seg');
    if (t && t.dataset.tip) showTip(ev, t.dataset.tip);
    else hideTip();
  }});
  wrap.addEventListener('mouseleave', hideTip);
}})();

// Canvas 2D 산점도 렌더러
function drawScatter(canvasId, pts, xFn, yFn, xLabel, yLabel, logX, logY) {{
  const canvas = document.getElementById(canvasId);
  if (!canvas) return;
  const dpr = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  const W = rect.width || 480;
  const H = rect.height || 280;
  canvas.width = W * dpr;
  canvas.height = H * dpr;
  const ctx = canvas.getContext('2d');
  ctx.scale(dpr, dpr);

  const padL = 48, padR = 18, padT = 16, padB = 34;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const tx = v => logX ? Math.log10(Math.max(0, v) + 1) : v;
  const ty = v => logY ? Math.log10(Math.max(0, v) + 1) : v;

  if (!pts.length) return;
  const xs = pts.map(p => tx(xFn(p)));
  const ys = pts.map(p => ty(yFn(p)));
  const minX = Math.min(0, ...xs), maxX = Math.max(1e-3, ...xs) * 1.05;
  const minY = Math.min(0, ...ys), maxY = Math.max(1e-3, ...ys) * 1.05;

  ctx.strokeStyle = '#f1f5f9';
  ctx.fillStyle = '#64748b';
  ctx.font = '11px -apple-system, sans-serif';
  for (let i = 0; i <= 4; i++) {{
    const gx = padL + (plotW * i) / 4;
    const gy = padT + plotH - (plotH * i) / 4;
    ctx.beginPath(); ctx.moveTo(gx, padT); ctx.lineTo(gx, padT + plotH); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(padL, gy); ctx.lineTo(padL + plotW, gy); ctx.stroke();

    const xvRaw = minX + ((maxX - minX) * i) / 4;
    const yvRaw = minY + ((maxY - minY) * i) / 4;
    const xvDisp = logX ? Math.round(Math.pow(10, xvRaw) - 1) : Math.round(xvRaw * 10) / 10;
    const yvDisp = logY ? Math.round(Math.pow(10, yvRaw) - 1) : Math.round(yvRaw * 10) / 10;
    ctx.fillText(String(xvDisp), gx - 10, padT + plotH + 15);
    ctx.fillText(String(yvDisp), 6, gy + 4);
  }}

  ctx.fillStyle = '#334155';
  ctx.font = '600 11.5px -apple-system, sans-serif';
  ctx.fillText(xLabel, padL + plotW / 2 - 45, H - 5);

  const screenPts = pts.map(p => {{
    const px = padL + ((tx(xFn(p)) - minX) / (maxX - minX)) * plotW;
    const py = padT + plotH - ((ty(yFn(p)) - minY) / (maxY - minY)) * plotH;
    ctx.beginPath();
    ctx.arc(px, py, 4.2, 0, Math.PI * 2);
    ctx.fillStyle = p.color + 'cc';
    ctx.fill();
    return {{ px, py, p }};
  }});

  canvas.onmousemove = ev => {{
    const r = canvas.getBoundingClientRect();
    const mx = ev.clientX - r.left;
    const my = ev.clientY - r.top;
    let best = null, bestD = 100;
    for (const sp of screenPts) {{
      const d = (sp.px - mx) ** 2 + (sp.py - my) ** 2;
      if (d < bestD) {{ bestD = d; best = sp.p; }}
    }}
    if (best) {{
      showTip(ev,
        `<b>#${{best.seq}} (${{esc(best.sid)}} · 경과 ${{best.emin}}분)</b><br>` +
        `시각: ${{esc(best.time)}} (${{best.dur}}초)<br>` +
        `앱: <b>${{esc(best.app)}}</b><br>` +
        `분류: <b>${{esc(best.sub)}}</b><br>` +
        `KPM ${{best.kpm}} | Flight편차 ${{best.flight}}ms | 드래그/분 ${{best.drag_pm}}px<br>` +
        `클릭유지 ${{best.hold}}ms | 직선성 ${{best.straight}} | Jitter/분 ${{best.jitter_pm}}`
      );
    }} else {{
      hideTip();
    }}
  }};
  canvas.onmouseleave = hideTip;
}}

function renderAllScatters() {{
  const kbPts = DATA.points.filter(p => p.kpm > 0);
  const msPts = DATA.points.filter(p => p.act >= 5 && p.kpm < 15);
  const actPts = DATA.points.filter(p => p.act >= 5);
  const idlePts = DATA.points.filter(p => p.act < 5);

  drawScatter('sc1', kbPts, p => p.kpm, p => p.flight, '타자속도 (KPM)', 'Flight 편차', false, false);
  drawScatter('sc2', msPts, p => p.drag_pm, p => p.hold, '분당 좌드래그 (px, log)', '클릭유지(ms)', true, true);
  drawScatter('sc3', actPts, p => p.straight, p => p.jitter_pm, '궤적 직선성 (0~1)', '분당 Jitter', false, false);
  drawScatter('sc4', idlePts, p => p.idle_blk, p => p.lead_act, '연속 무입력 누적 (초)', '직후5분 활동%', false, false);
}}
window.addEventListener('load', renderAllScatters);
window.addEventListener('resize', renderAllScatters);

// 하단 필터 테이블 초기화
(function initExplorer() {{
  const selSess = document.getElementById('f-session');
  const selSub = document.getElementById('f-sub');
  const inpSearch = document.getElementById('f-search');
  const tbody = document.getElementById('explorer-tbody');
  const countSpan = document.getElementById('f-count');

  DATA.sessions.forEach(s => {{
    const opt = document.createElement('option');
    opt.value = s.sid;
    opt.textContent = `${{s.sid}} — ${{s.topic}} (${{s.minutes}}분)`;
    selSess.appendChild(opt);
  }});
  DATA.sub_breakdown.forEach(sb => {{
    if (sb.rows === 0) return;
    const opt = document.createElement('option');
    opt.value = sb.code;
    opt.textContent = `${{sb.label}} (${{sb.rows}}행)`;
    selSub.appendChild(opt);
  }});

  function updateTable() {{
    const sv = selSess.value;
    const bv = selSub.value;
    const q = inpSearch.value.trim().toLowerCase();
    const filtered = DATA.points.filter(p => {{
      if (sv !== 'ALL' && p.sid !== sv) return false;
      if (bv !== 'ALL' && p.sub_code !== bv) return false;
      if (q && !p.app.toLowerCase().includes(q) && !p.sub.toLowerCase().includes(q)) return false;
      return true;
    }});
    countSpan.textContent = `조건 일치: ${{filtered.length}}행 (상위 150행 표시)`;
    tbody.innerHTML = filtered.slice(0, 150).map(p => `
      <tr>
        <td class="num"><b>#${{p.seq}}</b></td>
        <td>${{esc(p.sid)}}</td>
        <td>${{esc(p.time)}} <span style="color:#64748b">(${{p.emin}}m)</span></td>
        <td>${{esc(p.app)}}</td>
        <td><span class="badge-dot" style="display:inline-block;width:8px;height:8px;margin-right:5px;background:${{p.color}}"></span>${{esc(p.sub)}}</td>
        <td class="num">${{p.dur}}</td>
        <td class="num">${{p.act}}%</td>
        <td class="num">${{p.idle}}</td>
        <td class="num"><b>${{p.kpm}}</b></td>
        <td class="num">${{p.flight}}</td>
        <td class="num">${{p.drag}}</td>
        <td class="num">${{p.hold}}</td>
        <td class="num">${{p.click}}</td>
        <td class="num">${{p.scroll}}</td>
        <td class="num">${{p.straight}}</td>
        <td class="num">${{p.jitter_pm}}</td>
      </tr>
    `).join('');
  }}

  selSess.addEventListener('change', updateTable);
  selSub.addEventListener('change', updateTable);
  inpSearch.addEventListener('input', updateTable);
  updateTable();
}})();
</script>
</body>
</html>
"""


def print_terminal_summary(data: dict[str, Any], html_path: str, md_path: str) -> None:
    print("\n" + "=" * 78)
    print(f"📊 [데이터 정밀 분석 완료] {data['source_csv']}")
    print(
        f"• 분석 규모 : {data['session_count']}개 세션 | 총 {data['total_rows']}행 "
        f"(유효≥3초 {data['valid_rows']}행 + <3초 전환 {data['short_rows']}행) | "
        f"총 {data['total_minutes']}분 ({data['total_hours']}시간)"
    )
    print("-" * 78)
    print("🧭 [1단계 상위 대그룹 비율 (시간 기준)]")
    for m in data["macro_breakdown"]:
        print(
            f"  - {m['macro']:20s} : 시간 {m['time_pct']:5.1f}% ({m['minutes']:5.1f}분) | 행 {m['row_pct']:5.1f}% ({m['rows']:3d}행)"
        )
    print("-" * 78)
    print("🔬 [2단계 세부 행동 후보 Top 8 (시간 비중 순)]")
    top_subs = sorted(data["sub_breakdown"], key=lambda x: x["minutes"], reverse=True)[:8]
    for s in top_subs:
        if s["rows"] == 0:
            continue
        print(
            f"  - {s['label']:30s} : {s['time_pct']:5.1f}% ({s['minutes']:5.1f}분, {s['rows']:3d}행)"
        )
    print("-" * 78)
    print("🧬 [비지도 K-Means++ 자연 군집 Top 5]")
    for c in data["clusters"][:5]:
        print(
            f"  - {c['cluster_no']} {c['auto_tag']:24s} : {c['time_pct']:5.1f}% ({c['minutes']:5.1f}분) | "
            f"활동 {c['med_act']}% · KPM {c['med_kpm']} · 드래그/분 {c['med_drag']}px"
        )
    print("=" * 78)
    print(f"🌐 시각 대시보드 (HTML) : {html_path}")
    print(f"📝 마크다운 요약본 (MD) : {md_path}")
    print("=" * 78 + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="공부시간 측정 AI 앱 — 핵심 14개 물리 피처 기반 CSV 데이터 정밀 분석기"
    )
    parser.add_argument(
        "csv_path",
        nargs="?",
        default=None,
        help="분석할 CSV 파일 경로 (생략 시 터미널에서 대화형 입력 가능)",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="결과 리포트(.html, .md)를 저장할 폴더 경로 (기본값: data/processed/reports/)",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="생성 완료 후 기본 웹 브라우저에서 HTML 시각 대시보드 자동 열기",
    )
    args = parser.parse_args()

    if args.csv_path:
        target_csv = normalize_input_path(args.csv_path)
    elif sys.stdin.isatty():
        try:
            user_in = input(
                f"📂 분석할 CSV 파일 경로를 입력하세요\n   (엔터 시 기본 통합 파일 '{DEFAULT_CSV_PATH}' 사용): "
            )
            target_csv = normalize_input_path(user_in)
        except EOFError:
            target_csv = DEFAULT_CSV_PATH
    else:
        target_csv = DEFAULT_CSV_PATH

    if not os.path.exists(target_csv):
        print(f"❌ 오류: CSV 파일을 찾을 수 없습니다 -> {target_csv}", file=sys.stderr)
        sys.exit(1)

    out_dir = os.path.abspath(args.out_dir) if args.out_dir else DEFAULT_REPORT_DIR
    os.makedirs(out_dir, exist_ok=True)

    stem = os.path.splitext(os.path.basename(target_csv))[0]
    html_out_path = os.path.join(out_dir, f"{stem}_analysis_report.html")
    md_out_path = os.path.join(out_dir, f"{stem}_analysis_summary.md")

    notes_map = load_session_notes(target_csv)
    rows, _fields, meta = load_and_enrich_csv(target_csv)
    analysis_data = compute_full_analysis(rows, notes_map, meta)

    html_content = render_html_dashboard(analysis_data, target_csv)
    md_content = render_markdown_summary(analysis_data, target_csv)

    with open(html_out_path, "w", encoding="utf-8") as fh:
        fh.write(html_content)
    with open(md_out_path, "w", encoding="utf-8") as fm:
        fm.write(md_content)

    print_terminal_summary(analysis_data, html_out_path, md_out_path)

    if args.open:
        webbrowser.open(f"file://{html_out_path}")


if __name__ == "__main__":
    main()

"""
공부시간 측정 AI 앱 (v2) — 설문 팝업 UI 모듈
  1) 행동 전 설문 (데이터 수집 시작 직후 팝업)
  2) 20분 주기 집중도 미니 체크 팝업 (과거 20분 집중도 1클릭 기록 · 타이핑 오입력 방지 · 미응답 자동 닫힘)
  3) 행동 완료(종료) 설문 (20분마다 선택한 집중도 내역이 시간순으로 미리 채워져 나오며 자유롭게 수정 가능)
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

# =====================================================================
# 시작 전 설문 (내 기록 구분용 15종 작업 + 컨디션) 및 종료 후 설문 선택지 정의
# =====================================================================

PLANNED_TASK_GROUPS: list[tuple[str, str, list[str]]] = [
    (
        "📚 공부·작업",
        "Study",
        [
            "💻 코딩하기",
            "🐛 디버깅",
            "📝 문서·글쓰기",
            "🎨 PPT·디자인",
            "🤖 AI 협업",
            "🔎 자료검색",
            "📖 정독·코드읽기",
            "🎧 강의듣기",
        ],
    ),
    (
        "🗂️ 준비·정리",
        "Prep",
        [
            "🗂️ 일정·노션·폴더정리",
        ],
    ),
    (
        "🍿 휴식·딴짓",
        "Distraction",
        [
            "💬 카톡·채팅",
            "📱 쇼츠·릴스",
            "🌐 웹서핑·쇼핑",
            "📸 SNS",
            "📚 웹툰",
            "🍿 유튜브·영화",
        ],
    ),
]

Q2_TASK_OPTIONS: list[str] = [
    item for _grp_label, _cat, items in PLANNED_TASK_GROUPS for item in items
]

TASK_TO_CATEGORY: dict[str, str] = {
    item: cat for _grp_label, cat, items in PLANNED_TASK_GROUPS for item in items
}

OFFLINE_PARALLEL_LABEL = "✍️ 종이책·노트·아이패드 병행 + 오프라인 작업"
OFFLINE_NONE_LABEL = "없음 (PC 단독)"

Q4_PRE_COND_OPTIONS = [
    "⚡ 맑음",
    "🙂 보통",
    "🥱 졸림·수면부족",
    "🤯 이미 지침·과부하",
]

# (단축 버튼명, 인덱스 요약 호환 문자열, 5점 척도 점수)
FOCUS_STAGE_CHOICES: list[tuple[str, str, int]] = [
    ("🚀 초몰입", "5. 🚀 초몰입 (90~100%)", 5),
    ("🌊 안정적 집중", "4. 🌊 안정적 집중 (75~89%)", 4),
    ("🎢 반반·산만", "3. 🎢 반반·산만 (55~74%)", 3),
    ("🪫 억지버팀", "2. 🪫 저조·억지 버팀 (30~54%)", 2),
    ("❌ 집중실패·비공부", "1. ❌ 집중 실패 / 비공부 (0~29%)", 1),
]

Q5_FOCUS_OPTIONS = [full_lbl for _short, full_lbl, _sc in FOCUS_STAGE_CHOICES]

Q6_GAP_LABEL_OPTIONS = [
    "🧠 고민·손필기",
    "👀 눈으로 화면 정독",
    "📱 멍때림·스마트폰",
    "🚶 자리비움",
    "😵‍💫 고민·정독하다 멍때림",
    "🤷 기억안남",
]

Q8_FATIGUE_OPTIONS = [
    "🔋 생생",
    "😮‍💨 적당히 지침",
    "🥵 방전",
]

MEMO_BEHAVIOR_EXAMPLE_TEXT = (
    '예시: "재밌는 영상 옆에 틀어놓고 데이터분석함" / "유튜브 BGM 틀어놓고 문서정리함" / '
    '"통화·회의하며 코딩함" / "간식 먹으며 한손 조작" / "에러에 막혀 지웠다 썼다 반복함"'
)

DURATION_PRESETS = [
    ("20분", 20.0),
    ("40분", 40.0),
    ("50분", 50.0),
    ("1시간", 60.0),
    ("5시간", 300.0),
]

FOCUS_CHECKIN_INTERVAL_MIN = 20

_UI_STATE_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "raw", ".collector_ui_state.json")
)


def _get_safe_ui_state_path() -> str:
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support/StudyAILogger")
    elif sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
        base = os.path.join(local_app, "StudyAILogger")
    else:
        base = os.path.expanduser("~/.study_ai_logger")
    try:
        os.makedirs(base, exist_ok=True)
        return os.path.join(base, "survey_ui_state.json")
    except Exception:
        return _UI_STATE_PATH


def _load_sticky_offline_flag() -> bool:
    for p in (_get_safe_ui_state_path(), _UI_STATE_PATH):
        try:
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8") as f:
                    return bool(json.load(f).get("offline_parallel", False))
        except Exception:
            pass
    return False


def _save_sticky_offline_flag(flag: bool) -> None:
    p = _get_safe_ui_state_path()
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"offline_parallel": bool(flag)}, f, ensure_ascii=False)
    except Exception:
        pass


def derive_session_intent_from_tasks(tasks: list[str]) -> str:
    """선택된 작업 그룹 조합으로 세션 대분류(인덱스 호환용)를 자동 산출합니다."""
    cats = {TASK_TO_CATEGORY.get(t, "Study") for t in tasks}
    if len(cats) > 1:
        return "🔀 자유 혼합 작업 (공부+준비+휴식 자연 진행)"
    only = next(iter(cats), "Study")
    if only == "Prep":
        return "🗂️ 준비·정리 (Prep)"
    if only == "Distraction":
        return "🧪 딴짓·대조군 수집 (Distraction)"
    return "📚 공부·본업 몰입 (Study)"


def play_20m_checkin_chime(slot_label: str, wall_range: str = "") -> None:
    """20분 주기 집중도 체크 팝업 시 가벼운 알림음과 OS 배너를 띄웁니다."""
    if sys.platform == "win32":
        def _win_soft() -> None:
            try:
                import winsound

                winsound.MessageBeep(winsound.MB_ICONINFORMATION)
            except Exception:
                pass

        threading.Thread(target=_win_soft, daemon=True).start()
        return

    sub_txt = f"{slot_label}" + (f" ({wall_range})" if wall_range else "")
    script = (
        f'display notification "방금 지난 20분 동안의 집중도를 클릭해 주세요." '
        f'with title "⏱️ 20분 집중도 체크" '
        f'subtitle "{sub_txt}" '
        f'sound name "Tink"'
    )
    try:
        subprocess.Popen(
            ["/usr/bin/osascript", "-e", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass

    def _chime() -> None:
        snd = "/System/Library/Sounds/Tink.aiff"
        if not os.path.exists(snd):
            snd = "/System/Library/Sounds/Ping.aiff"
        if os.path.exists(snd):
            try:
                subprocess.run(
                    ["/usr/bin/afplay", snd],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2.5,
                )
            except Exception:
                pass

    threading.Thread(target=_chime, daemon=True).start()


def play_completion_alarm(topic: str, elapsed_min: float, by_timer: bool = True) -> None:
    """측정 종료 시 OS 알림 및 차임 사운드(macOS afplay / Windows winsound)를 재생합니다."""
    print("\a", end="", flush=True)
    if sys.platform == "win32":
        def _win_chime() -> None:
            try:
                import winsound

                for _ in range(2):
                    winsound.MessageBeep(winsound.MB_ICONASTERISK)
                    time.sleep(0.35)
            except Exception:
                pass

        threading.Thread(target=_win_chime, daemon=True).start()
        return

    title_msg = "🎯 활동 구간 측정 완료!" if by_timer else "⏹️ 활동 구간 종료"
    sub_msg = f"{topic} ({elapsed_min:.1f}분 측정됨)"
    body_msg = "완료 설문창에서 기록된 집중도 내역을 확인·저장해 주세요."

    script = (
        f'display notification "{body_msg}" '
        f'with title "{title_msg}" '
        f'subtitle "{sub_msg}" '
        f'sound name "Glass"'
    )
    try:
        subprocess.Popen(
            ["/usr/bin/osascript", "-e", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass

    def _chime() -> None:
        snd = "/System/Library/Sounds/Glass.aiff"
        if not os.path.exists(snd):
            snd = "/System/Library/Sounds/Ping.aiff"
        if os.path.exists(snd):
            for _ in range(2):
                try:
                    subprocess.run(
                        ["/usr/bin/afplay", snd],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=3.0,
                    )
                    time.sleep(0.15)
                except Exception:
                    break

    threading.Thread(target=_chime, daemon=True).start()


# =====================================================================
# 20분 집중도 슬롯 빌더 및 요약 유틸리티
# =====================================================================

def _add_minutes_to_wall(start_wall_hhmm: str, offset_min: float) -> str:
    if not start_wall_hhmm:
        return ""
    try:
        fmt = "%H:%M:%S" if start_wall_hhmm.count(":") == 2 else "%H:%M"
        base = datetime.strptime(start_wall_hhmm, fmt)
        dt = base + timedelta(minutes=float(offset_min))
        return dt.strftime("%H:%M")
    except Exception:
        return ""


def build_20m_focus_slots(
    elapsed_min: float,
    recorded_checkins: list[dict[str, Any]] | None = None,
    start_wall: str = "",
    start_mono_ns: int = 0,
    end_mono_ns: int = 0,
) -> list[dict[str, Any]]:
    """
    진행 시간(분)과 20분마다 수집된 체크인 기록을 결합하여,
    행동 완료 설문지에 표시할 시간순 구간 목록(미리 선택된 값 포함)을 생성합니다.
    """
    recorded = list(recorded_checkins or [])
    rec_by_idx: dict[int, dict[str, Any]] = {}
    for item in recorded:
        try:
            idx = int(item.get("slot_idx", len(rec_by_idx)))
            rec_by_idx[idx] = dict(item)
        except Exception:
            pass

    total_m = max(1, int(round(elapsed_min)))
    step = FOCUS_CHECKIN_INTERVAL_MIN

    # 20분 미만 짧은 세션이면서 20분 체크인 기록이 없는 경우 -> 단일 구간 1줄 표시
    if elapsed_min < float(step) and not rec_by_idx:
        w0 = _add_minutes_to_wall(start_wall, 0)
        w1 = _add_minutes_to_wall(start_wall, total_m)
        w_range = f"{w0}~{w1}" if (w0 and w1) else ""
        return [
            {
                "slot_idx": 0,
                "start_min": 0.0,
                "end_min": round(float(elapsed_min), 1),
                "label": f"전체 구간 (0~{total_m}분)",
                "wall_range": w_range,
                "start_mono_ns": int(start_mono_ns),
                "end_mono_ns": int(end_mono_ns),
                "selected_short": "",
                "recorded_in_popup": False,
            }
        ]

    slots: list[dict[str, Any]] = []
    full_20m_cnt = max(len(rec_by_idx), int(elapsed_min // step))
    tail_min = elapsed_min - (full_20m_cnt * step)

    for idx in range(full_20m_cnt):
        s_m = idx * step
        e_m = (idx + 1) * step
        rec = rec_by_idx.get(idx, {})
        prev_choice = str(rec.get("selected_short") or "").strip()
        w_range = str(rec.get("wall_range") or "").strip()
        if not w_range:
            w0 = _add_minutes_to_wall(start_wall, s_m)
            w1 = _add_minutes_to_wall(start_wall, e_m)
            w_range = f"{w0}~{w1}" if (w0 and w1) else ""
        s_ns = int(rec.get("start_mono_ns") or (start_mono_ns + int(s_m * 60 * 1_000_000_000) if start_mono_ns else 0))
        e_ns = int(rec.get("end_mono_ns") or (start_mono_ns + int(e_m * 60 * 1_000_000_000) if start_mono_ns else 0))
        slots.append(
            {
                "slot_idx": idx,
                "start_min": float(s_m),
                "end_min": float(e_m),
                "label": f"{s_m}~{e_m}분",
                "wall_range": w_range,
                "start_mono_ns": s_ns,
                "end_mono_ns": e_ns,
                "selected_short": prev_choice,
                "recorded_in_popup": bool(prev_choice),
            }
        )

    # 마지막 남은 자투리 시간 처리:
    # 3분 미만 미세 자투리라면 직전 20분 구간에 자연스럽게 흡수하고, 3분 이상이면 마지막 구간 행을 추가
    if tail_min >= 3.0:
        s_m = full_20m_cnt * step
        e_m_disp = max(s_m + 1, total_m)
        w0 = _add_minutes_to_wall(start_wall, s_m)
        w1 = _add_minutes_to_wall(start_wall, e_m_disp)
        w_range = f"{w0}~{w1}" if (w0 and w1) else ""
        s_ns = start_mono_ns + int(s_m * 60 * 1_000_000_000) if start_mono_ns else 0
        slots.append(
            {
                "slot_idx": len(slots),
                "start_min": float(s_m),
                "end_min": round(float(elapsed_min), 1),
                "label": f"{s_m}~{e_m_disp}분",
                "wall_range": w_range,
                "start_mono_ns": int(s_ns),
                "end_mono_ns": int(end_mono_ns),
                "selected_short": "",
                "recorded_in_popup": False,
            }
        )
    elif slots and tail_min > 0.1:
        last = slots[-1]
        s_m_int = int(round(last["start_min"]))
        e_m_disp = max(s_m_int + 1, total_m)
        last["end_min"] = round(float(elapsed_min), 1)
        last["label"] = f"{s_m_int}~{e_m_disp}분"
        if end_mono_ns:
            last["end_mono_ns"] = int(end_mono_ns)
        w0 = _add_minutes_to_wall(start_wall, s_m_int)
        w1 = _add_minutes_to_wall(start_wall, e_m_disp)
        if w0 and w1:
            last["wall_range"] = f"{w0}~{w1}"

    return slots


def summarize_focus_slots_20m(slots_with_choices: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    """최종 확정(수정 반영)된 20분 단위 집중도 슬롯 배열을 요약 문자열 및 타임라인 JSON으로 변환합니다."""
    short_to_info = {sh: (full, sc) for sh, full, sc in FOCUS_STAGE_CHOICES}
    valid_slots: list[dict[str, Any]] = []
    stage_shorts: list[str] = []
    scores: list[int] = []

    for sl in slots_with_choices:
        sh = str(sl.get("final_short") or sl.get("selected_short") or "").strip()
        if sh not in short_to_info:
            continue
        full_lbl, sc = short_to_info[sh]
        orig_sh = str(sl.get("initial_popup_short") or "").strip()
        stage_shorts.append(sh)
        scores.append(sc)
        valid_slots.append(
            {
                "slot_idx": int(sl.get("slot_idx", len(valid_slots))),
                "label": str(sl.get("label", "")),
                "wall_range": str(sl.get("wall_range", "")),
                "start_min": float(sl.get("start_min", 0.0)),
                "end_min": float(sl.get("end_min", 0.0)),
                "start_mono_ns": int(sl.get("start_mono_ns", 0)),
                "end_mono_ns": int(sl.get("end_mono_ns", 0)),
                "selected_short": sh,
                "selected_full": full_lbl,
                "score_5pt": sc,
                "initial_popup_short": orig_sh,
                "modified_in_post_survey": bool(orig_sh and orig_sh != sh),
            }
        )

    if not scores:
        return (
            FOCUS_STAGE_CHOICES[4][1],
            {"mode": "empty", "stages": [], "slots_20m": [], "trajectory_str": ""},
        )

    avg_sc = max(1, min(5, int(round(sum(scores) / len(scores)))))
    score_to_full = {sc: full for _sh, full, sc in FOCUS_STAGE_CHOICES}
    base_full = score_to_full[avg_sc]

    traj = " → ".join(stage_shorts)
    is_varied = len(set(stage_shorts)) > 1 or len(stage_shorts) > 1
    summary_str = f"{base_full} [{traj}]" if is_varied else base_full
    return (
        summary_str,
        {
            "mode": "interval_20m" if len(valid_slots) >= 1 else "single",
            "interval_minutes": FOCUS_CHECKIN_INTERVAL_MIN,
            "stages": stage_shorts,
            "slots_20m": valid_slots,
            "avg_score_5pt": round(sum(scores) / len(scores), 2),
            "trajectory_str": traj,
        },
    )


def _summarize_focus_stages(stage_short_vals: list[str]) -> tuple[str, dict[str, Any]]:
    """하위 호환용 단계 요약 헬퍼."""
    dummy_slots = [
        {"slot_idx": i, "label": f"구간 {i+1}", "final_short": s}
        for i, s in enumerate(stage_short_vals)
    ]
    return summarize_focus_slots_20m(dummy_slots)


# =====================================================================
# Tkinter GUI 창 헬퍼
# =====================================================================

def _bring_window_front(root: Any, steal_focus: bool = True) -> None:
    root.update_idletasks()
    w = root.winfo_reqwidth()
    h = root.winfo_reqheight()
    sw = root.winfo_screenwidth()
    sh = root.winfo_screenheight()
    x = max(20, (sw - w) // 2)
    y = max(35, (sh - h) // 3)
    root.geometry(f"+{x}+{y}")
    root.attributes("-topmost", True)
    root.lift()
    if steal_focus:
        root.focus_force()
        if sys.platform == "darwin":
            try:
                subprocess.Popen(
                    [
                        "/usr/bin/osascript",
                        "-e",
                        f'tell application "System Events" to set frontmost of the first process whose unix id is {os.getpid()} to true',
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass


def _ui_font_family() -> str:
    if sys.platform == "win32":
        return "Malgun Gothic"
    if sys.platform == "darwin":
        return "Apple SD Gothic Neo"
    return "Sans"


# =====================================================================
# 1) 행동 전 설문 모달
# =====================================================================

def _gui_pre_dialog(
    default_minutes: float | None,
    default_tag: str | None,
    parent: Any = None,
) -> dict[str, Any] | None:
    import tkinter as tk
    from tkinter import ttk

    font_fam = _ui_font_family()
    result: dict[str, Any] = {}
    if parent is not None:
        root = tk.Toplevel(parent)
        root.transient(parent)
        root.grab_set()
    else:
        root = tk.Tk()
    root.title("🎯 공부시간 AI 수집기 — 데이터 수집 시작 설문")
    root.resizable(False, False)

    main = ttk.Frame(root, padding=18)
    main.pack(fill="both", expand=True)

    ttk.Label(
        main,
        text="🎯 지금 시작할 활동 체크 (행동 전 설문)",
        font=(font_fam, 15, "bold"),
    ).pack(anchor="w", pady=(0, 4))
    ttk.Label(
        main,
        text="설문을 완료하면 즉시 데이터 수집이 시작되며, 20분마다 지난 20분의 집중도 체크창이 팝업됩니다.",
        foreground="#475569",
        font=(font_fam, 10),
    ).pack(anchor="w", pady=(0, 10))

    # 1) 측정 시간 선택 (기본 40분 선택, 직접입력 1~360분 지원)
    dur_frame = ttk.LabelFrame(main, text="⏱️ 목표 활동 시간 (종료 버튼으로 언제든 조기 종료 가능)", padding=10)
    dur_frame.pack(fill="x", pady=5)

    preset_val_strs = {str(val) for _lbl, val in DURATION_PRESETS}
    if default_minutes is None:
        init_preset = "40.0"
        init_custom = ""
    elif str(float(default_minutes)) in preset_val_strs:
        init_preset = str(float(default_minutes))
        init_custom = ""
    else:
        init_preset = ""
        init_custom = str(max(1, min(360, int(round(default_minutes)))))

    dur_var = tk.StringVar(value=init_preset)
    custom_dur_var = tk.StringVar(value=init_custom)
    _syncing_dur = False

    def _validate_digits(proposed: str) -> bool:
        if proposed == "":
            return True
        return proposed.isdigit() and len(proposed) <= 3

    vcmd = (root.register(_validate_digits), "%P")

    row_d = ttk.Frame(dur_frame)
    row_d.pack(fill="x")

    def _on_preset_clicked() -> None:
        nonlocal _syncing_dur
        if _syncing_dur:
            return
        _syncing_dur = True
        try:
            if custom_dur_var.get() != "":
                custom_dur_var.set("")
        finally:
            _syncing_dur = False
        _refresh_submit_state()

    for label, val in DURATION_PRESETS:
        ttk.Radiobutton(
            row_d,
            text=label,
            value=str(val),
            variable=dur_var,
            command=_on_preset_clicked,
        ).pack(side="left", padx=(0, 14))

    ttk.Label(row_d, text="｜  직접입력:", foreground="#444444").pack(side="left", padx=(4, 4))
    custom_entry = ttk.Entry(
        row_d,
        textvariable=custom_dur_var,
        width=6,
        justify="center",
        validate="key",
        validatecommand=vcmd,
    )
    custom_entry.pack(side="left")
    ttk.Label(row_d, text="분 (1~360)").pack(side="left", padx=(4, 0))

    def _on_custom_dur_changed(*_args: Any) -> None:
        nonlocal _syncing_dur
        if _syncing_dur:
            return
        _syncing_dur = True
        try:
            txt = custom_dur_var.get().strip()
            if txt != "":
                dur_var.set("")
            elif dur_var.get() == "":
                dur_var.set("40.0")
        finally:
            _syncing_dur = False
        _refresh_submit_state()

    custom_dur_var.trace_add("write", _on_custom_dur_changed)

    # 2) 어떤 작업을 할 예정인가요?
    f_task = ttk.LabelFrame(
        main,
        text="🎯 어떤 작업을 할 예정인가요? (복수 선택 · 내 기록 구분용, 최소 1개 선택)",
        padding=10,
    )
    f_task.pack(fill="x", pady=6)
    q2_vars: list[tuple[str, tk.BooleanVar]] = []

    for grp_idx, (grp_title, _cat, items) in enumerate(PLANNED_TASK_GROUPS):
        grp_row = ttk.Frame(f_task)
        grp_row.pack(fill="x", pady=(4 if grp_idx > 0 else 0, 2))
        ttk.Label(
            grp_row,
            text=grp_title,
            font=(font_fam, 11, "bold"),
            width=11,
        ).pack(side="left", anchor="n", pady=2)

        chk_grid = ttk.Frame(grp_row)
        chk_grid.pack(side="left", fill="x", expand=True)
        for idx, opt in enumerate(items):
            bv = tk.BooleanVar(value=False)
            q2_vars.append((opt, bv))
            ttk.Checkbutton(
                chk_grid,
                text=opt,
                variable=bv,
                command=lambda: _refresh_submit_state(),
            ).grid(row=idx // 4, column=idx % 4, sticky="w", padx=(0, 14), pady=2)

    # 3) 시작 전 현재 컨디션
    f_cond = ttk.LabelFrame(
        main,
        text="🔋 현재 컨디션 (필수 1클릭)",
        padding=10,
    )
    f_cond.pack(fill="x", pady=5)
    q4_var = tk.StringVar(value="")
    row_cond = ttk.Frame(f_cond)
    row_cond.pack(fill="x")
    for opt in Q4_PRE_COND_OPTIONS:
        ttk.Radiobutton(
            row_cond,
            text=opt,
            value=opt,
            variable=q4_var,
            command=lambda: _refresh_submit_state(),
        ).pack(side="left", padx=(0, 18))

    # 4) 하단 선택 체크박스 + 안내 + 시작 버튼
    bottom_bar = ttk.Frame(main)
    bottom_bar.pack(fill="x", pady=(10, 2))

    offline_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(
        bottom_bar,
        text=f"{OFFLINE_PARALLEL_LABEL} (선택)",
        variable=offline_var,
    ).pack(side="left")

    status_lbl = ttk.Label(
        main,
        text="👉 예정 작업(1개+)과 현재 컨디션을 선택하면 데이터 수집 시작 버튼이 활성화됩니다.",
        foreground="#B45309",
    )
    status_lbl.pack(anchor="w", pady=(6, 8))

    def _resolve_valid_minutes() -> float | None:
        custom_txt = custom_dur_var.get().strip()
        if custom_txt != "":
            if not custom_txt.isdigit():
                return None
            val = int(custom_txt)
            if 1 <= val <= 360:
                return float(val)
            return None
        sel = dur_var.get().strip()
        if sel in preset_val_strs:
            return float(sel)
        return None

    def _is_form_ready() -> tuple[bool, str]:
        mins = _resolve_valid_minutes()
        if mins is None:
            return False, "⚠️ 직접입력 시간은 1 ~ 360분 사이의 숫자로 입력해 주세요."
        picked_tasks = [name for name, v in q2_vars if v.get()]
        has_cond = bool(q4_var.get().strip())
        if not picked_tasks and not has_cond:
            return False, "👉 예정 작업(1개+)과 현재 컨디션을 선택하면 시작 버튼이 활성화됩니다."
        if not picked_tasks:
            return False, "👉 어떤 작업을 할 예정인지 최소 1개 선택해 주세요."
        if not has_cond:
            return False, "👉 현재 컨디션을 선택해 주세요."
        return True, f"✅ 준비 완료! ({int(mins)}분 목표 · {', '.join(t.split(' ', 1)[-1] for t in picked_tasks)})"

    def on_cancel() -> None:
        result.clear()
        result["cancelled"] = True
        root.destroy()

    def on_submit() -> None:
        ready, _msg = _is_form_ready()
        if not ready:
            _refresh_submit_state()
            return
        minutes = _resolve_valid_minutes() or 40.0
        tasks = [name for name, v in q2_vars if v.get()]
        offline_checked = bool(offline_var.get())
        _save_sticky_offline_flag(offline_checked)

        result["minutes"] = minutes
        result["q1_intent"] = derive_session_intent_from_tasks(tasks)
        result["q2_tasks"] = tasks
        result["dev_view_planned_tasks"] = tasks
        result["q3_offline"] = [OFFLINE_PARALLEL_LABEL] if offline_checked else [OFFLINE_NONE_LABEL]
        result["q4_condition"] = q4_var.get()
        result["custom_tag"] = (default_tag or "").strip()
        root.destroy()

    btn_row = ttk.Frame(main)
    btn_row.pack(fill="x", pady=(2, 0))
    ttk.Button(btn_row, text="취소", command=on_cancel).pack(side="right", padx=6)
    start_btn = ttk.Button(btn_row, text="🚀 데이터 수집 시작 (Enter)", command=on_submit, state="disabled")
    start_btn.pack(side="right")

    def _refresh_submit_state() -> None:
        ready, msg = _is_form_ready()
        status_lbl.configure(text=msg, foreground="#059669" if ready else "#B45309")
        start_btn.configure(state="normal" if ready else "disabled")

    _refresh_submit_state()
    root.protocol("WM_DELETE_WINDOW", on_cancel)
    root.bind("<Return>", lambda _e: on_submit())

    _bring_window_front(root, steal_focus=True)
    if parent is not None:
        parent.wait_window(root)
    else:
        root.mainloop()
    return result if result else {"cancelled": True}


# =====================================================================
# 2) 20분 주기 집중도 미니 체크 팝업 (타이핑 방해 방지 · 1클릭 즉시 기록)
# =====================================================================

def open_20m_focus_checkin_modal(
    parent: Any,
    slot_info: dict[str, Any],
    auto_close_sec: int = 120,
) -> str:
    """
    20분마다 뜨는 과거 20분 집중도 1클릭 팝업.
    - 타이핑 중 Space/Enter 오입력을 막기 위해 키보드 포커스 바인딩을 걸지 않고 마우스 1클릭으로 선택합니다.
    - 자리비움 등으로 auto_close_sec(기본 120초) 동안 응답이 없으면 자동으로 닫히고 빈 문자열("")을 반환하여
      마지막 완료 설문에서 선택할 수 있게 넘깁니다.
    """
    import tkinter as tk
    from tkinter import ttk

    font_fam = _ui_font_family()
    picked: dict[str, str] = {"val": ""}

    slot_label = str(slot_info.get("label") or "지난 20분")
    wall_range = str(slot_info.get("wall_range") or "")
    topic_label = str(slot_info.get("topic_label") or "현재 활동")

    play_20m_checkin_chime(slot_label=slot_label, wall_range=wall_range)

    dlg = tk.Toplevel(parent)
    dlg.title("⏱️ 20분 집중도 체크")
    dlg.resizable(False, False)
    dlg.attributes("-topmost", True)

    outer = tk.Frame(dlg, bg="#EFF6FF", bd=2, relief="solid", padx=18, pady=14)
    outer.pack(fill="both", expand=True)

    range_txt = f"{slot_label}" + (f" ({wall_range})" if wall_range else "")
    tk.Label(
        outer,
        text=f"⏱️ 방금 지난 20분 [{range_txt}] 집중도는 어땠나요?",
        bg="#EFF6FF",
        fg="#1E3A8A",
        font=(font_fam, 13, "bold"),
    ).pack(anchor="w")

    tk.Label(
        outer,
        text=f"진행 활동: {topic_label}  |  1클릭 즉시 저장되며, 마지막 활동 종료 설문에서 언제든 수정 가능합니다.",
        bg="#EFF6FF",
        fg="#3B82F6",
        font=(font_fam, 10),
    ).pack(anchor="w", pady=(3, 12))

    btn_frame = tk.Frame(outer, bg="#EFF6FF")
    btn_frame.pack(fill="x", pady=(0, 10))

    def _choose(val: str) -> None:
        picked["val"] = val
        if dlg.winfo_exists():
            dlg.destroy()

    for short_lbl, _full_lbl, _sc in FOCUS_STAGE_CHOICES:
        b = ttk.Button(
            btn_frame,
            text=short_lbl,
            takefocus=False,
            command=lambda s=short_lbl: _choose(s),
        )
        b.pack(side="left", padx=(0, 8), ipadx=6, ipady=4)

    foot = tk.Frame(outer, bg="#EFF6FF")
    foot.pack(fill="x")

    lbl_timer = tk.Label(
        foot,
        text=f"※ 미응답 시 {auto_close_sec}초 후 자동으로 닫히며 종료 설문에서 선택할 수 있습니다.",
        bg="#EFF6FF",
        fg="#64748B",
        font=(font_fam, 9),
    )
    lbl_timer.pack(side="left")

    ttk.Button(
        foot,
        text="나중에 종료 설문에서 선택",
        takefocus=False,
        command=lambda: _choose(""),
    ).pack(side="right")

    dlg.protocol("WM_DELETE_WINDOW", lambda: _choose(""))

    # 화면 상단 중앙 배치 (타이핑 포커스 강제 탈취 없이 최상단 노출)
    dlg.update_idletasks()
    w = dlg.winfo_reqwidth()
    sw = dlg.winfo_screenwidth()
    x = max(20, (sw - w) // 2)
    dlg.geometry(f"+{x}+48")
    dlg.lift()

    rem = {"sec": max(10, int(auto_close_sec))}

    def _countdown() -> None:
        if not dlg.winfo_exists():
            return
        rem["sec"] -= 1
        if rem["sec"] <= 0:
            _choose("")
            return
        lbl_timer.configure(
            text=f"※ 미응답 시 {rem['sec']}초 후 자동으로 닫히며 종료 설문에서 선택할 수 있습니다."
        )
        dlg.after(1000, _countdown)

    dlg.after(1000, _countdown)
    parent.wait_window(dlg)
    return picked["val"]


# =====================================================================
# 3) 행동 완료(종료) 설문 — 20분마다 선택한 집중도 내역 일괄 확인 및 수정 가능
# =====================================================================

def _gui_post_dialog(summary_payload: dict[str, Any], parent: Any = None) -> dict[str, Any] | None:
    import tkinter as tk
    from tkinter import ttk

    font_fam = _ui_font_family()
    result: dict[str, Any] = {}
    if parent is not None:
        root = tk.Toplevel(parent)
        root.transient(parent)
        root.grab_set()
    else:
        root = tk.Tk()
    root.title("📝 공부시간 AI 수집기 — 행동 완료 설문 (확인 및 수정)")
    root.resizable(True, True)

    topic = summary_payload.get("topic_label", "세션")
    elapsed_min = float(summary_payload.get("elapsed_min", 0.0))
    rc = summary_payload.get("row_counts", {})
    gaps: list[dict[str, Any]] = summary_payload.get("detected_gaps", [])[:3]
    amb_windows: list[dict[str, Any]] = summary_payload.get("ambiguous_windows", [])[:3]
    is_distraction_planned = bool(summary_payload.get("is_distraction_planned", False))
    allow_resume = bool(summary_payload.get("allow_resume", False))

    # 20분 단위 슬롯 배열 준비 (기존 팝업 응답이 있으면 미리 채움)
    raw_slots = summary_payload.get("focus_slots_20m")
    if isinstance(raw_slots, list) and raw_slots:
        focus_slots = [dict(s) for s in raw_slots]
    else:
        focus_slots = build_20m_focus_slots(
            elapsed_min=elapsed_min,
            recorded_checkins=summary_payload.get("recorded_checkins_20m", []),
            start_wall=str(summary_payload.get("start_wall", "")),
            start_mono_ns=int(summary_payload.get("start_mono_ns", 0)),
            end_mono_ns=int(summary_payload.get("end_mono_ns", 0)),
        )

    # 3단 고정 레이아웃: 상단 헤더 고정 / 하단 완료 버튼 고정 / 중앙 본문 전체 스크롤
    header_frame = ttk.Frame(root, padding=(18, 14, 18, 6))
    header_frame.pack(side="top", fill="x")

    ttk.Label(
        header_frame,
        text=f"🎯 활동 완료! [{topic} | {elapsed_min:.1f}분 수집됨]",
        font=(font_fam, 15, "bold"),
    ).pack(anchor="w")
    ttk.Label(
        header_frame,
        text=(
            f"안전 저장된 로우데이터: 키보드 {rc.get('keyboard', 0):,}행 · "
            f"마우스 {rc.get('mouse', 0):,}행 · "
            f"창맥락 {rc.get('window', 0):,}행 · "
            f"시스템 {rc.get('telemetry', 0):,}행"
        ),
        foreground="#444444",
    ).pack(anchor="w", pady=(2, 2))

    # 하단 고정 푸터 (항목이 아무리 많아져도 완료 버튼이 절대 화면 밖으로 잘리지 않음)
    footer_frame = ttk.Frame(root, padding=(18, 6, 18, 14))
    footer_frame.pack(side="bottom", fill="x")
    ttk.Separator(footer_frame, orient="horizontal").pack(fill="x", pady=(0, 8))
    status_lbl = ttk.Label(footer_frame, text="", foreground="#B45309")
    status_lbl.pack(anchor="w", pady=(0, 6))
    btn_row = ttk.Frame(footer_frame)
    btn_row.pack(fill="x")

    # 중앙 스크롤 가능 본문 영역
    body_outer = ttk.Frame(root, padding=(18, 0, 12, 4))
    body_outer.pack(side="top", fill="both", expand=True)

    body_canvas = tk.Canvas(body_outer, highlightthickness=0, bd=0)
    body_vsb = ttk.Scrollbar(body_outer, orient="vertical", command=body_canvas.yview)
    body_canvas.configure(yscrollcommand=body_vsb.set)
    body_vsb.pack(side="right", fill="y")
    body_canvas.pack(side="left", fill="both", expand=True)

    main = ttk.Frame(body_canvas, padding=(0, 2, 6, 6))
    body_win_id = body_canvas.create_window((0, 0), window=main, anchor="nw")

    def _on_body_inner_configure(_event: Any = None) -> None:
        body_canvas.configure(scrollregion=body_canvas.bbox("all"))

    def _on_body_canvas_configure(event: Any) -> None:
        # 내부 프레임이 캔버스보다 좁으면 캔버스 폭에 맞추고, 더 넓으면 내용 폭을 유지해 우측 잘림 방지
        req_w = main.winfo_reqwidth()
        body_canvas.itemconfigure(body_win_id, width=max(event.width, req_w))

    main.bind("<Configure>", _on_body_inner_configure)
    body_canvas.bind("<Configure>", _on_body_canvas_configure)

    def _on_mousewheel(event: Any) -> None:
        # 스크롤이 필요할 때만 동작
        y0, y1 = body_canvas.yview()
        if y0 <= 0.0 and y1 >= 1.0:
            return
        if sys.platform == "darwin":
            step = -1 * int(event.delta)
        else:
            step = -1 * int(event.delta / 120) if abs(event.delta) >= 120 else (-1 if event.delta > 0 else 1)
        if step != 0:
            body_canvas.yview_scroll(step, "units")

    root.bind("<MouseWheel>", _on_mousewheel)
    root.bind("<Button-4>", lambda _e: body_canvas.yview_scroll(-3, "units"))
    root.bind("<Button-5>", lambda _e: body_canvas.yview_scroll(3, "units"))

    # 0) [조건부] 시작할 때 '휴식·딴짓'만 선택했던 세션용 초간편 생략 스위치
    dist_mode_var = tk.StringVar(
        value="pure_distraction" if is_distraction_planned else "study_or_mixed"
    )
    if is_distraction_planned:
        f_dist_toggle = ttk.LabelFrame(
            main,
            text="🍿 휴식·딴짓 세션 빠른 확인",
            padding=10,
        )
        f_dist_toggle.pack(fill="x", pady=(0, 6))
        ttk.Radiobutton(
            f_dist_toggle,
            text="🍿 계획대로 쉬기·딴짓만 했음 (집중도·무입력 질문 자동 생략)",
            value="pure_distraction",
            variable=dist_mode_var,
            command=lambda: _sync_distraction_visibility(),
        ).pack(anchor="w", pady=1)
        ttk.Radiobutton(
            f_dist_toggle,
            text="📚 중간에 공부·본업도 섞어서 했음 (집중도·무입력 체크 열기)",
            value="study_or_mixed",
            variable=dist_mode_var,
            command=lambda: _sync_distraction_visibility(),
        ).pack(anchor="w", pady=1)

    study_detail_container = ttk.Frame(main)

    # 1) 20분 단위 집중도 선택 내역 확인 및 자유 수정
    f_focus = ttk.LabelFrame(
        study_detail_container,
        text="1️⃣ 시간대별 집중도 확인 및 수정 (20분마다 선택한 내역이 표시됩니다 · 클릭하여 수정 가능)",
        padding=10,
    )
    f_focus.pack(fill="x", pady=4)

    bulk_row = ttk.Frame(f_focus)
    bulk_row.pack(fill="x", pady=(0, 6))
    ttk.Label(bulk_row, text="일괄 적용:", font=(font_fam, 11, "bold")).pack(
        side="left", padx=(0, 8)
    )

    slot_vars: list[tk.StringVar] = []
    slot_badge_lbls: list[tk.Label] = []

    def _apply_bulk_focus(short_val: str) -> None:
        for sv in slot_vars:
            sv.set(short_val)
        _refresh_slot_badges()
        _refresh_save_state()

    for short_lbl, _full_lbl, _sc in FOCUS_STAGE_CHOICES:
        ttk.Button(
            bulk_row,
            text=short_lbl,
            command=lambda s=short_lbl: _apply_bulk_focus(s),
        ).pack(side="left", padx=(0, 6))

    # 본문 전체가 단일 스크롤 영역으로 감싸져 있으므로 중첩 스크롤 없이 자연스럽게 배치
    slots_parent = ttk.Frame(f_focus)
    slots_parent.pack(fill="x")

    def _refresh_slot_badges() -> None:
        for idx_s, sl in enumerate(focus_slots):
            cur_val = slot_vars[idx_s].get().strip()
            init_val = str(sl.get("selected_short") or "").strip()
            blbl = slot_badge_lbls[idx_s]
            if not cur_val:
                blbl.configure(text="미선택", fg="#B45309", bg="#FEF3C7")
            elif init_val and cur_val == init_val:
                blbl.configure(text="20분체크됨", fg="#065F46", bg="#D1FAE5")
            elif init_val and cur_val != init_val:
                blbl.configure(text="수정됨", fg="#1D4ED8", bg="#DBEAFE")
            else:
                blbl.configure(text="선택됨", fg="#065F46", bg="#E2E8F0")

    for sl in focus_slots:
        init_choice = str(sl.get("selected_short") or "").strip()
        sv = tk.StringVar(value=init_choice)
        slot_vars.append(sv)

        st_row = ttk.Frame(slots_parent)
        st_row.pack(fill="x", pady=3)

        w_rng = str(sl.get("wall_range") or "").strip()
        title_txt = f"{sl.get('label', '')}" + (f" ({w_rng})" if w_rng else "")
        ttk.Label(
            st_row,
            text=title_txt,
            width=21,
            font=(font_fam, 10, "bold"),
        ).pack(side="left")

        badge = tk.Label(
            st_row,
            text="",
            width=9,
            font=(font_fam, 9, "bold"),
            padx=4,
            pady=1,
        )
        badge.pack(side="left", padx=(0, 8))
        slot_badge_lbls.append(badge)

        for short_lbl, _full_lbl, _sc in FOCUS_STAGE_CHOICES:
            ttk.Radiobutton(
                st_row,
                text=short_lbl,
                value=short_lbl,
                variable=sv,
                command=lambda: (_refresh_slot_badges(), _refresh_save_state()),
            ).pack(side="left", padx=(0, 8))

    _refresh_slot_badges()

    # 2) 무입력(30초~5분, AI·빌드 대기 제외, 최신 최대 3개) 무엇을 했는가
    f_gaps = ttk.LabelFrame(
        study_detail_container,
        text="2️⃣ 무입력(30초~5분) 구간에 무엇을 했나요? (AI·빌드 대기 제외, 최신 최대 3개)",
        padding=10,
    )
    f_gaps.pack(fill="x", pady=4)
    gap_vars: list[tuple[dict[str, Any], tk.StringVar]] = []

    if not gaps:
        ttk.Label(
            f_gaps,
            text="✨ 별도 확인이 필요한 30초~5분 순수 무입력 구간이 없습니다.",
            foreground="#059669",
        ).pack(anchor="w")
    else:
        for idx, g in enumerate(gaps):
            gtype = "📌북마크" if g.get("trigger_type") == "live_bookmark" else "⏸️무입력"
            dur_s = float(g.get("duration_sec", 0.0))
            dur_txt = f"{dur_s / 60.0:.1f}분" if dur_s >= 60 else f"{int(dur_s)}초"
            app_txt = g.get("active_app", "Unknown")
            title_txt = str(g.get("window_title", ""))[:30]
            header_str = (
                f"{idx + 1}) [{gtype}] {g.get('start_time', '')}~{g.get('end_time', '')} "
                f"({dur_txt}) | 활성창: {app_txt}"
                + (f" ({title_txt})" if title_txt and title_txt != app_txt else "")
            )
            sub_f = ttk.Frame(f_gaps)
            sub_f.pack(fill="x", pady=(4, 2))
            ttk.Label(sub_f, text=header_str, font=(font_fam, 11, "bold")).pack(anchor="w")

            gv = tk.StringVar(value="")
            gap_vars.append((g, gv))
            opt_row = ttk.Frame(sub_f)
            opt_row.pack(fill="x", pady=(1, 3))
            for opt in Q6_GAP_LABEL_OPTIONS:
                ttk.Radiobutton(
                    opt_row,
                    text=opt,
                    value=opt,
                    variable=gv,
                    command=lambda: _refresh_save_state(),
                ).pack(side="left", padx=(0, 8))

    # 고정 표시 컨테이너 (다목적 창 + 종료 피로도 + 기타 특이사항)
    always_container = ttk.Frame(main)

    # 3) 다목적·애매한 활성창 Top 3 무엇을 했는가
    f_amb = ttk.LabelFrame(
        always_container,
        text="3️⃣ 다목적 활성창에서 무엇을 했나요? (감지된 최대 3개 · 복수 선택 가능)",
        padding=10,
    )
    f_amb.pack(fill="x", pady=4)
    amb_vars: list[tuple[dict[str, Any], list[tuple[str, str, tk.BooleanVar]]]] = []

    if not amb_windows:
        ttk.Label(
            f_amb,
            text="✨ 용도가 헷갈리는 다목적 창이 감지되지 않았습니다.",
            foreground="#059669",
        ).pack(anchor="w")
    else:
        for idx, w_item in enumerate(amb_windows):
            d_sec = float(w_item.get("dwell_sec", 0.0))
            d_txt = f"{d_sec / 60.0:.1f}분" if d_sec >= 60 else f"{int(d_sec)}초"
            rep_t = w_item.get("representative_title", "")
            w_hdr = (
                f"{idx + 1}) {w_item.get('display_name', '창')} "
                + (f'— "{rep_t}" ' if rep_t else "")
                + f"({d_txt})"
            )
            wf = ttk.Frame(f_amb)
            wf.pack(fill="x", pady=(4, 2))
            ttk.Label(wf, text=w_hdr, font=(font_fam, 11, "bold")).pack(anchor="w")

            opt_f = ttk.Frame(wf)
            opt_f.pack(fill="x", pady=(1, 3))
            item_bvars: list[tuple[str, str, tk.BooleanVar]] = []
            for o_idx, opt_obj in enumerate(w_item.get("options", [])):
                lbl_txt = opt_obj["label"]
                c_hint = opt_obj["class_hint"]
                bv = tk.BooleanVar(value=False)
                item_bvars.append((lbl_txt, c_hint, bv))
                ttk.Checkbutton(
                    opt_f,
                    text=lbl_txt,
                    variable=bv,
                    command=lambda: _refresh_save_state(),
                ).grid(row=o_idx // 3, column=o_idx % 3, sticky="w", padx=(0, 12), pady=1)
            amb_vars.append((w_item, item_bvars))

    # 4) 종료 시점 피로도
    f_fat = ttk.LabelFrame(
        always_container,
        text="4️⃣ 종료 시점 피로도 (필수 1클릭)",
        padding=10,
    )
    f_fat.pack(fill="x", pady=4)
    q8_var = tk.StringVar(value="")
    row8 = ttk.Frame(f_fat)
    row8.pack(fill="x")
    for opt in Q8_FATIGUE_OPTIONS:
        ttk.Radiobutton(
            row8,
            text=opt,
            value=opt,
            variable=q8_var,
            command=lambda: _refresh_save_state(),
        ).pack(side="left", padx=(0, 22))

    # 5) 기타 특이사항
    f_memo = ttk.LabelFrame(
        always_container,
        text="5️⃣ 기타 특이사항 (선택 — 평소와 다른 행동양식이 있었다면 적어주세요)",
        padding=10,
    )
    f_memo.pack(fill="x", pady=4)
    ttk.Label(
        f_memo,
        text=MEMO_BEHAVIOR_EXAMPLE_TEXT,
        foreground="#555555",
        wraplength=700,
        justify="left",
    ).pack(anchor="w", pady=(0, 5))
    memo_var = tk.StringVar(value="")
    ttk.Entry(f_memo, textvariable=memo_var, width=82).pack(fill="x")

    def _fit_window_to_screen() -> None:
        root.update_idletasks()
        scr_w = max(800, root.winfo_screenwidth())
        scr_h = max(600, root.winfo_screenheight())
        req_w = max(
            main.winfo_reqwidth() + 48,
            header_frame.winfo_reqwidth() + 12,
            footer_frame.winfo_reqwidth() + 12,
            780,
        )
        target_w = min(req_w, int(scr_w * 0.94))
        req_h = (
            header_frame.winfo_reqheight()
            + main.winfo_reqheight()
            + footer_frame.winfo_reqheight()
            + 28
        )
        max_h = max(480, int(scr_h * 0.84))
        target_h = min(req_h, max_h)
        pos_x = max(0, (scr_w - target_w) // 2)
        pos_y = max(0, (scr_h - target_h) // 2 - 20)
        root.geometry(f"{target_w}x{target_h}+{pos_x}+{pos_y}")
        root.minsize(min(680, target_w), min(420, target_h))
        body_canvas.configure(scrollregion=body_canvas.bbox("all"))
        body_canvas.yview_moveto(0.0)

    def _is_all_non_study_selected() -> bool:
        vals = [sv.get() for sv in slot_vars]
        return bool(vals) and all(v == "❌ 집중실패·비공부" for v in vals)

    def _is_post_ready() -> tuple[bool, str]:
        pure_dist = dist_mode_var.get() == "pure_distraction"
        missing: list[str] = []

        if not pure_dist:
            if any(not sv.get().strip() for sv in slot_vars):
                missing.append("시간대별 집중도(미선택 구간)")
            if not _is_all_non_study_selected():
                if any(not gv.get().strip() for _g, gv in gap_vars):
                    missing.append("무입력 구간")

        for _w_item, bvars in amb_vars:
            if not any(bv.get() for _l, _h, bv in bvars):
                missing.append("다목적 창 활동")
                break

        if not q8_var.get().strip():
            missing.append("종료 피로도")

        if missing:
            return False, f"👉 미선택 항목을 체크해 주세요: {', '.join(missing)}"
        return True, "✅ 모든 항목이 확인되었습니다! [💾 회고 저장 & 수집 종료] 또는 Enter"

    def _refresh_save_state() -> None:
        ready, msg = _is_post_ready()
        status_lbl.configure(text=msg, foreground="#059669" if ready else "#B45309")
        save_btn.configure(state="normal" if ready else "disabled")

    def _sync_distraction_visibility() -> None:
        study_detail_container.pack_forget()
        always_container.pack_forget()

        if dist_mode_var.get() != "pure_distraction":
            study_detail_container.pack(fill="x")
        always_container.pack(fill="x")
        _fit_window_to_screen()
        _refresh_save_state()

    def on_resume_collecting() -> None:
        result.clear()
        result["resume_collecting"] = True
        root.destroy()

    def on_save() -> None:
        ready, _msg = _is_post_ready()
        if not ready:
            _refresh_save_state()
            return

        pure_dist = dist_mode_var.get() == "pure_distraction"
        if pure_dist:
            q5_summary = FOCUS_STAGE_CHOICES[4][1]
            focus_timeline = {
                "mode": "pure_distraction_skip",
                "stages": [],
                "slots_20m": [],
                "avg_score_5pt": 1.0,
                "trajectory_str": "🍿 계획대로 쉬기·딴짓만 함",
            }
            labeled_gaps: list[dict[str, Any]] = []
        else:
            finalized_slots: list[dict[str, Any]] = []
            for idx_s, sl in enumerate(focus_slots):
                copied_sl = dict(sl)
                copied_sl["initial_popup_short"] = str(sl.get("selected_short") or "")
                copied_sl["final_short"] = slot_vars[idx_s].get().strip()
                finalized_slots.append(copied_sl)
            q5_summary, focus_timeline = summarize_focus_slots_20m(finalized_slots)
            labeled_gaps = []
            for g_item, gv in gap_vars:
                sel_lbl = gv.get().strip()
                if sel_lbl:
                    copied = dict(g_item)
                    copied["selected_label"] = sel_lbl
                    labeled_gaps.append(copied)

        win_intents: list[dict[str, Any]] = []
        win_summary_tokens: list[str] = []
        for w_item, bvars in amb_vars:
            picked_lbls = [lbl for lbl, _h, bv in bvars if bv.get()]
            picked_hints = [h for _lbl, h, bv in bvars if bv.get()]
            win_intents.append(
                {
                    "target_key": w_item.get("target_key", ""),
                    "category_id": w_item.get("category_id", ""),
                    "display_name": w_item.get("display_name", ""),
                    "representative_title": w_item.get("representative_title", ""),
                    "dwell_sec": w_item.get("dwell_sec", 0.0),
                    "selected_labels": picked_lbls,
                    "mapped_class_hints": picked_hints,
                }
            )
            short_w = w_item.get("display_name", "").split(" ", 1)[-1]
            win_summary_tokens.append(f"{short_w}:{','.join(picked_hints)}")

        result["is_pure_distraction_skip"] = pure_dist
        result["q5_focus"] = q5_summary
        result["focus_timeline"] = focus_timeline
        result["q6_labeled_gaps"] = labeled_gaps
        result["window_intents"] = win_intents
        result["q7_stuck"] = " | ".join(win_summary_tokens)
        result["q8_fatigue"] = q8_var.get().strip()
        result["optional_memo"] = memo_var.get().strip()
        root.destroy()

    if allow_resume:
        ttk.Button(
            btn_row,
            text="↩️ 아직 안 끝났어요 (수집 계속하기)",
            command=on_resume_collecting,
        ).pack(side="left")

    save_btn = ttk.Button(
        btn_row, text="💾 회고 저장 & 수집 종료 (Enter)", command=on_save, state="disabled"
    )
    save_btn.pack(side="right")

    if allow_resume:
        root.protocol("WM_DELETE_WINDOW", on_resume_collecting)

    _sync_distraction_visibility()
    root.bind("<Return>", lambda _e: on_save())

    _bring_window_front(root, steal_focus=True)
    if parent is not None:
        parent.wait_window(root)
    else:
        root.mainloop()
    return result if result else None


def open_pre_survey_modal(
    parent: Any,
    default_minutes: float | None = 40.0,
    default_tag: str | None = None,
) -> dict[str, Any]:
    """데스크톱 앱 내부에서 모달 Toplevel로 행동 전 설문을 띄웁니다."""
    res = _gui_pre_dialog(default_minutes=default_minutes, default_tag=default_tag, parent=parent)
    return res if res else {"cancelled": True}


def open_post_survey_modal(
    parent: Any,
    summary_payload: dict[str, Any],
) -> dict[str, Any] | None:
    """데스크톱 앱 내부에서 모달 Toplevel로 행동 완료(확인·수정) 설문을 띄웁니다."""
    return _gui_post_dialog(summary_payload=summary_payload, parent=parent)


# =====================================================================
# 터미널 번호 선택 폴백 (--no-gui 또는 CLI 단독 실행 시)
# =====================================================================

def _pick_one_cli(title: str, options: list[str], default_idx: int = 0) -> str:
    print(f"\n{title}")
    for i, opt in enumerate(options, 1):
        mark = " (기본값)" if (i - 1) == default_idx else ""
        print(f"  [{i}] {opt}{mark}")
    try:
        raw = input(f"👉 번호 선택 (엔터 시 {default_idx + 1}번): ").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1]
    except (EOFError, KeyboardInterrupt):
        pass
    return options[default_idx]


def _pick_multi_cli(title: str, options: list[str], default_idx: int = 0) -> list[str]:
    print(f"\n{title} (쉼표로 복수 선택 가능, 예: 1,3)")
    for i, opt in enumerate(options, 1):
        mark = " (기본값)" if (i - 1) == default_idx else ""
        print(f"  [{i}] {opt}{mark}")
    try:
        raw = input(f"👉 번호 입력 (엔터 시 {default_idx + 1}번): ").strip()
        if raw:
            picked = []
            for part in raw.replace(" ", ",").split(","):
                if part.isdigit() and 1 <= int(part) <= len(options):
                    val = options[int(part) - 1]
                    if val not in picked:
                        picked.append(val)
            if picked:
                return picked
    except (EOFError, KeyboardInterrupt):
        pass
    return [options[default_idx]]


def run_pre_session_survey(
    default_minutes: float | None = None,
    default_tag: str | None = None,
    use_gui: bool = True,
) -> dict[str, Any]:
    if use_gui:
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            out_path = tf.name
        try:
            cmd = [sys.executable, os.path.abspath(__file__), "--mode", "pre", "--out", out_path]
            if default_minutes is not None:
                cmd += ["--minutes", str(default_minutes)]
            if default_tag:
                cmd += ["--tag", default_tag]
            subprocess.run(cmd, check=False)
            if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                with open(out_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data:
                    return data
        except Exception:
            pass
        finally:
            if os.path.exists(out_path):
                os.remove(out_path)

    print("\n📋 [시작 전 타이머 세팅 — 번호 선택]")
    if default_minutes is None:
        try:
            m_in = input("⏱️ 측정 시간(분, 1~360, 엔터 시 기본 40분): ").strip()
            minutes = max(1.0, min(360.0, float(m_in))) if m_in else 40.0
        except (ValueError, EOFError):
            minutes = 40.0
    else:
        minutes = float(default_minutes)

    q2 = _pick_multi_cli("🎯 어떤 작업을 할 예정인가요? (내 기록 구분용)", Q2_TASK_OPTIONS, 0)
    q4 = _pick_one_cli("🔋 현재 컨디션", Q4_PRE_COND_OPTIONS, 1)
    offline_opts = [OFFLINE_NONE_LABEL, OFFLINE_PARALLEL_LABEL]
    q3_one = _pick_one_cli("✍️ 오프라인 필기·작업 병행 여부", offline_opts, 0)
    return {
        "minutes": minutes,
        "q1_intent": derive_session_intent_from_tasks(q2),
        "q2_tasks": q2,
        "dev_view_planned_tasks": q2,
        "q3_offline": [q3_one],
        "q4_condition": q4,
        "custom_tag": default_tag or "",
    }


def run_post_session_survey(
    summary_payload: dict[str, Any],
    use_gui: bool = True,
) -> dict[str, Any]:
    if use_gui:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", encoding="utf-8", delete=False) as inf:
            json.dump(summary_payload, inf, ensure_ascii=False)
            in_path = inf.name
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as outf:
            out_path = outf.name
        try:
            cmd = [
                sys.executable,
                os.path.abspath(__file__),
                "--mode",
                "post",
                "--in",
                in_path,
                "--out",
                out_path,
            ]
            subprocess.run(cmd, check=False)
            if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                with open(out_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data:
                    return data
        except Exception:
            pass
        finally:
            for p in (in_path, out_path):
                if os.path.exists(p):
                    os.remove(p)

    print("\n📋 [종료 후 회고 설문 — 번호 선택]")
    is_dist_plan = bool(summary_payload.get("is_distraction_planned", False))
    pure_dist = False
    if is_dist_plan:
        d_choice = _pick_one_cli(
            "🍿 휴식·딴짓 세션 확인",
            [
                "🍿 계획대로 쉬기·딴짓만 했음 (집중도·무입력 생략)",
                "📚 중간에 공부·본업도 섞어서 했음",
            ],
            0,
        )
        pure_dist = d_choice.startswith("🍿")

    short_focus_opts = [sh for sh, _full, _sc in FOCUS_STAGE_CHOICES]
    if pure_dist:
        q5_summary = FOCUS_STAGE_CHOICES[4][1]
        focus_timeline: dict[str, Any] = {
            "mode": "pure_distraction_skip",
            "stages": [],
            "slots_20m": [],
            "avg_score_5pt": 1.0,
            "trajectory_str": "🍿 계획대로 쉬기·딴짓만 함",
        }
        labeled_gaps: list[dict[str, Any]] = []
    else:
        elapsed_min = float(summary_payload.get("elapsed_min", 0.0))
        slots = build_20m_focus_slots(
            elapsed_min=elapsed_min,
            recorded_checkins=summary_payload.get("recorded_checkins_20m", []),
            start_wall=str(summary_payload.get("start_wall", "")),
        )
        finalized = []
        for sl in slots:
            prev_sh = str(sl.get("selected_short") or "")
            def_i = short_focus_opts.index(prev_sh) if prev_sh in short_focus_opts else 1
            picked_sh = _pick_one_cli(f"1️⃣ [{sl['label']}] 집중도", short_focus_opts, def_i)
            c_sl = dict(sl)
            c_sl["initial_popup_short"] = prev_sh
            c_sl["final_short"] = picked_sh
            finalized.append(c_sl)
        q5_summary, focus_timeline = summarize_focus_slots_20m(finalized)

        labeled_gaps = []
        if not all(sl["final_short"] == "❌ 집중실패·비공부" for sl in finalized):
            for idx, g in enumerate(summary_payload.get("detected_gaps", [])[:3], 1):
                title = (
                    f"2️⃣-{idx} [{g.get('start_time')}~{g.get('end_time')} ({int(g.get('duration_sec', 0))}초) "
                    f"| 활성창: {g.get('active_app')}] 무엇을 했나요?"
                )
                ans = _pick_one_cli(title, Q6_GAP_LABEL_OPTIONS, 0)
                copied = dict(g)
                copied["selected_label"] = ans
                labeled_gaps.append(copied)

    win_intents: list[dict[str, Any]] = []
    win_summary_tokens: list[str] = []
    for idx, w_item in enumerate(summary_payload.get("ambiguous_windows", [])[:3], 1):
        opts_objs = w_item.get("options", [])
        lbl_list = [o["label"] for o in opts_objs]
        lbl_to_hint = {o["label"]: o["class_hint"] for o in opts_objs}
        picked_lbls = _pick_multi_cli(
            f"3️⃣-{idx} 다목적 창 [{w_item.get('display_name')}]에서 무엇을 했나요?",
            lbl_list,
            0,
        )
        picked_hints = [lbl_to_hint[l] for l in picked_lbls if l in lbl_to_hint]
        win_intents.append(
            {
                "target_key": w_item.get("target_key", ""),
                "category_id": w_item.get("category_id", ""),
                "display_name": w_item.get("display_name", ""),
                "representative_title": w_item.get("representative_title", ""),
                "dwell_sec": w_item.get("dwell_sec", 0.0),
                "selected_labels": picked_lbls,
                "mapped_class_hints": picked_hints,
            }
        )
        short_w = w_item.get("display_name", "").split(" ", 1)[-1]
        win_summary_tokens.append(f"{short_w}:{','.join(picked_hints)}")

    q8 = _pick_one_cli("4️⃣ 종료 시점 피로도", Q8_FATIGUE_OPTIONS, 1)
    print(f"\n💡 {MEMO_BEHAVIOR_EXAMPLE_TEXT}")
    try:
        memo = input("5️⃣ 기타 특이사항 (선택, 엔터 시 생략): ").strip()
    except (EOFError, KeyboardInterrupt):
        memo = ""
    return {
        "is_pure_distraction_skip": pure_dist,
        "q5_focus": q5_summary,
        "focus_timeline": focus_timeline,
        "q6_labeled_gaps": labeled_gaps,
        "window_intents": win_intents,
        "q7_stuck": " | ".join(win_summary_tokens),
        "q8_fatigue": q8,
        "optional_memo": memo,
    }


def _cli_entry() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["pre", "post"], required=True)
    parser.add_argument("--in", dest="in_path", default=None)
    parser.add_argument("--out", dest="out_path", required=True)
    parser.add_argument("--minutes", type=float, default=None)
    parser.add_argument("--tag", type=str, default=None)
    args = parser.parse_args()

    if args.mode == "pre":
        res = _gui_pre_dialog(args.minutes, args.tag)
    else:
        payload = {}
        if args.in_path and os.path.exists(args.in_path):
            with open(args.in_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        res = _gui_post_dialog(payload)

    if res is not None:
        with open(args.out_path, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False)


if __name__ == "__main__":
    _cli_entry()

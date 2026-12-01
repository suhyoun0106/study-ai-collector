"""
공부시간 측정 AI 앱 (v2) — 8대 보기 선택형 설문 팝업 UI (시작 전 4문항 + 종료 후 4문항)
메인 수집 프로세스에 GUI 스레드/Dock 아이콘 간섭을 주지 않도록 독립 서브프로세스로 실행되며,
GUI 사용이 불가능한 환경(--no-gui)에서는 터미널 번호 선택 메뉴로 자동 전환됩니다.
"""

from __future__ import annotations

import argparse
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
            "📚 웹툰·웹소설",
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

OFFLINE_PARALLEL_LABEL = "✍️ 종이책·노트·아이패드 병행"
OFFLINE_NONE_LABEL = "없음 (PC 단독)"

Q4_PRE_COND_OPTIONS = [
    "⚡ 맑음",
    "🙂 보통",
    "🥱 졸림·수면부족",
    "🤯 이미 지침·과부하",
]

# (단축 버튼명, 인덱스 요약 호환 문자열, 점수)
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
    ("15분", 15.0),
    ("30분", 30.0),
    ("50분", 50.0),
    ("1시간", 60.0),
]

_UI_STATE_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "raw", ".collector_ui_state.json")
)


def _load_sticky_offline_flag() -> bool:
    try:
        if os.path.isfile(_UI_STATE_PATH):
            with open(_UI_STATE_PATH, "r", encoding="utf-8") as f:
                return bool(json.load(f).get("offline_parallel", False))
    except Exception:
        pass
    return False


def _save_sticky_offline_flag(flag: bool) -> None:
    try:
        os.makedirs(os.path.dirname(_UI_STATE_PATH), exist_ok=True)
        with open(_UI_STATE_PATH, "w", encoding="utf-8") as f:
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
    body_msg = "화면에 뜬 보기 선택창에서 회고 항목을 클릭해 주세요."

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

    def _chime():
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
# 독립 서브프로세스 내부에서 실행되는 Tkinter GUI 창
# =====================================================================

def _bring_window_front(root) -> None:
    root.update_idletasks()
    w = root.winfo_reqwidth()
    h = root.winfo_reqheight()
    sw = root.winfo_screenwidth()
    sh = root.winfo_screenheight()
    x = max(20, (sw - w) // 2)
    y = max(40, (sh - h) // 3)
    root.geometry(f"+{x}+{y}")
    root.attributes("-topmost", True)
    root.lift()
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


def _gui_pre_dialog(
    default_minutes: float | None,
    default_tag: str | None,
    parent: Any = None,
) -> dict[str, Any] | None:
    import tkinter as tk
    from tkinter import ttk

    result: dict[str, Any] = {}
    if parent is not None:
        root = tk.Toplevel(parent)
        root.transient(parent)
        root.grab_set()
    else:
        root = tk.Tk()
    root.title("🎯 공부시간 AI 수집기 — 행동 전 설문")
    root.resizable(False, False)

    main = ttk.Frame(root, padding=18)
    main.pack(fill="both", expand=True)

    ttk.Label(
        main,
        text="🎯 지금 시작할 활동 체크 (행동 전 설문)",
        font=(_ui_font_family(), 15, "bold"),
    ).pack(anchor="w", pady=(0, 10))

    # 1) 측정 시간 선택 (기본 30분 선택, 직접입력 시 버튼 자동 해제 / 비우면 30분 복귀)
    dur_frame = ttk.LabelFrame(main, text="⏱️ 측정 시간", padding=10)
    dur_frame.pack(fill="x", pady=5)

    preset_val_strs = {str(val) for _lbl, val in DURATION_PRESETS}
    if default_minutes is None:
        init_preset = "30.0"
        init_custom = ""
    elif str(float(default_minutes)) in preset_val_strs:
        init_preset = str(float(default_minutes))
        init_custom = ""
    else:
        init_preset = ""
        init_custom = str(max(1, min(180, int(round(default_minutes)))))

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
    ttk.Label(row_d, text="분 (1~180)").pack(side="left", padx=(4, 0))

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
                dur_var.set("30.0")
        finally:
            _syncing_dur = False
        _refresh_submit_state()

    custom_dur_var.trace_add("write", _on_custom_dur_changed)

    # 2) 어떤 작업을 할 예정인가요? (15개 복수 선택 · 내 기록 구분용 · 기본 선택 없음)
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
            font=("Apple SD Gothic Neo", 11, "bold"),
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

    # 3) 시작 전 현재 컨디션 (필수 1클릭 · 기본 선택 없음)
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

    # 4) 하단 선택 체크박스(직전 설정 유지) + 안내 + 시작 버튼
    bottom_bar = ttk.Frame(main)
    bottom_bar.pack(fill="x", pady=(10, 2))

    offline_var = tk.BooleanVar(value=_load_sticky_offline_flag())
    ttk.Checkbutton(
        bottom_bar,
        text=f"{OFFLINE_PARALLEL_LABEL} (선택)",
        variable=offline_var,
    ).pack(side="left")

    status_lbl = ttk.Label(
        main,
        text="👉 예정 작업(1개+)과 현재 컨디션을 선택하면 시작 버튼이 활성화됩니다.",
        foreground="#B45309",
    )
    status_lbl.pack(anchor="w", pady=(6, 8))

    def _resolve_valid_minutes() -> float | None:
        custom_txt = custom_dur_var.get().strip()
        if custom_txt != "":
            if not custom_txt.isdigit():
                return None
            val = int(custom_txt)
            if 1 <= val <= 180:
                return float(val)
            return None
        sel = dur_var.get().strip()
        if sel in preset_val_strs:
            return float(sel)
        return None

    def _is_form_ready() -> tuple[bool, str]:
        mins = _resolve_valid_minutes()
        if mins is None:
            return False, "⚠️ 직접입력 시간은 1 ~ 180분 사이의 숫자로 입력해 주세요."
        picked_tasks = [name for name, v in q2_vars if v.get()]
        has_cond = bool(q4_var.get().strip())
        if not picked_tasks and not has_cond:
            return False, "👉 예정 작업(1개+)과 현재 컨디션을 선택하면 시작 버튼이 활성화됩니다."
        if not picked_tasks:
            return False, "👉 어떤 작업을 할 예정인지 최소 1개 선택해 주세요."
        if not has_cond:
            return False, "👉 현재 컨디션을 선택해 주세요."
        return True, f"✅ 준비 완료! ({int(mins)}분 · {', '.join(t.split(' ', 1)[-1] for t in picked_tasks)})"

    def on_cancel() -> None:
        result.clear()
        result["cancelled"] = True
        root.destroy()

    def on_submit() -> None:
        ready, _msg = _is_form_ready()
        if not ready:
            _refresh_submit_state()
            return
        minutes = _resolve_valid_minutes() or 30.0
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
    start_btn = ttk.Button(btn_row, text="🚀 타이머 시작 (Enter)", command=on_submit, state="disabled")
    start_btn.pack(side="right")

    def _refresh_submit_state() -> None:
        ready, msg = _is_form_ready()
        status_lbl.configure(text=msg, foreground="#059669" if ready else "#B45309")
        start_btn.configure(state="normal" if ready else "disabled")

    _refresh_submit_state()
    root.protocol("WM_DELETE_WINDOW", on_cancel)
    root.bind("<Return>", lambda _e: on_submit())

    _bring_window_front(root)
    if parent is not None:
        parent.wait_window(root)
    else:
        root.mainloop()
    return result if result else {"cancelled": True}


def _summarize_focus_stages(stage_short_vals: list[str]) -> tuple[str, dict[str, Any]]:
    short_to_info = {sh: (full, sc) for sh, full, sc in FOCUS_STAGE_CHOICES}
    valid = [s for s in stage_short_vals if s in short_to_info]
    if not valid:
        return (
            FOCUS_STAGE_CHOICES[4][1],
            {"mode": "empty", "stages": [], "trajectory_str": ""},
        )
    scores = [short_to_info[s][1] for s in valid]
    avg_sc = max(1, min(5, int(round(sum(scores) / len(scores)))))
    score_to_full = {sc: full for _sh, full, sc in FOCUS_STAGE_CHOICES}
    base_full = score_to_full[avg_sc]

    traj = " → ".join(valid)
    is_varied = len(set(valid)) > 1
    summary_str = f"{base_full} [{traj}]" if is_varied else base_full
    return (
        summary_str,
        {
            "mode": "staged_3part" if len(valid) == 3 else "single",
            "stages": valid,
            "avg_score_5pt": round(sum(scores) / len(scores), 2),
            "trajectory_str": traj,
        },
    )


def _gui_post_dialog(summary_payload: dict[str, Any], parent: Any = None) -> dict[str, Any] | None:
    import tkinter as tk
    from tkinter import ttk

    result: dict[str, Any] = {}
    if parent is not None:
        root = tk.Toplevel(parent)
        root.transient(parent)
        root.grab_set()
    else:
        root = tk.Tk()
    root.title("📝 공부시간 AI 수집기 — 행동 후 회고 설문")
    root.resizable(False, False)

    main = ttk.Frame(root, padding=18)
    main.pack(fill="both", expand=True)

    topic = summary_payload.get("topic_label", "세션")
    elapsed_min = float(summary_payload.get("elapsed_min", 0.0))
    rc = summary_payload.get("row_counts", {})
    gaps: list[dict[str, Any]] = summary_payload.get("detected_gaps", [])[:3]
    amb_windows: list[dict[str, Any]] = summary_payload.get("ambiguous_windows", [])[:3]
    is_distraction_planned = bool(summary_payload.get("is_distraction_planned", False))

    ttk.Label(
        main,
        text=f"🎯 활동 완료! [{topic} | {elapsed_min:.1f}분]",
        font=(_ui_font_family(), 15, "bold"),
    ).pack(anchor="w")
    ttk.Label(
        main,
        text=(
            f"수집된 로우데이터: 키보드 {rc.get('keyboard', 0):,}행 · "
            f"마우스 {rc.get('mouse', 0):,}행 · "
            f"창맥락 {rc.get('window', 0):,}행 · "
            f"시스템 {rc.get('telemetry', 0):,}행"
        ),
        foreground="#444444",
    ).pack(anchor="w", pady=(2, 8))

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

    # 동적 숨김/표시 대상 컨테이너 (집중도 + 무입력 구간)
    study_detail_container = ttk.Frame(main)

    # 1) 집중도 체크 + 초반/중반/종반 몰입 변화 (1클릭 일괄 적용 + 구간별 수정)
    f_focus = ttk.LabelFrame(
        study_detail_container,
        text="1️⃣ 얼마나 열심히 했나요? (위 버튼 1클릭 일괄 적용 · 변화가 있었다면 아래 구간만 수정)",
        padding=10,
    )
    f_focus.pack(fill="x", pady=4)

    if elapsed_min >= 12.0:
        t1 = max(1, int(round(elapsed_min / 3.0)))
        t2 = max(t1 + 1, int(round(2.0 * elapsed_min / 3.0)))
        t3 = max(t2 + 1, int(round(elapsed_min)))
        stage_labels = [
            f"초반 (0~{t1}분)",
            f"중반 ({t1}~{t2}분)",
            f"종반 ({t2}~{t3}분)",
        ]
    else:
        stage_labels = [f"전체 구간 (0~{max(1, int(round(elapsed_min)))}분)"]

    stage_vars: list[tk.StringVar] = [tk.StringVar(value="") for _ in stage_labels]

    bulk_row = ttk.Frame(f_focus)
    bulk_row.pack(fill="x", pady=(0, 6))
    ttk.Label(bulk_row, text="일괄 적용:", font=("Apple SD Gothic Neo", 11, "bold")).pack(
        side="left", padx=(0, 8)
    )

    def _apply_bulk_focus(short_val: str) -> None:
        for sv in stage_vars:
            sv.set(short_val)
        _refresh_save_state()

    for short_lbl, _full_lbl, _sc in FOCUS_STAGE_CHOICES:
        ttk.Button(
            bulk_row,
            text=short_lbl,
            command=lambda s=short_lbl: _apply_bulk_focus(s),
        ).pack(side="left", padx=(0, 6))

    for st_title, sv in zip(stage_labels, stage_vars):
        st_row = ttk.Frame(f_focus)
        st_row.pack(fill="x", pady=2)
        ttk.Label(
            st_row,
            text=st_title,
            width=15,
            font=("Apple SD Gothic Neo", 11, "bold"),
        ).pack(side="left")
        for short_lbl, _full_lbl, _sc in FOCUS_STAGE_CHOICES:
            ttk.Radiobutton(
                st_row,
                text=short_lbl,
                value=short_lbl,
                variable=sv,
                command=lambda: _refresh_save_state(),
            ).pack(side="left", padx=(0, 10))

    # 2) 무입력(1~5분, AI·빌드 대기 제외, 최신 최대 3개) 무엇을 했는가
    f_gaps = ttk.LabelFrame(
        study_detail_container,
        text="2️⃣ 무입력(1~5분) 구간에 무엇을 했나요? (AI·빌드 대기 제외, 최신 최대 3개)",
        padding=10,
    )
    f_gaps.pack(fill="x", pady=4)
    gap_vars: list[tuple[dict[str, Any], tk.StringVar]] = []

    if not gaps:
        ttk.Label(
            f_gaps,
            text="✨ 별도 확인이 필요한 1~5분 순수 무입력 구간이 없습니다.",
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
            ttk.Label(sub_f, text=header_str, font=("Apple SD Gothic Neo", 11, "bold")).pack(
                anchor="w"
            )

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

    # 3) 다목적·애매한 활성창 Top 3 무엇을 했는가 (해당 창 있을 때만 선택지 표시)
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
            ttk.Label(wf, text=w_hdr, font=("Apple SD Gothic Neo", 11, "bold")).pack(anchor="w")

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

    # 4) 종료 시점 피로도 (필수 1클릭 · 기본 선택 없음)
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

    # 5) 기타 특이사항 (행동양식 예시 안내 + 입력칸)
    f_memo = ttk.LabelFrame(
        always_container,
        text="5️⃣ 기타 특이사항 (선택 — 평소와 다른 행동양식이 있었다면 비슷하게 적어주세요)",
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

    status_lbl = ttk.Label(main, text="", foreground="#B45309")
    btn_row = ttk.Frame(main)

    def _is_all_non_study_selected() -> bool:
        vals = [sv.get() for sv in stage_vars]
        return bool(vals) and all(v == "❌ 집중실패·비공부" for v in vals)

    def _is_post_ready() -> tuple[bool, str]:
        pure_dist = dist_mode_var.get() == "pure_distraction"
        missing: list[str] = []

        if not pure_dist:
            if any(not sv.get().strip() for sv in stage_vars):
                missing.append("집중도")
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
        return True, "✅ 모든 항목이 확인되었습니다! [💾 회고 저장] 또는 Enter"

    def _refresh_save_state() -> None:
        ready, msg = _is_post_ready()
        status_lbl.configure(text=msg, foreground="#059669" if ready else "#B45309")
        save_btn.configure(state="normal" if ready else "disabled")

    def _sync_distraction_visibility() -> None:
        study_detail_container.pack_forget()
        always_container.pack_forget()
        status_lbl.pack_forget()
        btn_row.pack_forget()

        if dist_mode_var.get() != "pure_distraction":
            study_detail_container.pack(fill="x")
        always_container.pack(fill="x")
        status_lbl.pack(anchor="w", pady=(6, 6))
        btn_row.pack(fill="x", pady=(2, 0))
        root.geometry("")
        root.update_idletasks()
        _refresh_save_state()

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
                "avg_score_5pt": 1.0,
                "trajectory_str": "🍿 계획대로 쉬기·딴짓만 함",
            }
            labeled_gaps: list[dict[str, Any]] = []
        else:
            stage_vals = [sv.get() for sv in stage_vars]
            q5_summary, focus_timeline = _summarize_focus_stages(stage_vals)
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

    save_btn = ttk.Button(
        btn_row, text="💾 회고 저장 완료 (Enter)", command=on_save, state="disabled"
    )
    save_btn.pack(side="right")

    _sync_distraction_visibility()
    root.bind("<Return>", lambda _e: on_save())

    _bring_window_front(root)
    if parent is not None:
        parent.wait_window(root)
    else:
        root.mainloop()
    return result if result else None


def open_pre_survey_modal(
    parent: Any,
    default_minutes: float | None = 30.0,
    default_tag: str | None = None,
) -> dict[str, Any]:
    """데스크톱 앱 내부에서 서브프로세스 없이 모달 Toplevel로 행동 전 설문을 띄웁니다."""
    res = _gui_pre_dialog(default_minutes=default_minutes, default_tag=default_tag, parent=parent)
    return res if res else {"cancelled": True}


def open_post_survey_modal(
    parent: Any,
    summary_payload: dict[str, Any],
) -> dict[str, Any] | None:
    """데스크톱 앱 내부에서 서브프로세스 없이 모달 Toplevel로 행동 후 설문을 띄웁니다."""
    return _gui_post_dialog(summary_payload=summary_payload, parent=parent)


# =====================================================================
# 터미널 번호 선택 폴백 (--no-gui 또는 팝업 닫힘 시)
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


# =====================================================================
# 외부 호출용 API (독립 서브프로세스 GUI 실행 -> 실패 시 CLI 폴백)
# =====================================================================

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

    # CLI 번호 선택 폴백
    print("\n📋 [시작 전 타이머 세팅 — 번호 선택]")
    if default_minutes is None:
        try:
            m_in = input("⏱️ 측정 시간(분, 1~180, 엔터 시 기본 30분): ").strip()
            minutes = max(1.0, min(180.0, float(m_in))) if m_in else 30.0
        except (ValueError, EOFError):
            minutes = 30.0
    else:
        minutes = float(default_minutes)

    q2 = _pick_multi_cli("🎯 어떤 작업을 할 예정인가요? (내 기록 구분용)", Q2_TASK_OPTIONS, 0)
    q4 = _pick_one_cli("🔋 현재 컨디션", Q4_PRE_COND_OPTIONS, 1)
    offline_opts = [OFFLINE_NONE_LABEL, OFFLINE_PARALLEL_LABEL]
    q3_one = _pick_one_cli("✍️ 오프라인 필기 도구 병행 여부", offline_opts, 1 if _load_sticky_offline_flag() else 0)
    _save_sticky_offline_flag(q3_one == OFFLINE_PARALLEL_LABEL)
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

    # CLI 번호 선택 폴백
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
            "avg_score_5pt": 1.0,
            "trajectory_str": "🍿 계획대로 쉬기·딴짓만 함",
        }
        labeled_gaps: list[dict[str, Any]] = []
    else:
        elapsed_min = float(summary_payload.get("elapsed_min", 0.0))
        if elapsed_min >= 12.0:
            s1 = _pick_one_cli("1️⃣-초반 집중도", short_focus_opts, 1)
            s2 = _pick_one_cli("1️⃣-중반 집중도", short_focus_opts, short_focus_opts.index(s1))
            s3 = _pick_one_cli("1️⃣-종반 집중도", short_focus_opts, short_focus_opts.index(s2))
            stage_vals = [s1, s2, s3]
        else:
            s_all = _pick_one_cli("1️⃣ 전체 집중도", short_focus_opts, 1)
            stage_vals = [s_all]
        q5_summary, focus_timeline = _summarize_focus_stages(stage_vals)

        labeled_gaps = []
        if not all(v == "❌ 집중실패·비공부" for v in stage_vals):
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

"""
공부시간 측정 AI 앱 (v2) — 온디맨드 세션 수집 매니저 (상시 백그라운드 수집 제거 · 즉시 안전 저장 · 크래시 복구)

핵심 동작:
  1) 평소 대기 상태에서는 키보드·마우스·창·텔레메트리 수집이 완전히 꺼져 있습니다 (수집 0%).
  2) 사용자가 [🎯 데이터 수집 시작]을 눌러 행동 전 설문을 제출한 직후부터 [⏹️ 지금 활동 종료]까지만
     OS 표준 안전 경로(`sessions/raw_YYYYMMDD_HHMMSS_<별명>_<작업>/`)에 99컬럼 로우데이터를 실시간 기록합니다.
  3) 시작 즉시(0초) `0_session_meta.json`을 선발행하고 1초마다 CSV 플러시, 10초마다 메타 체크포인트를 남겨
     사용자가 실수로 앱을 강제 종료하거나 배터리가 방전되어도 데이터가 유실되지 않으며 재실행 시 자동 복구됩니다.
  4) 수집 중 20분마다 과거 20분 집중도 체크 신호를 발생시키고, 선택값을 즉시 `5_survey_hints.jsonl`에 fsync 저장합니다.
  5) 클라우드 자동 전송 및 로컬 원본 자동 삭제를 일절 수행하지 않으며, 로컬 세션 조회·부분 시간대 삭제·전체 삭제를 지원합니다.
"""

from __future__ import annotations

import atexit
import csv
from datetime import datetime
import json
import os
import platform
import shutil
import signal
import stat
import subprocess
import threading
import time
import uuid
from typing import Any, Callable

from post_session_extractor import extract_ambiguous_windows, extract_survey_idle_gaps
from schema_v2 import (
    KEYBOARD_COLUMNS,
    MOUSE_COLUMNS,
    SYSTEM_TELEMETRY_COLUMNS,
    WINDOW_CONTEXT_COLUMNS,
    MultiStreamBatchWriter,
    _set_file_readonly,
    _set_file_writable,
    atomic_write_json,
    build_safe_session_id,
    sanitize_folder_tag,
    save_session_meta_and_index,
)
from session_survey_ui import FOCUS_CHECKIN_INTERVAL_MIN, build_20m_focus_slots

IS_MAC = platform.system() == "Darwin"
IS_WIN = platform.system() == "Windows"

FOCUS_CHECKIN_INTERVAL_SEC = float(FOCUS_CHECKIN_INTERVAL_MIN) * 60.0  # 20분 (1200초)
MAX_SINGLE_SESSION_PART_SEC = 6.0 * 3600.0  # 6시간 초과 연속 구동 시에만 업로드 한도(35MB) 보호용 파트 분할
META_CHECKPOINT_INTERVAL_SEC = 10.0
WINDOW_POLL_SEC = 0.25
TELEMETRY_POLL_SEC = 2.5


def _now_mono_sec() -> float:
    return time.perf_counter() if IS_WIN else time.monotonic()


def _now_mono_ns() -> int:
    return time.perf_counter_ns() if IS_WIN else time.monotonic_ns()


def get_default_app_storage_dir() -> str:
    """
    설치형 앱(.app / .exe) 실행 시 클라우드 동기화(OneDrive/iCloud) 충돌과 실수 삭제가 없고
    읽기/쓰기 권한이 항상 보장되는 OS 표준 사용자 데이터 경로를 반환합니다.
      - macOS  : ~/Library/Application Support/StudyAILogger
      - Windows: %LOCALAPPDATA%\\StudyAILogger
    """
    if IS_MAC:
        base = os.path.expanduser("~/Library/Application Support/StudyAILogger")
    elif IS_WIN:
        local_app = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
        base = os.path.join(local_app, "StudyAILogger")
    else:
        base = os.path.expanduser("~/.study_ai_logger")
    os.makedirs(base, exist_ok=True)
    return base


def _safe_rmtree_dir(target_dir: str) -> None:
    if not os.path.exists(target_dir):
        return

    def _onerror(func: Any, path: str, _exc_info: Any) -> None:
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            func(path)
        except Exception:
            pass

    for root, dirs, files in os.walk(target_dir):
        for d in dirs:
            try:
                os.chmod(os.path.join(root, d), 0o700)
            except OSError:
                pass
        for fn in files:
            try:
                os.chmod(os.path.join(root, fn), 0o600)
            except OSError:
                pass
    shutil.rmtree(target_dir, onerror=_onerror)


def get_cross_platform_hw_meta() -> tuple[str, str, float]:
    """(os_platform_str, cpu_chip_model, ram_total_gb) 반환."""
    chip = platform.processor() or platform.machine() or "UnknownCPU"
    ram_gb = 8.0
    if IS_MAC:
        os_str = f"macOS-{platform.mac_ver()[0]}-{platform.machine()}"
        try:
            out = subprocess.check_output(
                ["/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string", "hw.memsize"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
            ).splitlines()
            if len(out) >= 1 and out[0].strip():
                chip = out[0].strip()
            if len(out) >= 2 and out[1].strip().isdigit():
                ram_gb = round(int(out[1].strip()) / (1024**3), 1)
        except Exception:
            pass
    elif IS_WIN:
        os_str = f"Windows-{platform.release()}-{platform.version()}-{platform.machine()}"
        try:
            import ctypes
            from win_context_telemetry import MEMORYSTATUSEX

            ms = MEMORYSTATUSEX()
            ms.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                ram_gb = round(int(ms.ullTotalPhys) / (1024**3), 1)
        except Exception:
            pass
    else:
        os_str = f"{platform.system()}-{platform.release()}-{platform.machine()}"
    return (os_str, chip, ram_gb)


def check_macos_permissions() -> dict[str, bool]:
    """macOS 입력 모니터링 및 손쉬운 사용(Accessibility) 허용 상태를 비차단 조회합니다."""
    if not IS_MAC:
        return {"input_monitoring": True, "accessibility": True}
    res = {"input_monitoring": True, "accessibility": True}
    try:
        import ctypes

        cg = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        if hasattr(cg, "CGPreflightListenEventAccess"):
            cg.CGPreflightListenEventAccess.argtypes = []
            cg.CGPreflightListenEventAccess.restype = ctypes.c_bool
            res["input_monitoring"] = bool(cg.CGPreflightListenEventAccess())
        if hasattr(cg, "AXIsProcessTrusted"):
            cg.AXIsProcessTrusted.argtypes = []
            cg.AXIsProcessTrusted.restype = ctypes.c_bool
            res["accessibility"] = bool(cg.AXIsProcessTrusted())
    except Exception:
        pass
    return res


def open_macos_permission_settings(pane: str = "input") -> None:
    """macOS 시스템 설정의 개인정보 보호 권한 창을 바로 엽니다."""
    if not IS_MAC:
        return
    url = (
        "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent"
        if pane == "input"
        else "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
    )
    try:
        subprocess.Popen(["/usr/bin/open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


class _CrossPlatformGapTracker:
    """활성 수집 구간 중 발생하는 30초+ 무입력 구간 및 북마크를 추적합니다."""

    def __init__(self, start_mono: float, start_ns: int):
        self._lock = threading.Lock()
        self.last_input_mono = start_mono
        self.last_input_ns = start_ns
        self.last_input_wall = datetime.now().strftime("%H:%M:%S")
        self.curr_app = "Unknown"
        self.curr_title = ""
        self.idle_gaps: list[dict[str, Any]] = []
        self.bookmarks: list[dict[str, Any]] = []

    def reset_anchor(self, now_mono: float, now_ns: int) -> None:
        with self._lock:
            self.last_input_mono = now_mono
            self.last_input_ns = now_ns
            self.last_input_wall = datetime.now().strftime("%H:%M:%S")

    def update_active_window(self, app_name: str, title: str) -> None:
        with self._lock:
            self.curr_app = app_name
            self.curr_title = title

    def mark_human_input(self, now_mono: float, now_ns: int) -> None:
        now_wall = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            gap_sec = now_mono - self.last_input_mono
            if gap_sec >= 30.0:
                self.idle_gaps.append(
                    {
                        "trigger_type": "idle_gap",
                        "start_time": self.last_input_wall,
                        "end_time": now_wall,
                        "start_mono_ns": self.last_input_ns,
                        "end_mono_ns": now_ns,
                        "duration_sec": round(gap_sec, 1),
                        "active_app": self.curr_app,
                        "window_title": self.curr_title,
                    }
                )
                if len(self.idle_gaps) > 200:
                    self.idle_gaps = self.idle_gaps[-200:]
            self.last_input_mono = now_mono
            self.last_input_ns = now_ns
            self.last_input_wall = now_wall

    def add_live_bookmark(self, now_ns: int) -> None:
        now_wall = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self.bookmarks.append(
                {
                    "trigger_type": "live_bookmark",
                    "start_time": now_wall,
                    "end_time": now_wall,
                    "start_mono_ns": now_ns,
                    "end_mono_ns": now_ns,
                    "duration_sec": 0.0,
                    "active_app": self.curr_app,
                    "window_title": self.curr_title,
                }
            )
            if len(self.bookmarks) > 200:
                self.bookmarks = self.bookmarks[-200:]
        try:
            if IS_WIN:
                import winsound

                winsound.MessageBeep(winsound.MB_OK)
            elif IS_MAC and os.path.exists("/System/Library/Sounds/Tink.aiff"):
                subprocess.Popen(
                    ["/usr/bin/afplay", "/System/Library/Sounds/Tink.aiff"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        except Exception:
            pass

    def snapshot_since(
        self, start_mono_ns: int, now_mono: float, now_ns: int
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        self.mark_human_input(now_mono, now_ns)
        with self._lock:
            gaps = [dict(g) for g in self.idle_gaps if int(g.get("end_mono_ns") or 0) >= start_mono_ns]
            bms = [dict(b) for b in self.bookmarks if int(b.get("start_mono_ns") or 0) >= start_mono_ns]
        return gaps, bms


def _detect_window_trigger(prev: dict[str, Any] | None, curr: dict[str, Any]) -> str | None:
    if prev is None:
        return "initial_snapshot"
    if curr["app_id"] != prev["app_id"] or curr["pid"] != prev["pid"]:
        return "app_switch"
    if curr["active_window_id"] != prev["active_window_id"]:
        return "win_switch"
    if curr["virtual_desktop_id"] != prev["virtual_desktop_id"]:
        return "space_switch"
    if curr["sanitized_title"] != prev["sanitized_title"] or curr["url_domain"] != prev["url_domain"]:
        return "title_change"
    if curr["win_w"] != prev["win_w"] or curr["win_h"] != prev["win_h"]:
        return "win_resize"
    if curr["win_x"] != prev["win_x"] or curr["win_y"] != prev["win_y"]:
        return "win_move"
    if (
        curr["focused_ui_role"] != prev["focused_ui_role"]
        or curr["focused_ui_subrole"] != prev["focused_ui_subrole"]
        or curr["is_doc_edited"] != prev["is_doc_edited"]
        or curr["is_os_launcher_open"] != prev["is_os_launcher_open"]
    ):
        return "ui_focus_change"
    if (
        abs(curr["ui_scrollbar_pos_pct"] - prev["ui_scrollbar_pos_pct"]) >= 0.02
        or curr["selected_text_char_len"] != prev["selected_text_char_len"]
    ):
        return "ui_progress_change"
    if curr["onscreen_zstack_json"] != prev["onscreen_zstack_json"]:
        return "zstack_change"
    return None


def _ctx_dict_to_row(ts_ns: int, ep_ms: int, trigger: str, c: dict[str, Any]) -> list[Any]:
    return [
        ts_ns,
        ep_ms,
        trigger,
        c["pid"],
        c["app_id"],
        c["app_name"],
        c["active_window_id"],
        c["win_x"],
        c["win_y"],
        c["win_w"],
        c["win_h"],
        c["is_fullscreen"],
        c["is_minimized"],
        c["has_modal_sheet"],
        c["is_elevated_window"],
        c["virtual_desktop_id"],
        c["is_os_launcher_open"],
        c["sanitized_title"],
        c["doc_ext"],
        c["is_doc_edited"],
        c["focused_ui_role"],
        c["focused_ui_subrole"],
        c["ui_scrollbar_pos_pct"],
        c["selected_text_char_len"],
        c["caret_char_offset"],
        c["url_domain"],
        c["url_path_depth1"],
        c["is_incognito"],
        c["displays_json"],
        c["onscreen_zstack_json"],
    ]


class BackgroundChunkManager:
    """
    [개편] 상시 백그라운드 수집을 제거하고,
    오직 `[🎯 데이터 수집 시작] ~ [⏹️ 지금 활동 종료]` 구간에서만 세션을 수집·즉시 저장·복구합니다.
    (기존 import 호환을 위해 클래스명 유지)
    """

    def __init__(
        self,
        storage_dir: str | None = None,
        subject_nickname: str = "익명참여자",
        participant_code: str = "",
        chunk_seconds: float = MAX_SINGLE_SESSION_PART_SEC,
        on_chunk_ready_cb: Callable[[str], None] | None = None,
        on_survey_timer_due_cb: Callable[[dict[str, Any]], None] | None = None,
        on_focus_checkin_20m_due_cb: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.storage_dir = storage_dir or get_default_app_storage_dir()
        self.sessions_root = os.path.join(self.storage_dir, "sessions")
        self.legacy_chunks_root = os.path.join(self.storage_dir, "chunks")
        self.chunks_root = self.sessions_root
        os.makedirs(self.sessions_root, exist_ok=True)

        self.subject_nickname = sanitize_folder_tag(subject_nickname, max_chars=32)
        self.participant_code = participant_code.strip()
        self.max_part_seconds = max(600.0, float(chunk_seconds) if chunk_seconds >= 3600.0 else MAX_SINGLE_SESSION_PART_SEC)
        self.on_chunk_ready_cb = on_chunk_ready_cb
        self.on_survey_timer_due_cb = on_survey_timer_due_cb
        self.on_focus_checkin_20m_due_cb = on_focus_checkin_20m_due_cb

        self.self_pid = os.getpid()
        self._os_str, self._chip_model, self._ram_gb = get_cross_platform_hw_meta()

        self._lock = threading.RLock()
        self._running = False
        self._paused = False
        self._pause_until_mono: float | None = None
        self._survey_ui_open = False
        self._survey_ui_open_ns: int | None = None

        self._writer: MultiStreamBatchWriter | None = None
        self._ctx_engine: Any = None
        self._input_engine: Any = None
        self._gap_tracker: _CrossPlatformGapTracker | None = None
        self._loop_thread: threading.Thread | None = None

        # 현재 열린 세션 폴더 상태
        self._chunk_start_mono = 0.0
        self._chunk_start_ns = 0
        self._chunk_start_epoch_ms = 0
        self._chunk_start_dt: datetime = datetime.now()
        self._last_meta_checkpoint_mono = 0.0
        self._chunk_ui_spans: list[dict[str, int]] = []
        self._chunk_pause_spans: list[dict[str, int]] = []
        self._pause_started_ns: int | None = None

        # 현재 진행 중인 활동 세션(설문 + 20분 체크인) 상태
        self._active_hint: dict[str, Any] | None = None
        self._active_elapsed_sec = 0.0
        self._next_checkin_slot_idx = 0
        self._recorded_checkins_20m: list[dict[str, Any]] = []
        self._survey_due_fired = False
        self._session_part_idx = 1

        # 통계 표시용
        self.total_collected_sec = 0.0
        self.total_labeled_survey_sec = 0.0
        self.completed_chunks_count = 0
        self.completed_surveys_count = 0
        self.current_front_app = "수집 대기 중 (꺼짐)"

        self._chunk_tag_prefix = "session"
        self._count_toward_total = True
        self._setup_checklist: dict[str, bool] = {}
        self._initial_profile_10q: dict[str, Any] = {}

        # 이전 강제 종료 / 정전 시 미마감 세션 자동 복구
        self.recovered_count_on_boot = self.recover_unfinished_sessions()

        # 프로세스 비정상 종료 시그널/atexit 안전 저장 훅 등록
        atexit.register(self._emergency_shutdown_save)
        self._install_signal_hooks()

    def _install_signal_hooks(self) -> None:
        for sig_name in ("SIGTERM", "SIGINT"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                prev_handler = signal.getsignal(sig)

                def _handler(signum: int, frame: Any, _prev: Any = prev_handler) -> None:
                    self._emergency_shutdown_save()
                    if callable(_prev) and _prev not in (signal.SIG_IGN, signal.SIG_DFL):
                        _prev(signum, frame)
                    else:
                        raise SystemExit(0)

                signal.signal(sig, _handler)
            except Exception:
                pass

    def _emergency_shutdown_save(self) -> None:
        """앱이 예기치 않게 종료될 때 현재 수집 중이던 버퍼와 메타데이터를 즉시 안전 마감합니다."""
        try:
            if self._running:
                self.stop_active_session_immediately(ended_by="unexpected_app_exit")
        except Exception:
            pass

    # -----------------------------------------------------------------
    # 자가 오염 방지 필터 & 일시정지 제어
    # -----------------------------------------------------------------

    def _should_skip_pid(self, target_pid: int) -> bool:
        if self._survey_ui_open:
            return True
        if target_pid and int(target_pid) == self.self_pid:
            return True
        return False

    def set_survey_ui_open(self, is_open: bool) -> None:
        now_ns = _now_mono_ns()
        with self._lock:
            if is_open and not self._survey_ui_open:
                self._survey_ui_open = True
                self._survey_ui_open_ns = now_ns
            elif not is_open and self._survey_ui_open:
                self._survey_ui_open = False
                if self._survey_ui_open_ns is not None and self._running:
                    self._chunk_ui_spans.append(
                        {"start_ns": self._survey_ui_open_ns, "end_ns": now_ns}
                    )
                self._survey_ui_open_ns = None
                if self._gap_tracker is not None:
                    self._gap_tracker.reset_anchor(_now_mono_sec(), now_ns)

    def pause(self, minutes: float = 30.0) -> None:
        now_m = _now_mono_sec()
        now_ns = _now_mono_ns()
        with self._lock:
            if not self._running:
                return
            self._paused = True
            self._pause_until_mono = (now_m + minutes * 60.0) if minutes > 0 else None
            if self._pause_started_ns is None:
                self._pause_started_ns = now_ns
            if self._input_engine is not None:
                self._input_engine.set_paused(True)

    def resume(self) -> None:
        now_m = _now_mono_sec()
        now_ns = _now_mono_ns()
        with self._lock:
            if not self._paused:
                return
            self._paused = False
            self._pause_until_mono = None
            if self._pause_started_ns is not None:
                self._chunk_pause_spans.append(
                    {"start_ns": self._pause_started_ns, "end_ns": now_ns}
                )
                self._pause_started_ns = None
            if self._gap_tracker is not None:
                self._gap_tracker.reset_anchor(now_m, now_ns)
            if self._input_engine is not None:
                self._input_engine.set_paused(False)

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_paused(self) -> bool:
        return self._paused

    def pause_remaining_sec(self) -> float:
        with self._lock:
            if not self._paused or self._pause_until_mono is None:
                return 0.0
            return max(0.0, self._pause_until_mono - _now_mono_sec())

    def update_profile(self, subject_nickname: str, participant_code: str) -> None:
        with self._lock:
            if subject_nickname.strip():
                self.subject_nickname = sanitize_folder_tag(subject_nickname, max_chars=32)
            self.participant_code = participant_code.strip()

    def refresh_ui_on_main_thread(self) -> None:
        if self._ctx_engine is not None and self._running and not self._paused:
            try:
                self._ctx_engine.refresh_main_thread_ui_state(_now_mono_sec())
            except Exception:
                pass

    def set_setup_checklist(self, checklist: dict[str, bool]) -> None:
        with self._lock:
            self._setup_checklist = dict(checklist)

    def set_initial_profile_10q(self, profile: dict[str, Any]) -> None:
        with self._lock:
            self._initial_profile_10q = dict(profile)

    def get_live_row_counts(self) -> dict[str, int]:
        with self._lock:
            w = self._writer
            if w is None:
                return {"keyboard": 0, "mouse": 0, "window": 0, "telemetry": 0}
            return {
                "keyboard": int(w.counts.get("keyboard", 0)) + len(w.queues.get("keyboard", ())),
                "mouse": int(w.counts.get("mouse", 0)) + len(w.queues.get("mouse", ())),
                "window": int(w.counts.get("window", 0)) + len(w.queues.get("window", ())),
                "telemetry": int(w.counts.get("telemetry", 0)) + len(w.queues.get("telemetry", ())),
            }

    # -----------------------------------------------------------------
    # 1) 온디맨드 활동 세션 시작 (행동 전 설문 제출 직후에만 호출) & 5분 연결 테스트
    # -----------------------------------------------------------------

    def start_active_session(self, pre_ans: dict[str, Any]) -> dict[str, Any]:
        """
        사용자가 [🎯 데이터 수집 시작] -> 행동 전 설문을 제출했을 때 호출됩니다.
        즉시 새 세션 폴더를 열고 0초 메타파일을 선발행한 뒤 센서 캡처를 가동합니다.
        """
        if self._running:
            self.stop_active_session_immediately(ended_by="restart_new_session")

        now_m = _now_mono_sec()
        now_ns = _now_mono_ns()
        ep_ms = int(time.time() * 1000)

        minutes = float(pre_ans.get("minutes", 40.0))
        target_sec = minutes * 60.0 if minutes > 0 else 0.0
        tasks = pre_ans.get("q2_tasks", [])
        topic_short = "_".join(sanitize_folder_tag(t.split(" ", 1)[-1], max_chars=10) for t in tasks[:2]) or "활동"
        topic_display = ", ".join(t.split(" ", 1)[-1] for t in tasks[:2]) or "활동"

        with self._lock:
            self._running = True
            self._paused = False
            self._pause_until_mono = None
            self._pause_started_ns = None
            self._chunk_tag_prefix = f"{self.subject_nickname}_{topic_short}"
            self._count_toward_total = True
            self._setup_checklist = {}
            self._session_part_idx = 1

            self._active_elapsed_sec = 0.0
            self._next_checkin_slot_idx = 0
            self._recorded_checkins_20m = []
            self._survey_due_fired = False

            hint_id = f"session_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
            self._active_hint = {
                "hint_id": hint_id,
                "topic_label": topic_display,
                "start_mono": now_m,
                "start_mono_ns": now_ns,
                "start_epoch_ms": ep_ms,
                "start_wall": datetime.now().strftime("%H:%M:%S"),
                "target_sec": target_sec,
                "pre_ans": dict(pre_ans),
                "involved_chunks": [],
            }

            self._gap_tracker = _CrossPlatformGapTracker(now_m, now_ns)
            self._start_os_capture_locked(folder_tag=self._chunk_tag_prefix)

            curr_dir = self._writer.session_dir if self._writer else ""
            if curr_dir:
                self._active_hint["involved_chunks"].append(curr_dir)
                self._append_hint_jsonl_locked(
                    curr_dir,
                    {
                        "event": "pre_survey_started",
                        "hint_id": hint_id,
                        "start_wall": self._active_hint["start_wall"],
                        "start_epoch_ms": ep_ms,
                        "start_mono_ns": now_ns,
                        "target_sec": target_sec,
                        "pre_survey": dict(pre_ans),
                    },
                )
                self._write_live_checkpoint_meta_locked()

            return dict(self._active_hint)

    # 기존 호출부 호환 별칭
    def start_survey_hint(self, pre_ans: dict[str, Any]) -> dict[str, Any]:
        return self.start_active_session(pre_ans)

    def start(self, chunk_tag_prefix: str = "setup_test", count_toward_total: bool = False) -> None:
        """온보딩 5분 연결 테스트 전용 수집 시작."""
        if self._running:
            self.stop_active_session_immediately(ended_by="restart_setup_test")
        with self._lock:
            self._running = True
            self._paused = False
            self._pause_until_mono = None
            self._pause_started_ns = None
            self._active_hint = None
            self._active_elapsed_sec = 0.0
            self._next_checkin_slot_idx = 0
            self._recorded_checkins_20m = []
            self._survey_due_fired = False
            self._session_part_idx = 1
            self._chunk_tag_prefix = sanitize_folder_tag(chunk_tag_prefix, max_chars=16) or "setup_test"
            self._count_toward_total = bool(count_toward_total)

            now_m = _now_mono_sec()
            now_ns = _now_mono_ns()
            self._gap_tracker = _CrossPlatformGapTracker(now_m, now_ns)
            tag = f"{self._chunk_tag_prefix}_{self.subject_nickname}"
            self._start_os_capture_locked(folder_tag=tag)
            self._write_live_checkpoint_meta_locked()

    def _start_os_capture_locked(self, folder_tag: str) -> None:
        if IS_MAC:
            from mac_context_telemetry import MacNativeContextAndTelemetry
            from raw_activity_logger_V2 import RawInputCaptureEngine

            self._ctx_engine = MacNativeContextAndTelemetry(workspace_dir=self.storage_dir)
            self._open_new_session_folder_locked(folder_tag=folder_tag, initial=True)
            assert self._writer is not None
            eng = RawInputCaptureEngine(self._writer, self._ctx_engine, self._gap_tracker)
            eng.set_should_skip_cb(self._should_skip_pid)
            self._input_engine = eng
        elif IS_WIN:
            from win_context_telemetry import WinNativeContextAndTelemetry
            from win_input_engine import WinRawInputCaptureEngine

            self._ctx_engine = WinNativeContextAndTelemetry(workspace_dir=self.storage_dir)
            self._open_new_session_folder_locked(folder_tag=folder_tag, initial=True)
            eng_w = WinRawInputCaptureEngine(
                writer_getter=lambda: self._writer,
                ctx_engine=self._ctx_engine,
                gap_tracker=self._gap_tracker,
                should_skip_cb=self._should_skip_pid,
            )
            self._input_engine = eng_w
        else:
            raise RuntimeError(f"지원하지 않는 운영체제입니다: {platform.system()}")

        self._input_engine.start()
        self._loop_thread = threading.Thread(target=self._session_loop, daemon=True)
        self._loop_thread.start()

    def _open_new_session_folder_locked(self, folder_tag: str, initial: bool = True) -> str:
        now_dt = datetime.now()
        stamp = now_dt.strftime("%Y%m%d_%H%M%S")
        suffix = f"_part{self._session_part_idx}" if self._session_part_idx > 1 else ""
        session_id = build_safe_session_id(stamp, f"{folder_tag}{suffix}")
        session_dir = os.path.join(self.sessions_root, session_id)

        new_writer = MultiStreamBatchWriter(session_dir=session_dir, flush_interval_sec=1.0)
        new_writer.start()

        self._writer = new_writer
        self._chunk_start_mono = _now_mono_sec()
        self._chunk_start_ns = _now_mono_ns()
        self._chunk_start_epoch_ms = int(time.time() * 1000)
        self._chunk_start_dt = now_dt
        self._last_meta_checkpoint_mono = self._chunk_start_mono
        self._chunk_ui_spans = []
        self._chunk_pause_spans = []

        if self._input_engine is not None and hasattr(self._input_engine, "set_writer"):
            self._input_engine.set_writer(new_writer)

        if self._ctx_engine is not None and not self._paused:
            try:
                c = self._ctx_engine.capture_window_context()
                new_writer.push_window(
                    _ctx_dict_to_row(self._chunk_start_ns, self._chunk_start_epoch_ms, "initial_snapshot", c)
                )
                new_writer.push_telemetry(self._ctx_engine.capture_system_telemetry(c))
                new_writer.flush_all()
            except Exception:
                pass

        return session_dir

    # -----------------------------------------------------------------
    # 2) 20분 주기 집중도 기록 & 완료 설문 마감 · 정지
    # -----------------------------------------------------------------

    def _append_hint_jsonl_locked(self, session_dir: str, payload: dict[str, Any]) -> None:
        if not session_dir or not os.path.isdir(session_dir):
            return
        jpath = os.path.join(session_dir, "5_survey_hints.jsonl")
        _set_file_writable(jpath)
        try:
            with open(jpath, "a", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
        except Exception:
            pass

    def record_20m_focus_checkin(self, slot_info: dict[str, Any], selected_short: str) -> None:
        """20분 팝업에서 사용자가 클릭한 집중도를 즉시 파일에 fsync 기록합니다."""
        with self._lock:
            rec = dict(slot_info)
            rec["selected_short"] = str(selected_short or "").strip()
            rec["recorded_at_wall"] = datetime.now().strftime("%H:%M:%S")
            rec["recorded_epoch_ms"] = int(time.time() * 1000)

            slot_idx = int(rec.get("slot_idx", len(self._recorded_checkins_20m)))
            replaced = False
            for i, existing in enumerate(self._recorded_checkins_20m):
                if int(existing.get("slot_idx", -1)) == slot_idx:
                    self._recorded_checkins_20m[i] = rec
                    replaced = True
                    break
            if not replaced:
                self._recorded_checkins_20m.append(rec)

            curr_dir = self._writer.session_dir if self._writer else ""
            if curr_dir:
                self._append_hint_jsonl_locked(
                    curr_dir,
                    {
                        "event": "focus_checkin_20m",
                        "hint_id": self._active_hint["hint_id"] if self._active_hint else "",
                        **rec,
                    },
                )
                self._write_live_checkpoint_meta_locked()

    def has_active_survey_hint(self) -> bool:
        with self._lock:
            return self._running and self._active_hint is not None

    def get_active_hint_status(self) -> dict[str, Any] | None:
        with self._lock:
            if not self._running or self._active_hint is None:
                return None
            elapsed = self._active_elapsed_sec
            target = float(self._active_hint["target_sec"])
            rem = max(0.0, target - elapsed) if target > 0 else None
            next_20m_target = (self._next_checkin_slot_idx + 1) * FOCUS_CHECKIN_INTERVAL_SEC
            until_next_20m = max(0.0, next_20m_target - elapsed)
            return {
                "hint_id": self._active_hint["hint_id"],
                "topic_label": self._active_hint["topic_label"],
                "elapsed_sec": elapsed,
                "remaining_sec": rem,
                "target_sec": target,
                "until_next_20m_sec": until_next_20m,
                "checkins_done_cnt": sum(1 for c in self._recorded_checkins_20m if c.get("selected_short")),
                "due_fired": self._survey_due_fired,
            }

    def prepare_post_survey_payload(self, allow_resume: bool = True) -> dict[str, Any] | None:
        """행동 완료 설문 오픈 직전, 버퍼를 디스크에 플러시하고 20분 집중도 슬롯·무입력·다목적 창을 준비합니다."""
        with self._lock:
            if not self._running or self._active_hint is None:
                return None
            if self._writer is not None:
                self._writer.flush_all()
            hint = dict(self._active_hint)
            chunk_dirs = [d for d in hint.get("involved_chunks", []) if os.path.isdir(d)]
            now_m = _now_mono_sec()
            now_ns = _now_mono_ns()
            dur_sec = max(1.0, self._active_elapsed_sec)
            elapsed_min = round(dur_sec / 60.0, 1)
            raw_gaps, raw_bms = (
                self._gap_tracker.snapshot_since(int(hint["start_mono_ns"]), now_m, now_ns)
                if self._gap_tracker
                else ([], [])
            )
            counts = dict(self._writer.counts) if self._writer else {}
            checkins_copy = [dict(c) for c in self._recorded_checkins_20m]

        primary_dir = chunk_dirs[-1] if chunk_dirs else self.sessions_root
        detected_gaps = extract_survey_idle_gaps(
            session_dir=primary_dir,
            raw_idle_gaps=raw_gaps,
            bookmarks=raw_bms,
            max_items=3,
            chunk_dirs=chunk_dirs,
            start_mono_ns=int(hint["start_mono_ns"]),
        )
        ambiguous_windows = extract_ambiguous_windows(
            session_dir=primary_dir,
            end_mono_ns=now_ns,
            session_duration_sec=dur_sec,
            max_items=3,
            chunk_dirs=chunk_dirs,
            start_mono_ns=int(hint["start_mono_ns"]),
        )
        pre_ans = hint["pre_ans"]
        is_dist_planned = "딴짓" in str(pre_ans.get("q1_intent", ""))

        focus_slots_20m = build_20m_focus_slots(
            elapsed_min=elapsed_min,
            recorded_checkins=checkins_copy,
            start_wall=str(hint.get("start_wall", "")),
            start_mono_ns=int(hint.get("start_mono_ns", 0)),
            end_mono_ns=now_ns,
        )

        return {
            "hint_id": hint["hint_id"],
            "topic_label": hint["topic_label"],
            "start_wall": hint.get("start_wall", ""),
            "start_mono_ns": int(hint.get("start_mono_ns", 0)),
            "elapsed_min": elapsed_min,
            "row_counts": counts,
            "detected_gaps": detected_gaps,
            "ambiguous_windows": ambiguous_windows,
            "is_distraction_planned": is_dist_planned,
            "recorded_checkins_20m": checkins_copy,
            "focus_slots_20m": focus_slots_20m,
            "allow_resume": allow_resume,
            "end_mono_ns": now_ns,
            "end_epoch_ms": int(time.time() * 1000),
        }

    def commit_post_survey(
        self,
        post_ans: dict[str, Any],
        end_mono_ns: int | None = None,
        end_epoch_ms: int | None = None,
    ) -> str | None:
        """
        행동 완료 설문(수정된 20분 집중도 포함)을 최종 반영하고 센서 수집을 즉시 종료·봉합합니다.
        (클라우드 자동 전송 없이 로컬 안전 폴더에 원본 보존)
        """
        if not self._running:
            return None

        self._stop_capture_threads()

        with self._lock:
            hint = self._active_hint
            self._active_hint = None
            self._survey_due_fired = False
            self.current_front_app = "수집 대기 중 (꺼짐)"

            e_ns = end_mono_ns or _now_mono_ns()
            e_ms = end_epoch_ms or int(time.time() * 1000)

            span_record: dict[str, Any] | None = None
            if hint is not None:
                span_record = {
                    "event": "survey_span_completed",
                    "hint_id": hint["hint_id"],
                    "start_wall": hint["start_wall"],
                    "end_wall": datetime.now().strftime("%H:%M:%S"),
                    "start_epoch_ms": hint["start_epoch_ms"],
                    "end_epoch_ms": e_ms,
                    "start_mono_ns": hint["start_mono_ns"],
                    "end_mono_ns": e_ns,
                    "pre_survey": hint["pre_ans"],
                    "recorded_checkins_20m": list(self._recorded_checkins_20m),
                    "post_survey": post_ans,
                }
                self.completed_surveys_count += 1
                if self._count_toward_total:
                    self.total_labeled_survey_sec += max(1.0, self._active_elapsed_sec)

            finished_dir = self._finalize_current_folder_locked(
                ended_by="user_completed_survey",
                session_status="completed",
                pre_survey=hint["pre_ans"] if hint else {},
                post_survey=post_ans,
                completed_span=span_record,
            )

            # 6시간 초과로 앞선 파트 폴더가 있었다면 그 폴더의 메타에도 완료 설문 동기화
            if hint is not None and span_record is not None:
                for prev_dir in hint.get("involved_chunks", []):
                    if prev_dir != finished_dir and os.path.isdir(prev_dir):
                        self._append_hint_jsonl_locked(prev_dir, span_record)
                        self._sync_completed_post_to_prev_part_locked(prev_dir, hint["pre_ans"], post_ans, span_record)

            self._recorded_checkins_20m = []
            return finished_dir

    def stop_active_session_immediately(self, ended_by: str = "user_stopped_without_post") -> str | None:
        """종료 설문 없이(앱 종료·비정상 중단·연결 테스트 완료 등) 즉시 안전 저장 후 수집을 멈춥니다."""
        if not self._running:
            return None

        self._stop_capture_threads()

        with self._lock:
            hint = self._active_hint
            self._active_hint = None
            self._survey_due_fired = False
            self.current_front_app = "수집 대기 중 (꺼짐)"

            is_setup = self._chunk_tag_prefix.startswith("setup_test")
            status_val = "completed" if is_setup else "interrupted_saved"

            partial_post: dict[str, Any] = {}
            if self._recorded_checkins_20m:
                partial_post["focus_timeline"] = {
                    "mode": "partial_interval_20m",
                    "slots_20m": list(self._recorded_checkins_20m),
                }

            finished_dir = self._finalize_current_folder_locked(
                ended_by=ended_by,
                session_status=status_val,
                pre_survey=hint["pre_ans"] if hint else {},
                post_survey=partial_post,
                completed_span=None,
            )
            self._recorded_checkins_20m = []
            return finished_dir

    def stop(self, ended_by: str = "app_shutdown", auto_enqueue: bool = False) -> str | None:
        return self.stop_active_session_immediately(ended_by=ended_by)

    def cancel_active_survey_hint(self) -> None:
        self.stop_active_session_immediately(ended_by="post_survey_closed_saved")

    def _stop_capture_threads(self) -> None:
        with self._lock:
            self._running = False
            self._paused = False
        if self._input_engine is not None:
            try:
                self._input_engine.stop()
            except Exception:
                pass
            self._input_engine = None
        if self._loop_thread is not None and self._loop_thread is not threading.current_thread():
            self._loop_thread.join(timeout=3.0)
        self._loop_thread = None

    # -----------------------------------------------------------------
    # 3) 실시간 메타데이터 선발행 · 체크포인트 · 최종 마감
    # -----------------------------------------------------------------

    def _build_meta_dict_locked(
        self,
        session_dir: str,
        end_wall_str: str,
        end_epoch_ms: int,
        end_mono_ns: int,
        dur_sec: float,
        ended_by: str,
        session_status: str,
        counts: dict[str, int],
        pre_survey: dict[str, Any],
        post_survey: dict[str, Any],
        hints_list: list[dict[str, Any]],
        cloud_uploaded: bool = False,
        uploaded_at: str = "",
    ) -> dict[str, Any]:
        tz_offset_min = int(round((datetime.now().astimezone().utcoffset().total_seconds()) / 60.0))
        is_setup_test = self._chunk_tag_prefix.startswith("setup_test")

        return {
            "session_id": os.path.basename(session_dir),
            "session_status": session_status,  # recording | completed | interrupted_saved | recovered
            "collection_mode": "setup_connection_test_5m" if is_setup_test else "active_survey_session",
            "is_setup_test": is_setup_test,
            "cloud_uploaded": bool(cloud_uploaded),
            "uploaded_at": uploaded_at,
            "setup_checklist": dict(self._setup_checklist) if is_setup_test else {},
            "initial_profile_10q": dict(self._initial_profile_10q),
            "subject_nickname": self.subject_nickname,
            "participant_code": self.participant_code,
            "self_app_pid": self.self_pid,
            "custom_tag": pre_survey.get("custom_tag", ""),
            "os_platform": self._os_str,
            "cpu_chip_model": self._chip_model,
            "ram_total_gb": self._ram_gb,
            "timezone_offset_min": tz_offset_min,
            "date_str": self._chunk_start_dt.strftime("%Y-%m-%d"),
            "start_wall_time": self._chunk_start_dt.strftime("%H:%M:%S"),
            "end_wall_time": end_wall_str,
            "start_epoch_ms": self._chunk_start_epoch_ms,
            "start_mono_ns": self._chunk_start_ns,
            "end_epoch_ms": end_epoch_ms,
            "end_mono_ns": end_mono_ns,
            "duration_sec": dur_sec,
            "ended_by": ended_by,
            "capture_engine_mode": getattr(self._input_engine, "mode_name", "Unknown"),
            "recorded_checkins_20m": list(self._recorded_checkins_20m),
            "survey_hints": hints_list,
            "ui_contamination_spans": list(self._chunk_ui_spans),
            "pause_spans": list(self._chunk_pause_spans),
            # 전처리기(raw_v2_preprocessor.py) 100% 호환 필드
            "dev_view_planned_tasks": pre_survey.get("dev_view_planned_tasks", pre_survey.get("q2_tasks", [])),
            "pre_q1_session_intent": pre_survey.get("q1_intent", "Setup_Test" if is_setup_test else ""),
            "pre_q2_task_types": pre_survey.get("q2_tasks", []),
            "pre_q3_offline_tools": pre_survey.get("q3_offline", []),
            "pre_q4_pre_condition": pre_survey.get("q4_condition", ""),
            "post_is_pure_distraction_skip": post_survey.get("is_pure_distraction_skip", False),
            "post_q5_focus_score": post_survey.get("q5_focus", ""),
            "post_focus_timeline": post_survey.get("focus_timeline", {}),
            "post_q6_labeled_gaps": post_survey.get("q6_labeled_gaps", []),
            "post_window_intents": post_survey.get("window_intents", []),
            "post_q7_stuck_level": post_survey.get("q7_stuck", ""),
            "post_q8_post_fatigue": post_survey.get("q8_fatigue", ""),
            "optional_memo": post_survey.get("optional_memo", ""),
            "row_counts": counts,
        }

    def _write_live_checkpoint_meta_locked(self) -> None:
        """수집 진행 중에도 0_session_meta.json이 항상 최신 상태로 디스크에 존재하도록 원자적 갱신합니다."""
        if self._writer is None:
            return
        sdir = self._writer.session_dir
        now_m = _now_mono_sec()
        now_ns = _now_mono_ns()
        ep_ms = int(time.time() * 1000)
        dur_sec = round(max(0.1, now_m - self._chunk_start_mono), 2)
        counts = self.get_live_row_counts()
        pre_s = dict(self._active_hint["pre_ans"]) if self._active_hint else {}
        partial_post: dict[str, Any] = {}
        if self._recorded_checkins_20m:
            partial_post["focus_timeline"] = {
                "mode": "recording_interval_20m",
                "slots_20m": list(self._recorded_checkins_20m),
            }

        meta = self._build_meta_dict_locked(
            session_dir=sdir,
            end_wall_str=datetime.now().strftime("%H:%M:%S"),
            end_epoch_ms=ep_ms,
            end_mono_ns=now_ns,
            dur_sec=dur_sec,
            ended_by="still_recording",
            session_status="recording",
            counts=counts,
            pre_survey=pre_s,
            post_survey=partial_post,
            hints_list=[],
        )
        meta_path = os.path.join(sdir, "0_session_meta.json")
        try:
            atomic_write_json(meta_path, meta, readonly=False, fsync=True)
            self._last_meta_checkpoint_mono = now_m
        except Exception:
            pass

    def _finalize_current_folder_locked(
        self,
        ended_by: str,
        session_status: str,
        pre_survey: dict[str, Any],
        post_survey: dict[str, Any],
        completed_span: dict[str, Any] | None,
    ) -> str | None:
        if self._writer is None:
            return None
        w = self._writer
        sdir = w.session_dir
        end_mono = _now_mono_sec()
        end_ns = _now_mono_ns()
        end_epoch_ms = int(time.time() * 1000)
        end_wall_str = datetime.now().strftime("%H:%M:%S")
        dur_sec = round(max(0.1, end_mono - self._chunk_start_mono), 2)

        if self._pause_started_ns is not None:
            self._chunk_pause_spans.append({"start_ns": self._pause_started_ns, "end_ns": end_ns})
            self._pause_started_ns = end_ns if self._paused else None

        counts = w.stop_and_finalize()
        self.completed_chunks_count += 1

        hints_list: list[dict[str, Any]] = []
        if completed_span is not None:
            self._append_hint_jsonl_locked(sdir, completed_span)
            hints_list.append(completed_span)

        meta_dict = self._build_meta_dict_locked(
            session_dir=sdir,
            end_wall_str=end_wall_str,
            end_epoch_ms=end_epoch_ms,
            end_mono_ns=end_ns,
            dur_sec=dur_sec,
            ended_by=ended_by,
            session_status=session_status,
            counts=counts,
            pre_survey=pre_survey,
            post_survey=post_survey,
            hints_list=hints_list,
            cloud_uploaded=False,
        )
        save_session_meta_and_index(
            session_dir=sdir,
            meta_dict=meta_dict,
            raw_root_dir=self.sessions_root,
        )
        self._writer = None
        return sdir

    def _sync_completed_post_to_prev_part_locked(
        self,
        prev_dir: str,
        pre_survey: dict[str, Any],
        post_survey: dict[str, Any],
        span_record: dict[str, Any],
    ) -> None:
        meta_p = os.path.join(prev_dir, "0_session_meta.json")
        if not os.path.isfile(meta_p):
            return
        try:
            _set_file_writable(meta_p)
            with open(meta_p, "r", encoding="utf-8") as f:
                m = json.load(f)
            m["session_status"] = "completed"
            m["survey_hints"] = [span_record]
            m["pre_q1_session_intent"] = pre_survey.get("q1_intent", "")
            m["pre_q2_task_types"] = pre_survey.get("q2_tasks", [])
            m["pre_q3_offline_tools"] = pre_survey.get("q3_offline", [])
            m["pre_q4_pre_condition"] = pre_survey.get("q4_condition", "")
            m["post_q5_focus_score"] = post_survey.get("q5_focus", "")
            m["post_focus_timeline"] = post_survey.get("focus_timeline", {})
            m["post_q6_labeled_gaps"] = post_survey.get("q6_labeled_gaps", [])
            m["post_window_intents"] = post_survey.get("window_intents", [])
            m["post_q8_post_fatigue"] = post_survey.get("q8_fatigue", "")
            m["optional_memo"] = post_survey.get("optional_memo", "")
            atomic_write_json(meta_p, m, readonly=True, fsync=True)
        except Exception:
            pass

    # -----------------------------------------------------------------
    # 4) 비정상 종료(배터리 방전 · 강제종료) 세션 자동 복구 (Auto-Recovery)
    # -----------------------------------------------------------------

    def recover_unfinished_sessions(self) -> int:
        """
        앱 시작 시 `sessions/` (및 구버전 `chunks/`) 폴더를 스캔하여,
        수집 도중 앱이 꺼져 `session_status == 'recording'`이거나 `0_session_meta.json`이 없던 폴더를
        CSV 실제 기록 기준으로 100% 복구하여 안전 마감합니다.
        """
        recovered = 0
        for root_dir in (self.sessions_root, self.legacy_chunks_root):
            if not os.path.isdir(root_dir):
                continue
            for entry in sorted(os.listdir(root_dir)):
                sdir = os.path.join(root_dir, entry)
                if not os.path.isdir(sdir) or not entry.startswith("raw_"):
                    continue

                meta_path = os.path.join(sdir, "0_session_meta.json")
                existing_meta: dict[str, Any] = {}
                needs_recovery = False

                if not os.path.isfile(meta_path):
                    # CSV 파일이 하나라도 있으면 복구 대상
                    if any(
                        os.path.isfile(os.path.join(sdir, fn))
                        for fn in ("1_keyboard_events.csv", "2_mouse_events.csv", "3_window_context.csv")
                    ):
                        needs_recovery = True
                else:
                    try:
                        with open(meta_path, "r", encoding="utf-8") as f:
                            existing_meta = json.load(f)
                        if existing_meta.get("session_status") == "recording":
                            needs_recovery = True
                    except Exception:
                        needs_recovery = True

                if not needs_recovery:
                    continue

                counts, min_ns, max_ns, min_ep, max_ep = self._scan_csv_stats(sdir)
                if sum(counts.values()) == 0 and not existing_meta:
                    # 내용이 완전히 비어있는 빈 껍데기 폴더는 정리
                    _safe_rmtree_dir(sdir)
                    continue

                # 5_survey_hints.jsonl에서 시작 설문 및 20분 체크인 복원
                pre_from_jsonl, checkins_from_jsonl = self._scan_hints_jsonl(sdir)
                pre_s = pre_from_jsonl or {
                    "q1_intent": existing_meta.get("pre_q1_session_intent", "복구된 세션"),
                    "q2_tasks": existing_meta.get("pre_q2_task_types", []),
                    "q3_offline": existing_meta.get("pre_q3_offline_tools", []),
                    "q4_condition": existing_meta.get("pre_q4_pre_condition", ""),
                }
                checkins = checkins_from_jsonl or existing_meta.get("recorded_checkins_20m", [])

                start_ns = int(existing_meta.get("start_mono_ns") or min_ns or 0)
                end_ns = max(start_ns, int(max_ns or existing_meta.get("end_mono_ns") or start_ns))
                start_ep = int(existing_meta.get("start_epoch_ms") or min_ep or int(time.time() * 1000))
                end_ep = max(start_ep, int(max_ep or existing_meta.get("end_epoch_ms") or start_ep))

                dur_by_ns = (end_ns - start_ns) / 1_000_000_000.0 if (end_ns > start_ns > 0) else 0.0
                dur_by_ep = (end_ep - start_ep) / 1000.0 if (end_ep > start_ep > 0) else 0.0
                dur_sec = round(
                    max(float(existing_meta.get("duration_sec") or 0.0), dur_by_ns, dur_by_ep, 1.0),
                    2,
                )

                end_wall = datetime.fromtimestamp(end_ep / 1000.0).strftime("%H:%M:%S")
                start_dt = datetime.fromtimestamp(start_ep / 1000.0)

                traj_txt = ""
                if checkins:
                    picked = [str(c.get("selected_short") or "") for c in checkins if c.get("selected_short")]
                    if picked:
                        traj_txt = f"복구됨 [{' → '.join(picked)}]"

                recovered_meta = dict(existing_meta)
                recovered_meta.update(
                    {
                        "session_id": entry,
                        "session_status": "recovered",
                        "collection_mode": existing_meta.get("collection_mode", "active_survey_session"),
                        "is_setup_test": bool(existing_meta.get("is_setup_test", "setup_test" in entry)),
                        "cloud_uploaded": bool(existing_meta.get("cloud_uploaded", False)),
                        "subject_nickname": existing_meta.get("subject_nickname", self.subject_nickname),
                        "participant_code": existing_meta.get("participant_code", self.participant_code),
                        "os_platform": existing_meta.get("os_platform", self._os_str),
                        "cpu_chip_model": existing_meta.get("cpu_chip_model", self._chip_model),
                        "ram_total_gb": existing_meta.get("ram_total_gb", self._ram_gb),
                        "date_str": existing_meta.get("date_str") or start_dt.strftime("%Y-%m-%d"),
                        "start_wall_time": existing_meta.get("start_wall_time") or start_dt.strftime("%H:%M:%S"),
                        "end_wall_time": end_wall,
                        "start_epoch_ms": start_ep,
                        "start_mono_ns": start_ns,
                        "end_epoch_ms": end_ep,
                        "end_mono_ns": end_ns,
                        "duration_sec": dur_sec,
                        "ended_by": "unexpected_exit_recovered",
                        "recorded_checkins_20m": checkins,
                        "pre_q1_session_intent": pre_s.get("q1_intent", ""),
                        "pre_q2_task_types": pre_s.get("q2_tasks", []),
                        "pre_q3_offline_tools": pre_s.get("q3_offline", []),
                        "pre_q4_pre_condition": pre_s.get("q4_condition", ""),
                        "post_q5_focus_score": existing_meta.get("post_q5_focus_score") or traj_txt,
                        "row_counts": counts,
                    }
                )
                try:
                    save_session_meta_and_index(sdir, recovered_meta, root_dir)
                    for fn in (
                        "1_keyboard_events.csv",
                        "2_mouse_events.csv",
                        "3_window_context.csv",
                        "4_system_telemetry.csv",
                    ):
                        _set_file_readonly(os.path.join(sdir, fn))
                    recovered += 1
                except Exception:
                    pass
        return recovered

    @staticmethod
    def _scan_csv_stats(session_dir: str) -> tuple[dict[str, int], int, int, int, int]:
        mapping = {
            "keyboard": "1_keyboard_events.csv",
            "mouse": "2_mouse_events.csv",
            "window": "3_window_context.csv",
            "telemetry": "4_system_telemetry.csv",
        }
        counts = {k: 0 for k in mapping}
        min_ns = 0
        max_ns = 0
        min_ep = 0
        max_ep = 0

        for key, fn in mapping.items():
            fp = os.path.join(session_dir, fn)
            if not os.path.isfile(fp):
                continue
            try:
                with open(fp, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
                    reader = csv.reader(f)
                    _hdr = next(reader, None)
                    c = 0
                    for row in reader:
                        if len(row) < 2:
                            continue
                        c += 1
                        try:
                            ns = int(row[0])
                            ep = int(row[1])
                            if ns > 0:
                                min_ns = ns if min_ns == 0 else min(min_ns, ns)
                                max_ns = max(max_ns, ns)
                            if ep > 0:
                                min_ep = ep if min_ep == 0 else min(min_ep, ep)
                                max_ep = max(max_ep, ep)
                        except ValueError:
                            pass
                    counts[key] = c
            except Exception:
                pass
        return counts, min_ns, max_ns, min_ep, max_ep

    @staticmethod
    def _scan_hints_jsonl(session_dir: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        jpath = os.path.join(session_dir, "5_survey_hints.jsonl")
        pre_ans: dict[str, Any] = {}
        checkins: list[dict[str, Any]] = []
        if not os.path.isfile(jpath):
            return pre_ans, checkins
        try:
            with open(jpath, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    obj = json.loads(line)
                    ev = obj.get("event")
                    if ev == "pre_survey_started" and isinstance(obj.get("pre_survey"), dict):
                        pre_ans = obj["pre_survey"]
                    elif ev == "focus_checkin_20m":
                        checkins.append(obj)
        except Exception:
            pass
        return pre_ans, checkins

    # -----------------------------------------------------------------
    # 5) 로컬 저장 데이터 조회 · 선택 삭제 · 시간대 구간 삭제 API
    # -----------------------------------------------------------------

    def list_stored_sessions(self, include_setup_test: bool = False) -> list[dict[str, Any]]:
        """로컬 안전 폴더(`sessions/` 및 구 `chunks/`)에 보관된 수집 세션 목록을 최신순으로 반환합니다."""
        items: list[dict[str, Any]] = []
        curr_dir = self._writer.session_dir if (self._running and self._writer) else ""

        for root_dir in (self.sessions_root, self.legacy_chunks_root):
            if not os.path.isdir(root_dir):
                continue
            for entry in os.listdir(root_dir):
                sdir = os.path.join(root_dir, entry)
                if not os.path.isdir(sdir) or not entry.startswith("raw_"):
                    continue
                meta_p = os.path.join(sdir, "0_session_meta.json")
                if not os.path.isfile(meta_p):
                    continue
                try:
                    with open(meta_p, "r", encoding="utf-8") as f:
                        m = json.load(f)
                except Exception:
                    continue

                is_setup = bool(m.get("is_setup_test", False))
                if is_setup and not include_setup_test:
                    continue

                is_rec_now = os.path.abspath(sdir) == os.path.abspath(curr_dir) if curr_dir else False
                rc = m.get("row_counts") or {}
                tasks = m.get("pre_q2_task_types") or []
                tasks_txt = ", ".join(str(t).split(" ", 1)[-1] for t in tasks) if tasks else (
                    "5분 연결테스트" if is_setup else str(m.get("pre_q1_session_intent") or "기타 활동")
                )
                focus_txt = str(m.get("post_q5_focus_score") or "")
                if not focus_txt and m.get("recorded_checkins_20m"):
                    cks = [c.get("selected_short") for c in m["recorded_checkins_20m"] if c.get("selected_short")]
                    if cks:
                        focus_txt = " → ".join(cks)

                items.append(
                    {
                        "session_dir": sdir,
                        "session_id": m.get("session_id", entry),
                        "date_str": m.get("date_str", ""),
                        "start_wall_time": m.get("start_wall_time", ""),
                        "end_wall_time": m.get("end_wall_time", ""),
                        "duration_sec": float(m.get("duration_sec") or 0.0),
                        "tasks_label": tasks_txt,
                        "focus_label": focus_txt or ("진행 중" if is_rec_now else "-"),
                        "row_counts": rc,
                        "session_status": "recording" if is_rec_now else str(m.get("session_status") or "completed"),
                        "cloud_uploaded": bool(m.get("cloud_uploaded", False)),
                        "uploaded_at": str(m.get("uploaded_at") or ""),
                        "is_setup_test": is_setup,
                        "is_recording_now": is_rec_now,
                        "start_epoch_ms": int(m.get("start_epoch_ms") or 0),
                    }
                )

        items.sort(key=lambda x: (x["start_epoch_ms"], x["session_id"]), reverse=True)
        return items

    def get_unuploaded_completed_session_dirs(self, include_setup_test: bool = False) -> list[str]:
        """완료(또는 자동복구)되었으나 아직 클라우드로 전송하지 않은 로컬 세션 폴더 목록을 반환합니다."""
        out: list[str] = []
        for item in reversed(self.list_stored_sessions(include_setup_test=include_setup_test)):
            if item["is_recording_now"] or item["cloud_uploaded"]:
                continue
            rc = item["row_counts"]
            if sum(int(v or 0) for v in rc.values()) <= 0:
                continue
            out.append(item["session_dir"])
        return out

    def delete_session_dir(self, session_dir: str) -> None:
        """사용자가 선택한 로컬 세션 폴더를 삭제합니다 (현재 수집 중인 폴더는 보호)."""
        curr_dir = self._writer.session_dir if (self._running and self._writer) else ""
        if curr_dir and os.path.abspath(session_dir) == os.path.abspath(curr_dir):
            raise RuntimeError("현재 실시간 수집이 진행 중인 세션은 종료 후에 삭제할 수 있습니다.")
        if os.path.isdir(session_dir):
            _safe_rmtree_dir(session_dir)

    def redact_time_range_in_session(
        self,
        session_dir: str,
        start_min: float,
        end_min: float,
    ) -> dict[str, int]:
        """
        특정 세션 내부에서 민감했던 시간 구간(시작 후 start_min분 ~ end_min분)의
        키보드·마우스·창·텔레메트리 행만 골라 로컬 CSV에서 영구 삭제합니다.
        """
        curr_dir = self._writer.session_dir if (self._running and self._writer) else ""
        if curr_dir and os.path.abspath(session_dir) == os.path.abspath(curr_dir):
            raise RuntimeError("현재 수집 중인 세션은 먼저 [지금 활동 종료]를 누른 뒤 부분 삭제해 주세요.")

        meta_p = os.path.join(session_dir, "0_session_meta.json")
        if not os.path.isfile(meta_p):
            raise FileNotFoundError("세션 메타 파일(0_session_meta.json)을 찾을 수 없습니다.")

        with open(meta_p, "r", encoding="utf-8") as f:
            meta = json.load(f)

        s_ns_base = int(meta.get("start_mono_ns") or 0)
        s_ep_base = int(meta.get("start_epoch_ms") or 0)
        cut_s_sec = max(0.0, float(start_min) * 60.0)
        cut_e_sec = max(cut_s_sec, float(end_min) * 60.0)

        stream_specs = [
            ("keyboard", "1_keyboard_events.csv", KEYBOARD_COLUMNS),
            ("mouse", "2_mouse_events.csv", MOUSE_COLUMNS),
            ("window", "3_window_context.csv", WINDOW_CONTEXT_COLUMNS),
            ("telemetry", "4_system_telemetry.csv", SYSTEM_TELEMETRY_COLUMNS),
        ]
        removed_counts: dict[str, int] = {}
        new_row_counts: dict[str, int] = {}

        for key, fn, default_hdr in stream_specs:
            fp = os.path.join(session_dir, fn)
            if not os.path.isfile(fp):
                removed_counts[key] = 0
                new_row_counts[key] = 0
                continue

            _set_file_writable(fp)
            kept_rows: list[list[str]] = []
            removed = 0
            with open(fp, "r", encoding="utf-8-sig", newline="") as rf:
                reader = csv.reader(rf)
                hdr = next(reader, default_hdr)
                for row in reader:
                    if len(row) < 2:
                        continue
                    rel_sec = -1.0
                    try:
                        r_ns = int(row[0])
                        r_ep = int(row[1])
                        if s_ns_base > 0 and r_ns >= s_ns_base:
                            rel_sec = (r_ns - s_ns_base) / 1_000_000_000.0
                        elif s_ep_base > 0 and r_ep >= s_ep_base:
                            rel_sec = (r_ep - s_ep_base) / 1000.0
                    except ValueError:
                        pass

                    if cut_s_sec <= rel_sec <= cut_e_sec:
                        removed += 1
                    else:
                        kept_rows.append(row)

            tmp_csv = fp + ".tmp"
            with open(tmp_csv, "w", encoding="utf-8-sig", newline="") as wf:
                writer = csv.writer(wf)
                writer.writerow(hdr)
                writer.writerows(kept_rows)
                wf.flush()
            os.replace(tmp_csv, fp)
            _set_file_readonly(fp)

            removed_counts[key] = removed
            new_row_counts[key] = len(kept_rows)

        redactions = list(meta.get("redacted_ranges_min") or [])
        redactions.append(
            {
                "start_min": round(float(start_min), 2),
                "end_min": round(float(end_min), 2),
                "removed_rows": removed_counts,
                "redacted_at": datetime.now().isoformat(timespec="seconds"),
            }
        )
        meta["redacted_ranges_min"] = redactions
        meta["row_counts"] = new_row_counts
        atomic_write_json(meta_p, meta, readonly=True, fsync=True)
        return removed_counts

    # -----------------------------------------------------------------
    # 6) 수집 세션 루프 (0.25s 창 감지 · 2.5s 텔레메트리 · 10s 체크포인트 · 20m 집중도 팝업)
    # -----------------------------------------------------------------

    def _session_loop(self) -> None:
        prev_ctx: dict[str, Any] | None = None
        last_tel_mono = 0.0
        last_tick_mono = _now_mono_sec()

        while self._running:
            time.sleep(WINDOW_POLL_SEC)
            now_m = _now_mono_sec()
            now_ns = _now_mono_ns()
            ep_ms = int(time.time() * 1000)
            dt = max(0.0, min(2.0, now_m - last_tick_mono))
            last_tick_mono = now_m

            # 1) 일시정지 자동 해제 체크
            if self._paused:
                with self._lock:
                    if self._pause_until_mono is not None and now_m >= self._pause_until_mono:
                        self.resume()
                    else:
                        continue

            due_20m_payload: dict[str, Any] | None = None
            due_end_payload: dict[str, Any] | None = None

            with self._lock:
                if not self._running:
                    break
                if self._count_toward_total:
                    self.total_collected_sec += dt
                self._active_elapsed_sec += dt

                # 2) 10초마다 0_session_meta.json 실시간 안전 체크포인트 갱신
                if (now_m - self._last_meta_checkpoint_mono) >= META_CHECKPOINT_INTERVAL_SEC:
                    self._write_live_checkpoint_meta_locked()

                if self._active_hint is not None:
                    target_s = float(self._active_hint["target_sec"])

                    # 3) 목표 타이머 만료 체크
                    if (
                        not self._survey_due_fired
                        and target_s > 0
                        and self._active_elapsed_sec >= target_s
                    ):
                        self._survey_due_fired = True
                        due_end_payload = dict(self._active_hint)

                    # 4) 20분 주기 집중도 팝업 트리거 체크
                    #    (단, 목표 종료까지 90초 미만으로 남았다면 곧바로 완료 설문이 뜨므로 중복 팝업 생략)
                    next_20m_sec = (self._next_checkin_slot_idx + 1) * FOCUS_CHECKIN_INTERVAL_SEC
                    if self._active_elapsed_sec >= next_20m_sec:
                        s_idx = self._next_checkin_slot_idx
                        self._next_checkin_slot_idx += 1
                        near_session_end = target_s > 0 and (target_s - self._active_elapsed_sec) < 90.0
                        if not near_session_end and not self._survey_due_fired:
                            s_min = s_idx * FOCUS_CHECKIN_INTERVAL_MIN
                            e_min = (s_idx + 1) * FOCUS_CHECKIN_INTERVAL_MIN
                            s_ns = int(self._active_hint["start_mono_ns"]) + int(s_min * 60 * 1_000_000_000)
                            w_end = datetime.now().strftime("%H:%M")
                            w_start_dt = datetime.fromtimestamp(
                                time.time() - FOCUS_CHECKIN_INTERVAL_SEC
                            ).strftime("%H:%M")
                            due_20m_payload = {
                                "slot_idx": s_idx,
                                "start_min": float(s_min),
                                "end_min": float(e_min),
                                "label": f"{s_min}~{e_min}분",
                                "wall_range": f"{w_start_dt}~{w_end}",
                                "start_mono_ns": s_ns,
                                "end_mono_ns": now_ns,
                                "topic_label": self._active_hint["topic_label"],
                            }

                # 5) 6시간 초과 연속 구동 시에만 업로드 용량 한도(35MB) 보호용 파트 회전
                if self._writer is not None and (now_m - self._chunk_start_mono) >= self.max_part_seconds:
                    pre_s = dict(self._active_hint["pre_ans"]) if self._active_hint else {}
                    self._finalize_current_folder_locked(
                        ended_by="part_rotate_6h_cap",
                        session_status="recording_part_sealed",
                        pre_survey=pre_s,
                        post_survey={},
                        completed_span=None,
                    )
                    self._session_part_idx += 1
                    new_dir = self._open_new_session_folder_locked(folder_tag=self._chunk_tag_prefix, initial=False)
                    prev_ctx = None
                    if self._active_hint is not None:
                        self._active_hint["involved_chunks"].append(new_dir)
                    self._write_live_checkpoint_meta_locked()

            if due_end_payload is not None and self.on_survey_timer_due_cb is not None:
                try:
                    self.on_survey_timer_due_cb(due_end_payload)
                except Exception:
                    pass
            elif due_20m_payload is not None and self.on_focus_checkin_20m_due_cb is not None:
                try:
                    self.on_focus_checkin_20m_due_cb(due_20m_payload)
                except Exception:
                    pass

            # 6) 창 컨텍스트 및 텔레메트리 수집 (설문 팝업 오픈 중에는 스킵)
            if self._survey_ui_open or self._ctx_engine is None:
                continue

            try:
                if not IS_MAC:
                    self._ctx_engine.refresh_main_thread_ui_state(now_m)
                curr_ctx = self._ctx_engine.capture_window_context()
                self.current_front_app = curr_ctx.get("app_name") or "Unknown"

                if self._input_engine is not None:
                    if hasattr(self._input_engine, "set_front_context"):
                        self._input_engine.set_front_context(curr_ctx)
                    else:
                        self._input_engine.set_front_pid(int(curr_ctx.get("pid") or 0))

                if int(curr_ctx.get("pid") or 0) == self.self_pid:
                    continue

                if self._gap_tracker is not None:
                    self._gap_tracker.update_active_window(
                        curr_ctx["app_name"], curr_ctx["sanitized_title"]
                    )

                trig = _detect_window_trigger(prev_ctx, curr_ctx)
                with self._lock:
                    w = self._writer
                    if w is not None:
                        if trig is not None:
                            w.push_window(_ctx_dict_to_row(now_ns, ep_ms, trig, curr_ctx))
                            prev_ctx = curr_ctx
                        if (now_m - last_tel_mono) >= TELEMETRY_POLL_SEC:
                            w.push_telemetry(self._ctx_engine.capture_system_telemetry(curr_ctx))
                            last_tel_mono = now_m
            except Exception:
                pass

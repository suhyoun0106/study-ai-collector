"""
공부시간 측정 AI 앱 (v2) — 상시 백그라운드 30분 롤링 청크 수집기 및 설문 힌트 스탬프 매니저

핵심 역할:
  1) 앱 동의 직후부터 백그라운드에서 30분 단위 청크(raw_YYYYMMDD_HHMMSS_bg_<참여자>/)로
     99컬럼 로우데이터(1~4 CSV)를 끊김 없이 수집하고 완료된 청크를 암호화 업로드 큐로 넘깁니다.
  2) 사용자가 [🎯 활동 시작 설문]을 누르면 타임라인 위에 설문 구간 스탬프(5_survey_hints.jsonl)를
     시작하고, 타이머 종료 시 다중 청크에 걸친 1~5분 무입력 및 다목적 창을 추출하여 [종료 설문]을 띄웁니다.
  3) 설문 진행 중인 청크는 Pin 잠금하여 업로드/삭제에 의해 역질문 데이터가 사라지는 문제를 원천 차단합니다.
  4) 설문 팝업 조작 중이거나 자체 앱(self_pid) 포커스 시 키/마우스 기록을 자동 건너뛰어 자가 오염을 막습니다.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
import platform
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Callable

from post_session_extractor import extract_ambiguous_windows, extract_survey_idle_gaps
from schema_v2 import (
    MultiStreamBatchWriter,
    _set_file_readonly,
    _set_file_writable,
    build_safe_session_id,
    sanitize_folder_tag,
    save_session_meta_and_index,
)

IS_MAC = platform.system() == "Darwin"
IS_WIN = platform.system() == "Windows"

DEFAULT_CHUNK_SECONDS = 1800.0  # 30분 단위 롤링 청크
WINDOW_POLL_SEC = 0.25
TELEMETRY_POLL_SEC = 2.5


def _now_mono_sec() -> float:
    return time.perf_counter() if IS_WIN else time.monotonic()


def _now_mono_ns() -> int:
    return time.perf_counter_ns() if IS_WIN else time.monotonic_ns()


def get_default_app_storage_dir() -> str:
    """설치형 앱(.app / .exe) 실행 시 쓰기 권한이 보장되는 OS 표준 사용자 데이터 경로를 반환합니다."""
    if IS_MAC:
        base = os.path.expanduser("~/Library/Application Support/StudyAILogger")
    elif IS_WIN:
        local_app = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
        base = os.path.join(local_app, "StudyAILogger")
    else:
        base = os.path.expanduser("~/.study_ai_logger")
    os.makedirs(base, exist_ok=True)
    return base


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
    """백그라운드 상시 구동 중 발생하는 25초+ 무입력 구간 및 실시간 북마크를 슬라이딩 보관합니다."""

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
            if gap_sec >= 25.0:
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
                # 최근 200개까지만 유지하여 장기 구동 메모리 누수 차단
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
            if len(self.bookmarks) > 100:
                self.bookmarks = self.bookmarks[-100:]

    def snapshot_since(self, start_mono_ns: int, now_mono: float, now_ns: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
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
    상시 백그라운드 30분 청크 수집 + 설문 힌트 스탬프 + 일시정지 + 업로드 인계를 총괄합니다.
    """

    def __init__(
        self,
        storage_dir: str | None = None,
        subject_nickname: str = "익명참여자",
        participant_code: str = "",
        chunk_seconds: float = DEFAULT_CHUNK_SECONDS,
        on_chunk_ready_cb: Callable[[str], None] | None = None,
        on_survey_timer_due_cb: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.storage_dir = storage_dir or get_default_app_storage_dir()
        self.chunks_root = os.path.join(self.storage_dir, "chunks")
        os.makedirs(self.chunks_root, exist_ok=True)

        self.subject_nickname = sanitize_folder_tag(subject_nickname, max_chars=16)
        self.participant_code = participant_code.strip()
        self.chunk_seconds = max(2.0, float(chunk_seconds))
        self.on_chunk_ready_cb = on_chunk_ready_cb
        self.on_survey_timer_due_cb = on_survey_timer_due_cb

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

        # 현재 열린 청크 상태
        self._chunk_start_mono = 0.0
        self._chunk_start_ns = 0
        self._chunk_start_epoch_ms = 0
        self._chunk_start_dt: datetime = datetime.now()
        self._chunk_ui_spans: list[dict[str, int]] = []
        self._chunk_pause_spans: list[dict[str, int]] = []
        self._pause_started_ns: int | None = None

        # 설문 힌트 상태 & 완료 청크 Pin 관리
        self._active_hint: dict[str, Any] | None = None
        self._survey_due_fired = False
        self._pinned_completed_chunks: set[str] = set()
        self._chunk_hints_map: dict[str, list[dict[str, Any]]] = {}

        # 누적 유효 활동 시간 및 설문 완료(라벨링 인정) 시간 통계 (앱 대시보드 표시용)
        self.total_collected_sec = 0.0
        self.total_labeled_survey_sec = 0.0
        self.completed_chunks_count = 0
        self.completed_surveys_count = 0
        self.current_front_app = "대기 중"

        # 5분 연결 테스트 전용 상태
        self._chunk_tag_prefix = "bg"
        self._count_toward_total = True
        self._setup_checklist: dict[str, bool] = {}

    # -----------------------------------------------------------------
    # 자가 오염 방지 필터 & UI/일시정지 제어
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
                if self._survey_ui_open_ns is not None:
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
                self.subject_nickname = sanitize_folder_tag(subject_nickname, max_chars=16)
            self.participant_code = participant_code.strip()

    def refresh_ui_on_main_thread(self) -> None:
        """macOS 메인 스레드(Tkinter 루프)에서 한영 입력기·커서 모양·암호창 상태를 안전하게 갱신합니다."""
        if self._ctx_engine is not None and self._running and not self._paused:
            try:
                self._ctx_engine.refresh_main_thread_ui_state(_now_mono_sec())
            except Exception:
                pass

    def set_setup_checklist(self, checklist: dict[str, bool]) -> None:
        with self._lock:
            self._setup_checklist = dict(checklist)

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
    # 시작 · 정지 · 30분 청크 회전
    # -----------------------------------------------------------------

    def start(self, chunk_tag_prefix: str = "bg", count_toward_total: bool = True) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._paused = False
            self._pause_until_mono = None
            self._pause_started_ns = None
            self._active_hint = None
            self._survey_due_fired = False
            self._pinned_completed_chunks.clear()
            self._chunk_tag_prefix = sanitize_folder_tag(chunk_tag_prefix, max_chars=16) or "bg"
            self._count_toward_total = bool(count_toward_total)
            if self._chunk_tag_prefix != "setup_test":
                self._setup_checklist = {}

            now_m = _now_mono_sec()
            now_ns = _now_mono_ns()
            self._gap_tracker = _CrossPlatformGapTracker(now_m, now_ns)

            if IS_MAC:
                from mac_context_telemetry import MacNativeContextAndTelemetry
                from raw_activity_logger_V2 import RawInputCaptureEngine

                self._ctx_engine = MacNativeContextAndTelemetry(workspace_dir=self.storage_dir)
                self._open_new_chunk_locked(initial=True)
                assert self._writer is not None
                eng = RawInputCaptureEngine(self._writer, self._ctx_engine, self._gap_tracker)
                eng.set_should_skip_cb(self._should_skip_pid)
                self._input_engine = eng
            elif IS_WIN:
                from win_context_telemetry import WinNativeContextAndTelemetry
                from win_input_engine import WinRawInputCaptureEngine

                self._ctx_engine = WinNativeContextAndTelemetry(workspace_dir=self.storage_dir)
                self._open_new_chunk_locked(initial=True)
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
            self._loop_thread = threading.Thread(target=self._background_loop, daemon=True)
            self._loop_thread.start()

            # 이전 실행에서 미전송 상태로 남은 완료 청크 자동 스캔 인계
            threading.Thread(target=self._enqueue_leftover_chunks, daemon=True).start()

    def stop(self, ended_by: str = "app_shutdown", auto_enqueue: bool = True) -> str | None:
        with self._lock:
            if not self._running:
                return None
            self._running = False

        if self._input_engine is not None:
            self._input_engine.stop()
        if self._loop_thread is not None:
            self._loop_thread.join(timeout=3.0)

        with self._lock:
            # 종료 시 진행 중이던 청크도 안전 마감 후 업로드 큐로 전달
            self._active_hint = None
            self._pinned_completed_chunks.clear()
            finished_dir = self._finalize_current_chunk_locked(ended_by=ended_by)
        if auto_enqueue and finished_dir and self.on_chunk_ready_cb:
            self.on_chunk_ready_cb(finished_dir)
        return finished_dir

    def _enqueue_leftover_chunks(self) -> None:
        if not self.on_chunk_ready_cb or not os.path.isdir(self.chunks_root):
            return
        with self._lock:
            curr_dir = self._writer.session_dir if self._writer else ""
            pinned = set(self._pinned_completed_chunks)
        for name in sorted(os.listdir(self.chunks_root)):
            cdir = os.path.join(self.chunks_root, name)
            if not os.path.isdir(cdir) or cdir == curr_dir or cdir in pinned:
                continue
            if os.path.isfile(os.path.join(cdir, "0_session_meta.json")):
                self.on_chunk_ready_cb(cdir)

    def _open_new_chunk_locked(self, initial: bool = False) -> str:
        now_dt = datetime.now()
        stamp = now_dt.strftime("%Y%m%d_%H%M%S")
        tag = f"{self._chunk_tag_prefix}_{self.subject_nickname}"
        chunk_id = build_safe_session_id(stamp, tag)
        chunk_dir = os.path.join(self.chunks_root, chunk_id)

        new_writer = MultiStreamBatchWriter(session_dir=chunk_dir, flush_interval_sec=3.0)
        new_writer.start()

        self._writer = new_writer
        self._chunk_start_mono = _now_mono_sec()
        self._chunk_start_ns = _now_mono_ns()
        self._chunk_start_epoch_ms = int(time.time() * 1000)
        self._chunk_start_dt = now_dt
        self._chunk_ui_spans = []
        self._chunk_pause_spans = []
        self._chunk_hints_map.setdefault(chunk_dir, [])

        if self._input_engine is not None and hasattr(self._input_engine, "set_writer"):
            self._input_engine.set_writer(new_writer)

        if self._active_hint is not None:
            inv = self._active_hint.setdefault("involved_chunks", [])
            if chunk_dir not in inv:
                inv.append(chunk_dir)
            self._append_hint_jsonl_locked(chunk_dir, {
                "event": "active_hint_continued",
                "hint_id": self._active_hint["hint_id"],
                "start_epoch_ms": self._active_hint["start_epoch_ms"],
                "start_mono_ns": self._active_hint["start_mono_ns"],
                "pre_survey": self._active_hint["pre_ans"],
            })

        if not initial and self._ctx_engine is not None and not self._paused:
            try:
                c = self._ctx_engine.capture_window_context()
                new_writer.push_window(
                    _ctx_dict_to_row(self._chunk_start_ns, self._chunk_start_epoch_ms, "initial_snapshot", c)
                )
                new_writer.push_telemetry(self._ctx_engine.capture_system_telemetry(c))
            except Exception:
                pass

        return chunk_dir

    def _finalize_current_chunk_locked(self, ended_by: str = "chunk_rotate") -> str | None:
        if self._writer is None:
            return None
        w = self._writer
        chunk_dir = w.session_dir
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

        hints = list(self._chunk_hints_map.get(chunk_dir, []))
        meta_dict = self._build_chunk_meta_dict(
            chunk_dir=chunk_dir,
            end_wall_str=end_wall_str,
            end_epoch_ms=end_epoch_ms,
            end_mono_ns=end_ns,
            dur_sec=dur_sec,
            ended_by=ended_by,
            counts=counts,
            hints=hints,
        )
        save_session_meta_and_index(
            session_dir=chunk_dir,
            meta_dict=meta_dict,
            raw_root_dir=self.chunks_root,
        )
        self._writer = None
        return chunk_dir

    def _build_chunk_meta_dict(
        self,
        chunk_dir: str,
        end_wall_str: str,
        end_epoch_ms: int,
        end_mono_ns: int,
        dur_sec: float,
        ended_by: str,
        counts: dict[str, int],
        hints: list[dict[str, Any]],
    ) -> dict[str, Any]:
        tz_offset_min = int(round((datetime.now().astimezone().utcoffset().total_seconds()) / 60.0))
        latest_hint = hints[-1] if hints else {}
        pre = latest_hint.get("pre_survey", {})
        post = latest_hint.get("post_survey", {})

        is_setup_test = self._chunk_tag_prefix == "setup_test"
        return {
            "session_id": os.path.basename(chunk_dir),
            "collection_mode": "setup_connection_test_5m" if is_setup_test else "background_rolling_chunk",
            "is_setup_test": is_setup_test,
            "setup_checklist": dict(self._setup_checklist) if is_setup_test else {},
            "subject_nickname": self.subject_nickname,
            "participant_code": self.participant_code,
            "self_app_pid": self.self_pid,
            "custom_tag": pre.get("custom_tag", "bg_chunk"),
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
            # 설문 힌트 전체 배열 (시간 구간 스탬프)
            "survey_hints": hints,
            "ui_contamination_spans": list(self._chunk_ui_spans),
            "pause_spans": list(self._chunk_pause_spans),
            # 전처리기 하위 호환용 대표 설문 필드
            "dev_view_planned_tasks": pre.get("dev_view_planned_tasks", pre.get("q2_tasks", [])),
            "pre_q1_session_intent": pre.get("q1_intent", "Unlabeled_Background"),
            "pre_q2_task_types": pre.get("q2_tasks", []),
            "pre_q3_offline_tools": pre.get("q3_offline", []),
            "pre_q4_pre_condition": pre.get("q4_condition", ""),
            "post_is_pure_distraction_skip": post.get("is_pure_distraction_skip", False),
            "post_q5_focus_score": post.get("q5_focus", ""),
            "post_focus_timeline": post.get("focus_timeline", {}),
            "post_q6_labeled_gaps": post.get("q6_labeled_gaps", []),
            "post_window_intents": post.get("window_intents", []),
            "post_q7_stuck_level": post.get("q7_stuck", ""),
            "post_q8_post_fatigue": post.get("q8_fatigue", ""),
            "optional_memo": post.get("optional_memo", ""),
            "row_counts": counts,
        }

    # -----------------------------------------------------------------
    # 설문 힌트 스탬프 (시작 설문 -> 타이머 -> 역질문 추출 -> 종료 설문 저장)
    # -----------------------------------------------------------------

    def _append_hint_jsonl_locked(self, chunk_dir: str, payload: dict[str, Any]) -> None:
        if not os.path.isdir(chunk_dir):
            return
        jpath = os.path.join(chunk_dir, "5_survey_hints.jsonl")
        _set_file_writable(jpath)
        try:
            with open(jpath, "a", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def has_active_survey_hint(self) -> bool:
        with self._lock:
            return self._active_hint is not None

    def get_active_hint_status(self) -> dict[str, Any] | None:
        with self._lock:
            if self._active_hint is None:
                return None
            now_m = _now_mono_sec()
            elapsed = max(0.0, now_m - self._active_hint["start_mono"])
            target = self._active_hint["target_sec"]
            rem = max(0.0, target - elapsed) if target > 0 else None
            return {
                "hint_id": self._active_hint["hint_id"],
                "topic_label": self._active_hint["topic_label"],
                "elapsed_sec": elapsed,
                "remaining_sec": rem,
                "target_sec": target,
                "due_fired": self._survey_due_fired,
            }

    def start_survey_hint(self, pre_ans: dict[str, Any]) -> dict[str, Any]:
        """사용자가 [🎯 활동 시작 설문]을 제출했을 때 타임라인에 시작 스탬프를 찍습니다."""
        now_m = _now_mono_sec()
        now_ns = _now_mono_ns()
        ep_ms = int(time.time() * 1000)

        minutes = float(pre_ans.get("minutes", 30.0))
        target_sec = minutes * 60.0 if minutes > 0 else 0.0
        tasks = pre_ans.get("q2_tasks", [])
        topic_short = ", ".join(t.split(" ", 1)[-1] for t in tasks[:2]) or "활동"

        with self._lock:
            if self._paused:
                self.resume()
            if self._gap_tracker is not None:
                self._gap_tracker.reset_anchor(now_m, now_ns)
            curr_dir = self._writer.session_dir if self._writer else ""
            hint_id = f"hint_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
            self._active_hint = {
                "hint_id": hint_id,
                "topic_label": topic_short,
                "start_mono": now_m,
                "start_mono_ns": now_ns,
                "start_epoch_ms": ep_ms,
                "start_wall": datetime.now().strftime("%H:%M:%S"),
                "target_sec": target_sec,
                "pre_ans": pre_ans,
                "involved_chunks": [curr_dir] if curr_dir else [],
            }
            self._survey_due_fired = False
            if curr_dir:
                self._append_hint_jsonl_locked(
                    curr_dir,
                    {
                        "event": "pre_survey_started",
                        "hint_id": hint_id,
                        "start_epoch_ms": ep_ms,
                        "start_mono_ns": now_ns,
                        "target_sec": target_sec,
                        "pre_survey": pre_ans,
                    },
                )
            return dict(self._active_hint)

    def prepare_post_survey_payload(self) -> dict[str, Any] | None:
        """종료 설문 팝업 오픈 직전, 현재까지 쌓인 청크들을 플러시하고 무입력·다목적 창을 추출합니다."""
        with self._lock:
            if self._active_hint is None:
                return None
            if self._writer is not None:
                self._writer.flush_all()
            hint = dict(self._active_hint)
            chunk_dirs = [d for d in hint.get("involved_chunks", []) if os.path.isdir(d)]
            now_m = _now_mono_sec()
            now_ns = _now_mono_ns()
            dur_sec = max(1.0, now_m - float(hint["start_mono"]))
            elapsed_min = round(dur_sec / 60.0, 1)
            raw_gaps, raw_bms = (
                self._gap_tracker.snapshot_since(int(hint["start_mono_ns"]), now_m, now_ns)
                if self._gap_tracker
                else ([], [])
            )
            counts = dict(self._writer.counts) if self._writer else {}

        primary_dir = chunk_dirs[-1] if chunk_dirs else self.chunks_root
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

        return {
            "hint_id": hint["hint_id"],
            "topic_label": hint["topic_label"],
            "elapsed_min": elapsed_min,
            "row_counts": counts,
            "detected_gaps": detected_gaps,
            "ambiguous_windows": ambiguous_windows,
            "is_distraction_planned": is_dist_planned,
            "end_mono_ns": now_ns,
            "end_epoch_ms": int(time.time() * 1000),
        }

    def commit_post_survey(self, post_ans: dict[str, Any], end_mono_ns: int | None = None, end_epoch_ms: int | None = None) -> None:
        """종료 설문 응답을 관련 청크 전체에 기록하고, 보류(Pin)되어 있던 완료 청크를 업로드 큐로 해제합니다."""
        unpinned_ready: list[str] = []
        with self._lock:
            if self._active_hint is None:
                return
            hint = self._active_hint
            self._active_hint = None
            self._survey_due_fired = False

            e_ns = end_mono_ns or _now_mono_ns()
            e_ms = end_epoch_ms or int(time.time() * 1000)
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
                "post_survey": post_ans,
            }
            self.completed_surveys_count += 1
            if self._count_toward_total:
                span_sec = max(0.0, (int(e_ns) - int(hint["start_mono_ns"])) / 1_000_000_000.0)
                self.total_labeled_survey_sec += span_sec
            curr_dir = self._writer.session_dir if self._writer else ""

            for cdir in hint.get("involved_chunks", []):
                self._chunk_hints_map.setdefault(cdir, []).append(span_record)
                if os.path.isdir(cdir):
                    self._append_hint_jsonl_locked(cdir, span_record)
                    # 이미 마감된 이전 청크라면 0_session_meta.json에도 최신 설문 스탬프 반영 후 잠금 해제
                    meta_p = os.path.join(cdir, "0_session_meta.json")
                    if cdir != curr_dir and os.path.isfile(meta_p):
                        try:
                            _set_file_writable(meta_p)
                            with open(meta_p, "r", encoding="utf-8") as f:
                                m = json.load(f)
                            m["survey_hints"] = list(self._chunk_hints_map.get(cdir, []))
                            m["pre_q1_session_intent"] = hint["pre_ans"].get("q1_intent", "")
                            m["pre_q2_task_types"] = hint["pre_ans"].get("q2_tasks", [])
                            m["pre_q3_offline_tools"] = hint["pre_ans"].get("q3_offline", [])
                            m["pre_q4_pre_condition"] = hint["pre_ans"].get("q4_condition", "")
                            m["post_q5_focus_score"] = post_ans.get("q5_focus", "")
                            m["post_focus_timeline"] = post_ans.get("focus_timeline", {})
                            m["post_q6_labeled_gaps"] = post_ans.get("q6_labeled_gaps", [])
                            m["post_window_intents"] = post_ans.get("window_intents", [])
                            m["post_q8_post_fatigue"] = post_ans.get("q8_fatigue", "")
                            m["optional_memo"] = post_ans.get("optional_memo", "")
                            with open(meta_p, "w", encoding="utf-8") as f:
                                json.dump(m, f, ensure_ascii=False, indent=2)
                            _set_file_readonly(meta_p)
                        except Exception:
                            pass
                    if cdir in self._pinned_completed_chunks:
                        self._pinned_completed_chunks.discard(cdir)
                        unpinned_ready.append(cdir)

        if self.on_chunk_ready_cb:
            for ready_dir in unpinned_ready:
                self.on_chunk_ready_cb(ready_dir)

    def cancel_active_survey_hint(self) -> None:
        unpinned_ready: list[str] = []
        with self._lock:
            if self._active_hint is None:
                return
            inv = self._active_hint.get("involved_chunks", [])
            self._active_hint = None
            self._survey_due_fired = False
            for cdir in inv:
                if cdir in self._pinned_completed_chunks:
                    self._pinned_completed_chunks.discard(cdir)
                    unpinned_ready.append(cdir)
        if self.on_chunk_ready_cb:
            for rdir in unpinned_ready:
                self.on_chunk_ready_cb(rdir)

    # -----------------------------------------------------------------
    # 메인 백그라운드 루프 (0.25s 창 감지 · 2.5s 텔레메트리 · 30m 청크 회전)
    # -----------------------------------------------------------------

    def _background_loop(self) -> None:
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

            if self._count_toward_total:
                self.total_collected_sec += dt

            # 2) 설문 타이머 만료 알림 콜백 (1회 트리거)
            due_payload: dict[str, Any] | None = None
            with self._lock:
                if (
                    self._active_hint is not None
                    and not self._survey_due_fired
                    and self._active_hint["target_sec"] > 0
                    and (now_m - self._active_hint["start_mono"]) >= self._active_hint["target_sec"]
                ):
                    self._survey_due_fired = True
                    due_payload = dict(self._active_hint)

            if due_payload is not None and self.on_survey_timer_due_cb is not None:
                try:
                    self.on_survey_timer_due_cb(due_payload)
                except Exception:
                    pass

            # 3) 30분 롤링 청크 회전 체크
            ready_to_upload_dir: str | None = None
            with self._lock:
                if self._writer is not None and (now_m - self._chunk_start_mono) >= self.chunk_seconds:
                    finished = self._finalize_current_chunk_locked(ended_by="chunk_rotate")
                    self._open_new_chunk_locked(initial=False)
                    prev_ctx = None
                    if finished:
                        if self._active_hint is not None and finished in self._active_hint.get("involved_chunks", []):
                            # 설문 역질문 추출 전까지 로컬 보존 (Pin)
                            self._pinned_completed_chunks.add(finished)
                        else:
                            ready_to_upload_dir = finished

            if ready_to_upload_dir and self.on_chunk_ready_cb:
                threading.Thread(
                    target=self.on_chunk_ready_cb, args=(ready_to_upload_dir,), daemon=True
                ).start()

            # 4) 창 컨텍스트 및 텔레메트리 수집 (설문 팝업 오픈 중에는 스킵)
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

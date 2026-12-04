#!/usr/bin/env python3
"""
공부시간 측정 AI 앱 (v2) — 맥·윈도우 100% 공통 99컬럼 순수 1차 로우데이터 수집기 (raw_activity_logger_V2.py)

특징:
  1) 4개 시계열 CSV(키보드 12컬럼, 마우스 20컬럼, 활성창·탭·Z스택 30컬럼, 시스템 동적 상태 37컬럼 = 총 99컬럼)
     + 세션 메타/회고 JSON(0_session_meta.json) 순수 로우데이터 수집
  2) 보기 선택형 시작/종료 설문 팝업 포함 (다목적 창 Top 3 · 30초~5분 순수 무입력 최신 3건 원클릭 라벨링)
  3) 이벤트 드리븐(CGEventTap 읽기 전용) + 메모리 배치 플러시로 CPU 점유율 1% 미만 유지
     (권한 미허용 환경에서도 죽지 않고 하드웨어 상태 폴링 엔진으로 자동 폴백)

실행 방법:
  python3 src/collector/raw_activity_logger_V2.py
  python3 src/collector/raw_activity_logger_V2.py -m 50
  python3 src/collector/raw_activity_logger_V2.py --no-gui
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import (
    CFUNCTYPE,
    c_bool,
    c_char_p,
    c_double,
    c_float,
    c_int32,
    c_int64,
    c_uint16,
    c_uint32,
    c_uint64,
    c_void_p,
)
from datetime import datetime
import os
import platform
import subprocess
import sys
import threading
import time
from typing import Any

# 로컬 모듈 임포트 경로 보정
COLLECTOR_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(COLLECTOR_DIR, "..", ".."))
if COLLECTOR_DIR not in sys.path:
    sys.path.insert(0, COLLECTOR_DIR)

from mac_context_telemetry import CGPoint, MacNativeContextAndTelemetry
from post_session_extractor import extract_ambiguous_windows, extract_survey_idle_gaps
from schema_v2 import (
    MultiStreamBatchWriter,
    build_safe_session_id,
    classify_keycode,
    normalize_mod_mask_macos,
    sanitize_folder_tag,
    save_session_meta_and_index,
)
from session_survey_ui import (
    play_completion_alarm,
    run_post_session_survey,
    run_pre_session_survey,
)

RAW_DATA_ROOT = os.path.join(PROJECT_ROOT, "data", "raw")
IDLE_GAP_THRESHOLD_SEC = 30.0  # 종료 후 Q6 역질문 대상 최소 무입력 시간(초, 30초 미만은 흡수)
TELEMETRY_INTERVAL_SEC = 2.5   # 내부 동적 텔레메트리 스냅샷 주기(초)
WINDOW_CHECK_INTERVAL_SEC = 0.25  # 창/탭/Z-Order 변동 감지 주기(초)

# macOS CGEvent 상수 (CoreGraphics/CGEventTypes.h 기준)
K_LEFT_DOWN = 1
K_LEFT_UP = 2
K_RIGHT_DOWN = 3
K_RIGHT_UP = 4
K_MOUSE_MOVED = 5
K_LEFT_DRAG = 6
K_RIGHT_DRAG = 7
K_MOUSE_ENTERED = 8
K_MOUSE_EXITED = 9
K_KEY_DOWN = 10
K_KEY_UP = 11
K_FLAGS_CHANGED = 12
K_SYS_DEFINED = 14
K_ROTATE = 18
K_SCROLL_WHEEL = 22
K_TABLET_POINTER = 23
K_TABLET_PROXIMITY = 24
K_OTHER_DOWN = 25
K_OTHER_UP = 26
K_OTHER_DRAG = 27
K_GESTURE = 29
K_MAGNIFY = 30
K_SWIPE = 31
K_SMART_ZOOM = 32
K_TAP_DISABLED_TIMEOUT = 0xFFFFFFFE

# CGEventField 상수 (순수 C CoreGraphics 전용 — NSEvent/ObjC 예외 원천 차단)
F_MOUSE_EVENT_NUMBER = 0
F_MOUSE_CLICK_STATE = 1
F_MOUSE_PRESSURE = 2
F_MOUSE_BUTTON_NUMBER = 3
F_MOUSE_DELTA_X = 4
F_MOUSE_DELTA_Y = 5
F_MOUSE_SUBTYPE = 7
F_KB_AUTOREPEAT = 8
F_KB_KEYCODE = 9
F_KB_TYPE = 10
F_SCROLL_LINE_DY = 11
F_SCROLL_LINE_DX = 12
F_TARGET_PID = 40
F_SYS_SUBTYPE = 83
F_SCROLL_IS_CONTINUOUS = 88
F_WINDOW_UNDER_POINTER = 91
F_SCROLL_PX_DY = 96
F_SCROLL_PX_DX = 97
F_SCROLL_PHASE = 99
F_GESTURE_HID_TYPE = 110
F_GESTURE_ZOOM_VALUE = 113
F_GESTURE_ROTATE_VALUE = 114
F_GESTURE_SWIPE_VALUE = 116
F_MOMENTUM_PHASE = 123
F_GESTURE_STAGE_PRESSURE = 133
F_GESTURE_STAGE = 134
F_SYS_DATA1 = 149

MOUSE_EVENT_NAMES = {
    K_MOUSE_MOVED: "move",
    K_LEFT_DOWN: "left_down",
    K_LEFT_UP: "left_up",
    K_LEFT_DRAG: "left_drag",
    K_RIGHT_DOWN: "right_down",
    K_RIGHT_UP: "right_up",
    K_RIGHT_DRAG: "right_drag",
    K_OTHER_DOWN: "other_down",
    K_OTHER_UP: "other_up",
    K_OTHER_DRAG: "other_drag",
    K_MOUSE_ENTERED: "ui_entered",
    K_MOUSE_EXITED: "ui_exited",
    K_SCROLL_WHEEL: "scroll",
    K_GESTURE: "gesture",
    K_MAGNIFY: "magnify",
    K_ROTATE: "rotate",
    K_SWIPE: "swipe",
    K_SMART_ZOOM: "smart_zoom",
    K_TABLET_POINTER: "tablet_point",
    K_TABLET_PROXIMITY: "tablet_proximity",
}

MEDIA_KEY_CODES = {
    0: "VolUp",
    1: "VolDown",
    2: "BrightUp",
    3: "BrightDown",
    7: "Mute",
    16: "PlayPause",
    17: "Next",
    18: "Prev",
    19: "FastForward",
    20: "Rewind",
}


def _get_hardware_meta() -> tuple[str, float]:
    chip = platform.processor() or "Apple Silicon"
    ram_gb = 8.0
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
    return chip, ram_gb


class IdleAndBookmarkTracker:
    """
    측정 중 발생하는 25초 이상 무입력 구간과 실시간 북마크(Ctrl+Opt+Cmd+B)를 추적하여
    종료 팝업 Q6에서 클릭 한 번으로 정답 라벨을 매길 수 있게 합니다.
    """

    def __init__(self, start_mono: float):
        self._lock = threading.Lock()
        self.last_input_mono = start_mono
        self.last_input_ns = time.monotonic_ns()
        self.last_input_wall = datetime.now().strftime("%H:%M:%S")
        self.curr_app = "Unknown"
        self.curr_title = ""
        self.idle_gaps: list[dict[str, Any]] = []
        self.bookmarks: list[dict[str, Any]] = []

    def update_active_window(self, app_name: str, title: str) -> None:
        with self._lock:
            self.curr_app = app_name
            self.curr_title = title

    def mark_human_input(self, now_mono: float, now_ns: int) -> None:
        now_wall = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            gap_sec = now_mono - self.last_input_mono
            if gap_sec >= IDLE_GAP_THRESHOLD_SEC:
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
        print(f"  📌 [{now_wall}] 실시간 북마크 기록됨! (종료 후 Q6에서 라벨 선택 가능)")
        if os.path.exists("/System/Library/Sounds/Tink.aiff"):
            subprocess.Popen(
                ["/usr/bin/afplay", "/System/Library/Sounds/Tink.aiff"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    def finalize_raw_records(self, end_mono: float, end_ns: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        self.mark_human_input(end_mono, end_ns)
        with self._lock:
            return list(self.idle_gaps), list(self.bookmarks)


class RawInputCaptureEngine:
    """
    1순위: CGEventTap (읽기 전용 ListenOnly) 커널 콜백으로 나노초 단위 전수 이벤트 수집
    2순위: 권한 미부여 시 CGEventSource 상태 비교 폴백으로 무중단 수집
    """

    def __init__(
        self,
        writer: MultiStreamBatchWriter,
        ctx_engine: MacNativeContextAndTelemetry,
        gap_tracker: IdleAndBookmarkTracker,
    ):
        self.writer = writer
        self.ctx_engine = ctx_engine
        self.gap_tracker = gap_tracker

        self.cg = ctx_engine.cg
        self.cf = ctx_engine.cf

        self._running = False
        self._paused = False
        self._should_skip_cb = None
        self._saw_native_key_event = False
        self._thread: threading.Thread | None = None
        self._kb_supp_thread: threading.Thread | None = None
        self._runloop_ref: c_void_p | None = None
        self._tap_port: c_void_p | None = None
        self.mode_name = "CGEventTap_ListenOnly"
        self._front_pid = 0

        self._setup_event_signatures()

    def set_writer(self, writer: MultiStreamBatchWriter) -> None:
        self.writer = writer

    def set_paused(self, paused: bool) -> None:
        self._paused = paused

    def set_should_skip_cb(self, cb: Any) -> None:
        self._should_skip_cb = cb

    def set_front_pid(self, pid: int) -> None:
        self._front_pid = pid

    def _setup_event_signatures(self) -> None:
        self._TAP_CALLBACK_TYPE = CFUNCTYPE(
            c_void_p, c_void_p, c_uint32, c_void_p, c_void_p
        )
        self.cg.CGEventTapCreate.argtypes = [
            c_uint32,
            c_uint32,
            c_uint32,
            c_uint64,
            self._TAP_CALLBACK_TYPE,
            c_void_p,
        ]
        self.cg.CGEventTapCreate.restype = c_void_p
        self.cg.CGEventTapEnable.argtypes = [c_void_p, c_bool]
        self.cg.CGEventGetTimestamp.argtypes = [c_void_p]
        self.cg.CGEventGetTimestamp.restype = c_uint64
        self.cg.CGEventGetLocation.argtypes = [c_void_p]
        self.cg.CGEventGetLocation.restype = CGPoint
        self.cg.CGEventGetFlags.argtypes = [c_void_p]
        self.cg.CGEventGetFlags.restype = c_uint64
        self.cg.CGEventGetIntegerValueField.argtypes = [c_void_p, c_uint32]
        self.cg.CGEventGetIntegerValueField.restype = c_int64
        self.cg.CGEventGetDoubleValueField.argtypes = [c_void_p, c_uint32]
        self.cg.CGEventGetDoubleValueField.restype = c_double

        if hasattr(self.cg, "CGPreflightListenEventAccess"):
            self.cg.CGPreflightListenEventAccess.argtypes = []
            self.cg.CGPreflightListenEventAccess.restype = c_bool

        # 폴백용 시그니처
        self.cg.CGEventCreate.argtypes = [c_void_p]
        self.cg.CGEventCreate.restype = c_void_p
        self.cg.CGEventSourceCounterForEventType.argtypes = [c_int32, c_uint32]
        self.cg.CGEventSourceCounterForEventType.restype = c_uint32
        self.cg.CGEventSourceKeyState.argtypes = [c_int32, c_uint16]
        self.cg.CGEventSourceKeyState.restype = c_bool
        self.cg.CGEventSourceButtonState.argtypes = [c_int32, c_uint32]
        self.cg.CGEventSourceButtonState.restype = c_bool
        self.cg.CGEventSourceFlagsState.argtypes = [c_int32]
        self.cg.CGEventSourceFlagsState.restype = c_uint64

        self.cf.CFMachPortCreateRunLoopSource.argtypes = [c_void_p, c_void_p, c_int64]
        self.cf.CFMachPortCreateRunLoopSource.restype = c_void_p
        self.cf.CFRunLoopGetCurrent.argtypes = []
        self.cf.CFRunLoopGetCurrent.restype = c_void_p
        self.cf.CFRunLoopAddSource.argtypes = [c_void_p, c_void_p, c_void_p]
        self.cf.CFRunLoopRun.argtypes = []
        self.cf.CFRunLoopStop.argtypes = [c_void_p]
        self._kCFRunLoopCommonModes = c_void_p.in_dll(self.cf, "kCFRunLoopCommonModes")

    def _has_listen_access(self) -> bool:
        if hasattr(self.cg, "CGPreflightListenEventAccess"):
            try:
                return bool(self.cg.CGPreflightListenEventAccess())
            except Exception:
                return True
        return True

    def start(self) -> None:
        self._running = True
        ready_evt = threading.Event()
        self._thread = threading.Thread(
            target=self._capture_worker, args=(ready_evt,), daemon=True
        )
        self._thread.start()
        ready_evt.wait(timeout=2.0)

    def stop(self) -> None:
        self._running = False
        if self._runloop_ref:
            try:
                self.cf.CFRunLoopStop(self._runloop_ref)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        if self._kb_supp_thread is not None:
            self._kb_supp_thread.join(timeout=1.0)

    def _capture_worker(self, ready_evt: threading.Event) -> None:
        watched_bits = (
            list(MOUSE_EVENT_NAMES.keys())
            + [K_KEY_DOWN, K_KEY_UP, K_FLAGS_CHANGED, K_SYS_DEFINED]
        )
        mask = 0
        for b in watched_bits:
            mask |= (1 << b)

        self._c_callback = self._TAP_CALLBACK_TYPE(self._on_cg_event)

        # kCGSessionEventTap=1, kCGHeadInsertEventTap=0, kCGEventTapOptionListenOnly=1
        tap = self.cg.CGEventTapCreate(1, 0, 1, mask, self._c_callback, None)
        if tap:
            self._tap_port = tap
            if not self._has_listen_access():
                self.mode_name = "CGEventTap_Mouse+KB_Hybrid"
                self._kb_supp_thread = threading.Thread(
                    target=self._kb_supplement_loop, daemon=True
                )
                self._kb_supp_thread.start()
            else:
                self.mode_name = "CGEventTap_ListenOnly"
            src = self.cf.CFMachPortCreateRunLoopSource(None, tap, 0)
            rl = self.cf.CFRunLoopGetCurrent()
            self._runloop_ref = rl
            self.cf.CFRunLoopAddSource(rl, src, self._kCFRunLoopCommonModes)
            self.cg.CGEventTapEnable(tap, True)
            ready_evt.set()
            self.cf.CFRunLoopRun()
            self.cf.CFRelease(src)
            self.cf.CFRelease(tap)
        else:
            self.mode_name = "CGEventSource_Fallback"
            ready_evt.set()
            self._fallback_poll_loop()

    def _on_cg_event(
        self, _proxy: c_void_p, ev_type: int, event: c_void_p, _refcon: c_void_p
    ) -> c_void_p:
        if ev_type in (K_TAP_DISABLED_TIMEOUT, 0xFFFFFFFF) and self._tap_port:
            self.cg.CGEventTapEnable(self._tap_port, True)
            return event
        if not event or not self._running or self._paused:
            return event
        if self._should_skip_cb is not None and self._should_skip_cb(self._front_pid):
            return event

        try:
            ts_ns = int(self.cg.CGEventGetTimestamp(event)) or time.monotonic_ns()
            ep_ms = int(time.time() * 1000)
            now_mono = time.monotonic()
            flags = int(self.cg.CGEventGetFlags(event))

            # 1) 키보드 이벤트 (KeyDown / KeyUp / FlagsChanged) — 순수 C CoreGraphics
            if ev_type in (K_KEY_DOWN, K_KEY_UP, K_FLAGS_CHANGED):
                if ev_type in (K_KEY_DOWN, K_KEY_UP):
                    self._saw_native_key_event = True
                keycode = int(self.cg.CGEventGetIntegerValueField(event, F_KB_KEYCODE))
                autorep = (
                    int(self.cg.CGEventGetIntegerValueField(event, F_KB_AUTOREPEAT))
                    if ev_type == K_KEY_DOWN
                    else 0
                )
                kb_hw = int(self.cg.CGEventGetIntegerValueField(event, F_KB_TYPE))
                t_pid = int(self.cg.CGEventGetIntegerValueField(event, F_TARGET_PID)) or self._front_pid
                is_sec = self.ctx_engine.cached_secure_input
                caps_on = 1 if (flags & 0x00010000) else 0
                ime = self.ctx_engine.cached_ime

                mod_mask = normalize_mod_mask_macos(flags)

                # 실시간 북마크 단축키 감지: Ctrl + Option + Cmd + B (keycode 11)
                req_mods = 0x00040000 | 0x00080000 | 0x00100000
                if ev_type == K_KEY_DOWN and keycode == 11 and (flags & req_mods) == req_mods:
                    self.gap_tracker.add_live_bookmark(ts_ns)
                    self.writer.push_keyboard(
                        [
                            ts_ns,
                            ep_ms,
                            "live_bookmark",
                            "Bookmark_Shortcut",
                            "L_bot",
                            0,
                            mod_mask,
                            caps_on,
                            ime,
                            kb_hw,
                            is_sec,
                            t_pid,
                        ]
                    )
                    return event

                ev_name = (
                    "key_down"
                    if ev_type == K_KEY_DOWN
                    else ("key_up" if ev_type == K_KEY_UP else "flags_changed")
                )
                tok, zone = classify_keycode(keycode, flags, is_sec)
                self.gap_tracker.mark_human_input(now_mono, ts_ns)
                self.writer.push_keyboard(
                    [ts_ns, ep_ms, ev_name, tok, zone, autorep, mod_mask, caps_on, ime, kb_hw, is_sec, t_pid]
                )
                return event

            # 2) 시스템 미디어 특수키 (NSSystemDefined subtype == 8) — 순수 C 필드(83, 149) 조회
            if ev_type == K_SYS_DEFINED:
                subtype = int(self.cg.CGEventGetIntegerValueField(event, F_SYS_SUBTYPE))
                if subtype == 8:
                    data1 = int(self.cg.CGEventGetIntegerValueField(event, F_SYS_DATA1))
                    key_id = (data1 & 0xFFFF0000) >> 16
                    key_state_byte = (data1 & 0xFF00) >> 8
                    is_down = key_state_byte == 0x0A
                    is_up = key_state_byte == 0x0B
                    if (is_down or is_up) and key_id in MEDIA_KEY_CODES:
                        m_tok = MEDIA_KEY_CODES[key_id]
                        m_ev = "media_down" if is_down else "media_up"
                        self.gap_tracker.mark_human_input(now_mono, ts_ns)
                        self.writer.push_keyboard(
                            [
                                ts_ns,
                                ep_ms,
                                m_ev,
                                m_tok,
                                "Media",
                                0,
                                normalize_mod_mask_macos(flags),
                                1 if (flags & 0x00010000) else 0,
                                self.ctx_engine.cached_ime,
                                0,
                                self.ctx_engine.cached_secure_input,
                                self._front_pid,
                            ]
                        )
                return event

            # 3) 마우스 · 트랙패드 · 스크롤 · 멀티터치 제스처 전수 기록 — 순수 C CoreGraphics
            if ev_type in MOUSE_EVENT_NAMES:
                ev_name = MOUSE_EVENT_NAMES[ev_type]
                pt = self.cg.CGEventGetLocation(event)
                cx = round(float(pt.x), 2)
                cy = round(float(pt.y), 2)

                raw_dx = round(float(self.cg.CGEventGetDoubleValueField(event, F_MOUSE_DELTA_X)), 2)
                raw_dy = round(float(self.cg.CGEventGetDoubleValueField(event, F_MOUSE_DELTA_Y)), 2)

                is_btn_ev = ev_type in (
                    K_LEFT_DOWN,
                    K_LEFT_UP,
                    K_LEFT_DRAG,
                    K_RIGHT_DOWN,
                    K_RIGHT_UP,
                    K_RIGHT_DRAG,
                    K_OTHER_DOWN,
                    K_OTHER_UP,
                    K_OTHER_DRAG,
                )
                if is_btn_ev:
                    btn_num = int(self.cg.CGEventGetIntegerValueField(event, F_MOUSE_BUTTON_NUMBER))
                    click_st = int(self.cg.CGEventGetIntegerValueField(event, F_MOUSE_CLICK_STATE))
                    seq_num = int(self.cg.CGEventGetIntegerValueField(event, F_MOUSE_EVENT_NUMBER))
                else:
                    btn_num = -1
                    click_st = 0
                    seq_num = 0

                pressure = round(
                    float(self.cg.CGEventGetDoubleValueField(event, F_MOUSE_PRESSURE)), 3
                )
                ptr_subtype = int(self.cg.CGEventGetIntegerValueField(event, F_MOUSE_SUBTYPE))
                win_under = int(
                    self.cg.CGEventGetIntegerValueField(event, F_WINDOW_UNDER_POINTER)
                )
                if win_under == 0 or self.ctx_engine.is_passthrough_window_id(win_under):
                    win_under = self.ctx_engine.resolve_window_under_point(cx, cy)

                c_shape = self.ctx_engine.cached_cursor_shape

                scroll_px_dy = 0.0
                scroll_px_dx = 0.0
                scroll_ln_dy = 0
                scroll_ln_dx = 0
                scroll_unit_type = 0
                m_phase = 0

                if ev_type == K_SCROLL_WHEEL:
                    scroll_px_dy = round(
                        float(self.cg.CGEventGetDoubleValueField(event, F_SCROLL_PX_DY)), 2
                    )
                    scroll_px_dx = round(
                        float(self.cg.CGEventGetDoubleValueField(event, F_SCROLL_PX_DX)), 2
                    )
                    scroll_ln_dy = int(self.cg.CGEventGetIntegerValueField(event, F_SCROLL_LINE_DY))
                    scroll_ln_dx = int(self.cg.CGEventGetIntegerValueField(event, F_SCROLL_LINE_DX))
                    scroll_unit_type = int(
                        self.cg.CGEventGetIntegerValueField(event, F_SCROLL_IS_CONTINUOUS)
                    )
                    m_phase = int(self.cg.CGEventGetIntegerValueField(event, F_MOMENTUM_PHASE))

                elif ev_type in (K_GESTURE, K_MAGNIFY, K_ROTATE, K_SWIPE, K_SMART_ZOOM):
                    hid_type = int(self.cg.CGEventGetIntegerValueField(event, F_GESTURE_HID_TYPE))
                    stage_raw = int(self.cg.CGEventGetIntegerValueField(event, F_GESTURE_STAGE))
                    if ev_type == K_MAGNIFY or hid_type == 8:
                        ev_name = "magnify"
                    elif ev_type == K_ROTATE or hid_type == 5:
                        ev_name = "rotate"
                    elif ev_type == K_SWIPE or hid_type in (7, 11):
                        ev_name = "swipe"
                    elif ev_type == K_SMART_ZOOM or hid_type == 22:
                        ev_name = "smart_zoom"
                    elif stage_raw > 0 or hid_type in (32, 33):
                        ev_name = "pressure"
                        st_press = round(
                            float(self.cg.CGEventGetDoubleValueField(event, F_GESTURE_STAGE_PRESSURE)),
                            3,
                        )
                        if st_press > 0.0:
                            pressure = st_press
                    else:
                        # 빈 제스처 시작/종료 래퍼 이벤트는 스킵
                        return event

                # 관성 주행(momentum_phase > 0)은 손을 뗀 뒤 굴러가는 상태이므로 무입력 타이머 리셋에서 제외!
                if m_phase == 0 and ev_type not in (K_MOUSE_ENTERED, K_MOUSE_EXITED):
                    self.gap_tracker.mark_human_input(now_mono, ts_ns)

                self.writer.push_mouse(
                    [
                        ts_ns,
                        ep_ms,
                        ev_name,
                        cx,
                        cy,
                        raw_dx,
                        raw_dy,
                        btn_num,
                        click_st,
                        seq_num,
                        pressure,
                        ptr_subtype,
                        scroll_unit_type,
                        c_shape,
                        win_under,
                        normalize_mod_mask_macos(flags),
                        scroll_px_dy,
                        scroll_px_dx,
                        scroll_ln_dy,
                        scroll_ln_dx,
                    ]
                )
        except Exception:
            pass
        return event

    def _kb_supplement_loop(self) -> None:
        """입력 모니터링 미허용으로 CGEventTap에서 키 이벤트만 빠질 때 자동 보완합니다."""
        prev_down = self._cnt(K_KEY_DOWN)
        prev_up = self._cnt(K_KEY_UP)
        while self._running and not self._saw_native_key_event:
            time.sleep(0.012)
            if self._saw_native_key_event:
                break
            if self._paused or (self._should_skip_cb is not None and self._should_skip_cb(self._front_pid)):
                prev_down = self._cnt(K_KEY_DOWN)
                prev_up = self._cnt(K_KEY_UP)
                continue
            now_mono = time.monotonic()
            ts_ns = time.monotonic_ns()
            ep_ms = int(time.time() * 1000)
            flags = int(self.cg.CGEventSourceFlagsState(1))
            is_sec = self.ctx_engine.cached_secure_input

            for t, prev_val_attr in ((K_KEY_DOWN, "down"), (K_KEY_UP, "up")):
                c = self._cnt(t)
                prev_v = prev_down if prev_val_attr == "down" else prev_up
                if c <= prev_v:
                    continue
                if prev_val_attr == "down":
                    prev_down = c
                else:
                    prev_up = c

                tok, zone = ("ALPHA", "Other")
                if t == K_KEY_DOWN:
                    for kc in (36, 76, 48, 49, 51, 117, 53, 123, 124, 125, 126):
                        if self.cg.CGEventSourceKeyState(1, kc):
                            tok, zone = classify_keycode(kc, flags, is_sec)
                            break
                    else:
                        if flags & (0x00100000 | 0x00040000):
                            for kc in (8, 7, 9, 1, 6, 3, 0, 17, 13, 15):
                                if self.cg.CGEventSourceKeyState(1, kc):
                                    tok, zone = classify_keycode(kc, flags, is_sec)
                                    break
                            else:
                                tok, zone = ("Primary_Other", "Other")
                if is_sec:
                    tok, zone = ("SECURE_MASKED", "Masked")
                self.gap_tracker.mark_human_input(now_mono, ts_ns)
                self.writer.push_keyboard(
                    [
                        ts_ns,
                        ep_ms,
                        "key_down" if t == K_KEY_DOWN else "key_up",
                        tok,
                        zone,
                        0,
                        normalize_mod_mask_macos(flags),
                        1 if (flags & 0x00010000) else 0,
                        self.ctx_engine.cached_ime,
                        0,
                        is_sec,
                        self._front_pid,
                    ]
                )

    # =================================================================
    # 폴백 모드 (입력 모니터링 권한 미부여 시에도 죽지 않고 순차 로우데이터 기록)
    # =================================================================

    def _cnt(self, ev_type: int) -> int:
        return int(self.cg.CGEventSourceCounterForEventType(1, ev_type))

    def _pos(self) -> tuple[float, float]:
        ev = self.cg.CGEventCreate(None)
        if not ev:
            return (0.0, 0.0)
        pt = self.cg.CGEventGetLocation(ev)
        self.cf.CFRelease(ev)
        return (round(float(pt.x), 2), round(float(pt.y), 2))

    def _fallback_poll_loop(self) -> None:
        prev_pos = self._pos()
        prev_flags = int(self.cg.CGEventSourceFlagsState(1))
        watched_types = [
            K_LEFT_DOWN,
            K_LEFT_UP,
            K_RIGHT_DOWN,
            K_RIGHT_UP,
            K_OTHER_DOWN,
            K_OTHER_UP,
            K_SCROLL_WHEEL,
            K_MAGNIFY,
            K_ROTATE,
            K_SWIPE,
            K_KEY_DOWN,
            K_KEY_UP,
        ]
        prev_cnts = {t: self._cnt(t) for t in watched_types}

        while self._running:
            time.sleep(0.012)  # ~83Hz 경량 폴백
            if self._paused or (self._should_skip_cb is not None and self._should_skip_cb(self._front_pid)):
                prev_pos = self._pos()
                prev_flags = int(self.cg.CGEventSourceFlagsState(1))
                prev_cnts = {t: self._cnt(t) for t in watched_types}
                continue
            now_mono = time.monotonic()
            ts_ns = time.monotonic_ns()
            ep_ms = int(time.time() * 1000)
            flags = int(self.cg.CGEventSourceFlagsState(1))
            curr_pos = self._pos()

            dx = round(curr_pos[0] - prev_pos[0], 2)
            dy = round(curr_pos[1] - prev_pos[1], 2)
            if dx != 0.0 or dy != 0.0:
                left_on = bool(self.cg.CGEventSourceButtonState(1, 0))
                right_on = bool(self.cg.CGEventSourceButtonState(1, 1))
                ev_name = "left_drag" if left_on else ("right_drag" if right_on else "move")
                btn = 0 if left_on else (1 if right_on else -1)
                win_u = self.ctx_engine.resolve_window_under_point(curr_pos[0], curr_pos[1])
                self.gap_tracker.mark_human_input(now_mono, ts_ns)
                self.writer.push_mouse(
                    [
                        ts_ns,
                        ep_ms,
                        ev_name,
                        curr_pos[0],
                        curr_pos[1],
                        dx,
                        dy,
                        btn,
                        0,
                        0,
                        1.0 if btn >= 0 else 0.0,
                        0,
                        0,
                        self.ctx_engine.cached_cursor_shape,
                        win_u,
                        normalize_mod_mask_macos(flags),
                        0.0,
                        0.0,
                        0,
                        0,
                    ]
                )
                prev_pos = curr_pos

            if flags != prev_flags:
                is_sec = self.ctx_engine.cached_secure_input
                self.gap_tracker.mark_human_input(now_mono, ts_ns)
                self.writer.push_keyboard(
                    [
                        ts_ns,
                        ep_ms,
                        "flags_changed",
                        "Mod_Change",
                        "Mod_Key",
                        0,
                        normalize_mod_mask_macos(flags),
                        1 if (flags & 0x00010000) else 0,
                        self.ctx_engine.cached_ime,
                        0,
                        is_sec,
                        self._front_pid,
                    ]
                )
                prev_flags = flags

            for t in watched_types:
                c = self._cnt(t)
                diff = c - prev_cnts[t]
                if diff <= 0:
                    continue
                prev_cnts[t] = c
                self.gap_tracker.mark_human_input(now_mono, ts_ns)

                if t in (K_KEY_DOWN, K_KEY_UP):
                    is_sec = self.ctx_engine.cached_secure_input
                    tok, zone = ("ALPHA", "Other")
                    if t == K_KEY_DOWN:
                        for kc in (36, 76, 48, 49, 51, 117, 53, 123, 124, 125, 126):
                            if self.cg.CGEventSourceKeyState(1, kc):
                                tok, zone = classify_keycode(kc, flags, is_sec)
                                break
                        else:
                            if flags & (0x00100000 | 0x00040000):
                                for kc in (8, 7, 9, 1, 6, 3, 0, 17, 13, 15):
                                    if self.cg.CGEventSourceKeyState(1, kc):
                                        tok, zone = classify_keycode(kc, flags, is_sec)
                                        break
                                else:
                                    tok, zone = ("Primary_Other", "Other")
                    if is_sec:
                        tok, zone = ("SECURE_MASKED", "Masked")
                    self.writer.push_keyboard(
                        [
                            ts_ns,
                            ep_ms,
                            "key_down" if t == K_KEY_DOWN else "key_up",
                            tok,
                            zone,
                            0,
                            normalize_mod_mask_macos(flags),
                            1 if (flags & 0x00010000) else 0,
                            self.ctx_engine.cached_ime,
                            0,
                            is_sec,
                            self._front_pid,
                        ]
                    )
                else:
                    ev_name = MOUSE_EVENT_NAMES.get(t, "other_down")
                    btn = 0 if t in (K_LEFT_DOWN, K_LEFT_UP) else (1 if t in (K_RIGHT_DOWN, K_RIGHT_UP) else -1)
                    win_u = self.ctx_engine.resolve_window_under_point(curr_pos[0], curr_pos[1])
                    self.writer.push_mouse(
                        [
                            ts_ns,
                            ep_ms,
                            ev_name,
                            curr_pos[0],
                            curr_pos[1],
                            0.0,
                            0.0,
                            btn,
                            1 if btn >= 0 else 0,
                            0,
                            1.0 if btn >= 0 else 0.0,
                            0,
                            0,
                            self.ctx_engine.cached_cursor_shape,
                            win_u,
                            normalize_mod_mask_macos(flags),
                            0.0,
                            0.0,
                            1 if t == K_SCROLL_WHEEL else 0,
                            0,
                        ]
                    )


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


def main() -> None:
    if platform.system() != "Darwin":
        print("⚠️ 이 수집기는 현재 macOS 전용입니다.")
        return

    parser = argparse.ArgumentParser(
        description="공부시간 측정 AI 앱 v2 — 130+ 피처 순수 로우데이터 수집기"
    )
    parser.add_argument(
        "-m",
        "--minutes",
        type=float,
        default=None,
        help="측정 시간(분). 0 입력 시 무제한, 생략 시 팝업에서 선택",
    )
    parser.add_argument(
        "-t",
        "--tag",
        type=str,
        default=None,
        help="세션 폴더 보조 이름 태그",
    )
    parser.add_argument(
        "--no-gui",
        action="store_true",
        help="팝업 창 대신 터미널 번호 선택 모드로 실행",
    )
    parser.add_argument(
        "--skip-survey",
        action="store_true",
        help="대화형 설문 없이 기본값으로 즉시 측정 실행 (테스트용)",
    )
    args = parser.parse_args()

    print("=" * 78)
    print("🎯 [공부시간 측정 AI v2 — 130+ 로우데이터 & 8문항 보기 선택 수집기]")
    print("=" * 78)

    use_gui = not args.no_gui
    if args.skip_survey:
        pre_ans = {
            "minutes": args.minutes if args.minutes is not None else 1.0,
            "q1_intent": "📚 공부·본업 몰입 (Study)",
            "q2_tasks": ["💻 코딩하기"],
            "dev_view_planned_tasks": ["💻 코딩하기"],
            "q3_offline": ["없음 (PC 단독)"],
            "q4_condition": "🙂 보통",
            "custom_tag": args.tag or "자동테스트",
        }
    else:
        pre_ans = run_pre_session_survey(
            default_minutes=args.minutes,
            default_tag=args.tag,
            use_gui=use_gui,
        )
        if pre_ans.get("cancelled"):
            print("⏹️ 시작 세팅이 취소되어 수집기를 종료합니다.")
            return

    minutes = float(pre_ans["minutes"])
    measure_seconds = minutes * 60.0 if minutes > 0 else None

    # 폴더명 태그 생성: raw_YYYYMMDD_HHMMSS_<선택된작업> ("~~~선택된작업" 형태)
    task_short = "_".join(
        sanitize_folder_tag(t.split(" ", 1)[-1]) for t in pre_ans["q2_tasks"]
    )
    extra_tag = sanitize_folder_tag(pre_ans["custom_tag"]) if pre_ans.get("custom_tag") else ""
    topic_label = task_short + (f"_{extra_tag}" if extra_tag else "")

    now_dt = datetime.now()
    stamp = now_dt.strftime("%Y%m%d_%H%M%S")
    session_id = build_safe_session_id(stamp, topic_label)
    session_dir = os.path.join(RAW_DATA_ROOT, session_id)

    writer = MultiStreamBatchWriter(session_dir=session_dir, flush_interval_sec=3.0)
    ctx_engine = MacNativeContextAndTelemetry(workspace_dir=PROJECT_ROOT)

    start_mono = time.monotonic()
    start_mono_ns = time.monotonic_ns()
    start_epoch_ms = int(time.time() * 1000)
    start_date_str = now_dt.strftime("%Y-%m-%d")
    start_wall_str = now_dt.strftime("%H:%M:%S")

    gap_tracker = IdleAndBookmarkTracker(start_mono=start_mono)
    input_engine = RawInputCaptureEngine(writer, ctx_engine, gap_tracker)

    # 초기 컨텍스트 & 텔레메트리 1행 즉시 기록 (메인 스레드에서 UI 캐시 선행 갱신)
    ctx_engine.refresh_main_thread_ui_state(start_mono)
    prev_ctx = ctx_engine.capture_window_context()
    gap_tracker.update_active_window(prev_ctx["app_name"], prev_ctx["sanitized_title"])
    input_engine.set_front_pid(prev_ctx["pid"])
    writer.push_window(_ctx_dict_to_row(start_mono_ns, start_epoch_ms, "initial_snapshot", prev_ctx))
    writer.push_telemetry(ctx_engine.capture_system_telemetry(prev_ctx))
    writer.start()

    input_engine.start()

    dur_txt = f"{minutes:.1f}분 ({int(measure_seconds)}초)" if measure_seconds else "무제한 (Ctrl+C 종료)"
    print(f"• 세션 ID      : {session_id}")
    print(f"• Q1 대분류    : {pre_ans['q1_intent']}")
    print(f"• Q2 작업종류  : {', '.join(pre_ans['q2_tasks'])}")
    print(f"• Q3 보조도구  : {', '.join(pre_ans['q3_offline'])}")
    print(f"• Q4 컨디션    : {pre_ans['q4_condition']}")
    print(f"• 입력 수집기  : {input_engine.mode_name}")
    if input_engine.mode_name != "CGEventTap_ListenOnly":
        print(
            "  💡 [안내] 터미널/IDE에 '손쉬운 사용/입력 모니터링' 권한을 켜주시면 나노초 CGEventTap 모드로 자동 전환됩니다."
        )
    print(f"• 저장 폴더    : {session_dir}")
    print(f"• 측정 시간    : {dur_txt}")
    print("• 단축키       : [Ctrl + Option + Cmd + B] → 실시간 북마크 찍기 | [Ctrl + C] → 측정 안전 종료")
    print("=" * 78)

    end_mono_target = (start_mono + measure_seconds) if measure_seconds else None
    last_telemetry_mono = start_mono
    last_status_mono = start_mono
    ended_by = "timer"

    try:
        while True:
            now_m = time.monotonic()
            if end_mono_target is not None and now_m >= end_mono_target:
                break

            time.sleep(WINDOW_CHECK_INTERVAL_SEC)
            now_m = time.monotonic()
            now_ns = time.monotonic_ns()
            ep_ms = int(time.time() * 1000)

            ctx_engine.refresh_main_thread_ui_state(now_m)
            curr_ctx = ctx_engine.capture_window_context()
            input_engine.set_front_pid(curr_ctx["pid"])
            gap_tracker.update_active_window(curr_ctx["app_name"], curr_ctx["sanitized_title"])

            trig = _detect_window_trigger(prev_ctx, curr_ctx)
            if trig is not None:
                writer.push_window(_ctx_dict_to_row(now_ns, ep_ms, trig, curr_ctx))
                if trig in ("app_switch", "title_change"):
                    print(
                        f"  🪟 [{datetime.now().strftime('%H:%M:%S')}] {trig}: "
                        f"{curr_ctx['app_name']} | {curr_ctx['sanitized_title'][:42]}"
                    )
                prev_ctx = curr_ctx

            if (now_m - last_telemetry_mono) >= TELEMETRY_INTERVAL_SEC:
                writer.push_telemetry(ctx_engine.capture_system_telemetry(curr_ctx))
                last_telemetry_mono = now_m

            if (now_m - last_status_mono) >= 60.0:
                q_kb = writer.counts["keyboard"] + len(writer.queues["keyboard"])
                q_ms = writer.counts["mouse"] + len(writer.queues["mouse"])
                if end_mono_target is not None:
                    rem = max(0.0, (end_mono_target - now_m) / 60.0)
                    print(
                        f"⏱️ 진행 중... (남은 시간: {rem:.1f}분 | 키보드 {q_kb:,}행 · 마우스 {q_ms:,}행 | 현재: {curr_ctx['app_name']})"
                    )
                else:
                    elap = (now_m - start_mono) / 60.0
                    print(
                        f"⏱️ 진행 중... (경과: {elap:.1f}분 | 키보드 {q_kb:,}행 · 마우스 {q_ms:,}행 | 현재: {curr_ctx['app_name']})"
                    )
                last_status_mono = now_m

    except KeyboardInterrupt:
        ended_by = "manual_ctrl_c"
        print("\n⏹️ 사용자 요청(Ctrl+C)으로 측정을 마감하고 버퍼를 저장합니다...")

    # 수집 종료 및 최종 플러시
    input_engine.stop()
    end_mono = time.monotonic()
    end_ns = time.monotonic_ns()
    end_epoch_ms = int(time.time() * 1000)
    end_wall_str = datetime.now().strftime("%H:%M:%S")
    duration_sec = round(max(0.1, end_mono - start_mono), 2)
    elapsed_min = round(duration_sec / 60.0, 2)

    final_counts = writer.stop_and_finalize()
    raw_gaps, raw_bookmarks = gap_tracker.finalize_raw_records(end_mono, end_ns)
    detected_gaps = extract_survey_idle_gaps(
        session_dir=writer.session_dir,
        raw_idle_gaps=raw_gaps,
        bookmarks=raw_bookmarks,
        max_items=3,
    )
    ambiguous_windows = extract_ambiguous_windows(
        session_dir=writer.session_dir,
        end_mono_ns=end_ns,
        session_duration_sec=duration_sec,
        max_items=3,
    )
    is_distraction_planned = "딴짓" in pre_ans.get("q1_intent", "")

    print("\n" + "=" * 78)
    print(f"📊 로우데이터 파일 저장 완료! ({start_wall_str} ~ {end_wall_str}, {elapsed_min:.1f}분)")
    print(
        f"   • 1_keyboard_events.csv  : {final_counts['keyboard']:,} 행\n"
        f"   • 2_mouse_events.csv     : {final_counts['mouse']:,} 행\n"
        f"   • 3_window_context.csv   : {final_counts['window']:,} 행\n"
        f"   • 4_system_telemetry.csv : {final_counts['telemetry']:,} 행"
    )
    print("=" * 78)

    if args.skip_survey:
        post_ans = {
            "is_pure_distraction_skip": False,
            "q5_focus": "4. 🌊 안정적 집중 (75~89%)",
            "focus_timeline": {
                "mode": "auto_test",
                "stages": ["🌊 안정적 집중"],
                "avg_score_5pt": 4.0,
                "trajectory_str": "🌊 안정적 집중",
            },
            "q6_labeled_gaps": detected_gaps,
            "window_intents": [],
            "q7_stuck": "",
            "q8_fatigue": "😮‍💨 적당히 지침",
            "optional_memo": "자동 테스트 실행",
        }
    else:
        play_completion_alarm(
            topic=topic_label,
            elapsed_min=elapsed_min,
            by_timer=(ended_by == "timer"),
        )
        summary_payload = {
            "topic_label": topic_label,
            "elapsed_min": elapsed_min,
            "row_counts": final_counts,
            "detected_gaps": detected_gaps,
            "ambiguous_windows": ambiguous_windows,
            "is_distraction_planned": is_distraction_planned,
        }
        post_ans = run_post_session_survey(summary_payload=summary_payload, use_gui=use_gui)

    chip_model, ram_gb = _get_hardware_meta()
    tz_offset_min = int(round((datetime.now().astimezone().utcoffset().total_seconds()) / 60.0))

    meta_dict = {
        "session_id": os.path.basename(writer.session_dir),
        "custom_tag": pre_ans.get("custom_tag", ""),
        "os_platform": f"macOS-{platform.mac_ver()[0]}-{platform.machine()}",
        "cpu_chip_model": chip_model,
        "ram_total_gb": ram_gb,
        "timezone_offset_min": tz_offset_min,
        "date_str": start_date_str,
        "start_wall_time": start_wall_str,
        "end_wall_time": end_wall_str,
        "start_epoch_ms": start_epoch_ms,
        "start_mono_ns": start_mono_ns,
        "end_epoch_ms": end_epoch_ms,
        "duration_sec": duration_sec,
        "ended_by": ended_by,
        "capture_engine_mode": input_engine.mode_name,
        "dev_view_planned_tasks": pre_ans.get("dev_view_planned_tasks", pre_ans["q2_tasks"]),
        "pre_q1_session_intent": pre_ans["q1_intent"],
        "pre_q2_task_types": pre_ans["q2_tasks"],
        "pre_q3_offline_tools": pre_ans["q3_offline"],
        "pre_q4_pre_condition": pre_ans["q4_condition"],
        "post_is_pure_distraction_skip": post_ans.get("is_pure_distraction_skip", False),
        "post_q5_focus_score": post_ans["q5_focus"],
        "post_focus_timeline": post_ans.get("focus_timeline", {}),
        "post_q6_labeled_gaps": post_ans["q6_labeled_gaps"],
        "post_window_intents": post_ans.get("window_intents", []),
        "post_q7_stuck_level": post_ans.get("q7_stuck", ""),
        "post_q8_post_fatigue": post_ans["q8_fatigue"],
        "optional_memo": post_ans["optional_memo"],
        "row_counts": final_counts,
    }

    meta_path, index_path = save_session_meta_and_index(
        session_dir=writer.session_dir,
        meta_dict=meta_dict,
        raw_root_dir=RAW_DATA_ROOT,
    )

    print(f"✅ 0_session_meta.json 저장 완료 : {meta_path}")
    print(f"✅ 전체 세션 대장 누적 완료       : {index_path}")


if __name__ == "__main__":
    main()

"""
공부시간 측정 AI 앱 (v2) — Windows Raw Input API 기반 12컬럼 키보드 · 20컬럼 마우스 수집기
백신 키로거 오탐을 유발하는 WH_KEYBOARD_LL 대신 공식 Raw Input API(RIDEV_INPUTSINK)를 사용하여
나노초 타임스탬프(QueryPerformanceCounter), 기기 고유 ID(keyboard_hw_id), 하드웨어 델타(raw_dx/dy),
자동 연타(is_autorepeat) 상태기를 맥 수집기와 100% 동일한 규격으로 기록합니다.
"""

from __future__ import annotations

import ctypes
from ctypes import (
    POINTER,
    Structure,
    byref,
    c_int,
    c_int16,
    c_long,
    c_size_t,
    c_uint,
    c_uint16,
    c_uint32,
    c_void_p,
    c_wchar_p,
    sizeof,
)
import os
import sys
import threading
import time
from typing import Any, Callable

from schema_v2 import classify_vk_windows, normalize_mod_mask_windows

IS_WINDOWS = sys.platform == "win32"

WM_INPUT = 0x00FF
WM_DESTROY = 0x0002
WM_QUIT = 0x0012
RID_INPUT = 0x10000003
RIDEV_INPUTSINK = 0x00000100
RIM_TYPEMOUSE = 0
RIM_TYPEKEYBOARD = 1

# RAWMOUSE 버튼 플래그
RI_MOUSE_LEFT_BUTTON_DOWN = 0x0001
RI_MOUSE_LEFT_BUTTON_UP = 0x0002
RI_MOUSE_RIGHT_BUTTON_DOWN = 0x0004
RI_MOUSE_RIGHT_BUTTON_UP = 0x0008
RI_MOUSE_MIDDLE_BUTTON_DOWN = 0x0010
RI_MOUSE_MIDDLE_BUTTON_UP = 0x0020
RI_MOUSE_BUTTON_4_DOWN = 0x0040
RI_MOUSE_BUTTON_4_UP = 0x0080
RI_MOUSE_BUTTON_5_DOWN = 0x0100
RI_MOUSE_BUTTON_5_UP = 0x0200
RI_MOUSE_WHEEL = 0x0400
RI_MOUSE_HWHEEL = 0x0800


class POINT(Structure):
    _fields_ = [("x", c_long), ("y", c_long)]


class MSG(Structure):
    _fields_ = [
        ("hwnd", c_void_p),
        ("message", c_uint),
        ("wParam", c_size_t),
        ("lParam", c_size_t),
        ("time", c_uint32),
        ("pt", POINT),
    ]


class WNDCLASSEXW(Structure):
    _fields_ = [
        ("cbSize", c_uint),
        ("style", c_uint),
        ("lpfnWndProc", c_void_p),
        ("cbClsExtra", c_int),
        ("cbWndExtra", c_int),
        ("hInstance", c_void_p),
        ("hIcon", c_void_p),
        ("hCursor", c_void_p),
        ("hbrBackground", c_void_p),
        ("lpszMenuName", c_wchar_p),
        ("lpszClassName", c_wchar_p),
        ("hIconSm", c_void_p),
    ]


class RAWINPUTDEVICE(Structure):
    _fields_ = [
        ("usUsagePage", c_uint16),
        ("usUsage", c_uint16),
        ("dwFlags", c_uint32),
        ("hwndTarget", c_void_p),
    ]


class RAWINPUTHEADER(Structure):
    _fields_ = [
        ("dwType", c_uint32),
        ("dwSize", c_uint32),
        ("hDevice", c_void_p),
        ("wParam", c_size_t),
    ]


class RAWMOUSE(Structure):
    # C ABI 정렬 일치: usFlags(2) + 2바이트 자동 패딩 + ulButtons(4: 하위 16비트=ButtonFlags, 상위 16비트=ButtonData)
    _fields_ = [
        ("usFlags", c_uint16),
        ("ulButtons", c_uint32),
        ("ulRawButtons", c_uint32),
        ("lLastX", c_long),
        ("lLastY", c_long),
        ("ulExtraInformation", c_uint32),
    ]


class RAWKEYBOARD(Structure):
    _fields_ = [
        ("MakeCode", c_uint16),
        ("Flags", c_uint16),
        ("Reserved", c_uint16),
        ("VKey", c_uint16),
        ("Message", c_uint32),
        ("ExtraInformation", c_uint32),
    ]


class WinRawInputCaptureEngine:
    """
    Windows 메시지 전용 창(HWND_MESSAGE)에서 WM_INPUT을 수신하여
    1_keyboard_events.csv(12컬럼)와 2_mouse_events.csv(20컬럼)를 실시간 적재합니다.
    """

    def __init__(
        self,
        writer_getter: Callable[[], Any],
        ctx_engine: Any,
        gap_tracker: Any,
        should_skip_cb: Callable[[int], bool] | None = None,
    ):
        self._get_writer = writer_getter
        self.ctx_engine = ctx_engine
        self.gap_tracker = gap_tracker
        self._should_skip_cb = should_skip_cb

        self.mode_name = "Win32_RawInput_Sink"
        self._running = False
        self._paused = False
        self._front_pid = 0
        self._front_hwnd = 0
        self._front_ctx: dict[str, Any] = {}
        self._thread: threading.Thread | None = None
        self._thread_id: int = 0
        self._hwnd: int = 0

        self._pressed_keys: set[tuple[int, int]] = set()
        self._buttons_down: set[int] = set()
        self._click_seq = 0
        self._last_click_mono = 0.0
        self._last_click_pos = (0, 0)
        self._click_streak = 0
        self._prev_mod_mask = 0

    def set_paused(self, paused: bool) -> None:
        self._paused = paused
        if paused:
            self._pressed_keys.clear()
            self._buttons_down.clear()

    def set_front_context(self, ctx: dict[str, Any]) -> None:
        self._front_ctx = ctx
        self._front_pid = int(ctx.get("pid") or 0)
        self._front_hwnd = int(ctx.get("active_window_id") or 0)

    def set_front_pid(self, pid: int) -> None:
        self._front_pid = pid

    def start(self) -> None:
        if not IS_WINDOWS or self._running:
            return
        self._running = True
        ready_evt = threading.Event()
        self._thread = threading.Thread(target=self._win_loop, args=(ready_evt,), daemon=True)
        self._thread.start()
        ready_evt.wait(timeout=2.0)

    def stop(self) -> None:
        self._running = False
        if IS_WINDOWS and self._thread_id:
            try:
                u32 = ctypes.windll.user32
                u32.PostThreadMessageW.argtypes = [c_uint32, c_uint, c_size_t, c_size_t]
                u32.PostThreadMessageW.restype = c_int
                u32.PostThreadMessageW(c_uint32(self._thread_id), WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    @staticmethod
    def _setup_win32_signatures(u32: Any, k32: Any) -> None:
        k32.GetCurrentThreadId.argtypes = []
        k32.GetCurrentThreadId.restype = c_uint32
        k32.GetModuleHandleW.argtypes = [c_wchar_p]
        k32.GetModuleHandleW.restype = c_void_p
        k32.GetLastError.argtypes = []
        k32.GetLastError.restype = c_uint32

        u32.GetAsyncKeyState.argtypes = [c_int]
        u32.GetAsyncKeyState.restype = c_int16
        u32.GetKeyState.argtypes = [c_int]
        u32.GetKeyState.restype = c_int16
        u32.GetCursorPos.argtypes = [POINTER(POINT)]
        u32.GetCursorPos.restype = c_int

        u32.DefWindowProcW.argtypes = [c_void_p, c_uint, c_size_t, c_size_t]
        u32.DefWindowProcW.restype = c_size_t
        u32.GetRawInputData.argtypes = [c_void_p, c_uint, c_void_p, POINTER(c_uint), c_uint]
        u32.GetRawInputData.restype = c_uint
        u32.RegisterClassExW.argtypes = [POINTER(WNDCLASSEXW)]
        u32.RegisterClassExW.restype = c_uint16
        u32.UnregisterClassW.argtypes = [c_wchar_p, c_void_p]
        u32.UnregisterClassW.restype = c_int
        u32.CreateWindowExW.argtypes = [
            c_uint32,
            c_wchar_p,
            c_wchar_p,
            c_uint32,
            c_int,
            c_int,
            c_int,
            c_int,
            c_void_p,
            c_void_p,
            c_void_p,
            c_void_p,
        ]
        u32.CreateWindowExW.restype = c_void_p
        u32.RegisterRawInputDevices.argtypes = [POINTER(RAWINPUTDEVICE), c_uint, c_uint]
        u32.RegisterRawInputDevices.restype = c_int
        u32.GetMessageW.argtypes = [POINTER(MSG), c_void_p, c_uint, c_uint]
        u32.GetMessageW.restype = c_int
        u32.TranslateMessage.argtypes = [POINTER(MSG)]
        u32.TranslateMessage.restype = c_int
        u32.DispatchMessageW.argtypes = [POINTER(MSG)]
        u32.DispatchMessageW.restype = c_size_t
        u32.DestroyWindow.argtypes = [c_void_p]
        u32.DestroyWindow.restype = c_int
        u32.PostThreadMessageW.argtypes = [c_uint32, c_uint, c_size_t, c_size_t]
        u32.PostThreadMessageW.restype = c_int

    def _current_mod_mask_and_caps(self) -> tuple[int, int]:
        u32 = ctypes.windll.user32
        shift = bool(u32.GetAsyncKeyState(0x10) & 0x8000)
        ctrl = bool(u32.GetAsyncKeyState(0x11) & 0x8000)
        alt = bool(u32.GetAsyncKeyState(0x12) & 0x8000)
        win = bool(
            (u32.GetAsyncKeyState(0x5B) & 0x8000)
            or (u32.GetAsyncKeyState(0x5C) & 0x8000)
        )
        caps = 1 if (u32.GetKeyState(0x14) & 0x0001) else 0
        return (normalize_mod_mask_windows(shift, ctrl, alt, win), caps)

    def _handle_raw_keyboard(self, hdev: int, kb: RAWKEYBOARD) -> None:
        if self._paused:
            return
        target_pid = self._front_pid
        if self._should_skip_cb and self._should_skip_cb(target_pid):
            return

        vk = int(kb.VKey)
        if vk == 0xFF or vk == 0:
            return

        now_m = time.perf_counter()
        now_ns = time.perf_counter_ns()
        ep_ms = int(time.time() * 1000)

        is_up = bool(kb.Flags & 0x0001)
        e0 = 1 if (kb.Flags & 0x0002) else 0
        key_id = (int(kb.MakeCode), e0)

        mod_mask, caps_on = self._current_mod_mask_and_caps()

        # 실시간 북마크 단축키: Ctrl + Alt + Shift + B
        if not is_up and vk == ord("B") and (mod_mask & 7) == 7:
            if hasattr(self.gap_tracker, "add_live_bookmark"):
                self.gap_tracker.add_live_bookmark(now_ns)
            w = self._get_writer()
            if w is not None:
                w.push_keyboard(
                    [
                        now_ns,
                        ep_ms,
                        "live_bookmark",
                        "BOOKMARK",
                        "L_bot",
                        0,
                        mod_mask,
                        caps_on,
                        self.ctx_engine.get_ime_language(self._front_hwnd),
                        int(hdev) & 0xFFFF,
                        0,
                        target_pid,
                    ]
                )
            return

        is_autorepeat = 0
        if not is_up:
            if key_id in self._pressed_keys:
                is_autorepeat = 1
            else:
                self._pressed_keys.add(key_id)
        else:
            self._pressed_keys.discard(key_id)

        # 한/영 키 토글 추적 (VK_HANGUL=0x15 또는 우측 E0 Alt 단독)
        is_kr_ralt = vk == 0x15 or (vk in (0x12, 0xA5) and e0 == 1 and (mod_mask & 2) == 0)
        if not is_up and vk == 0x15:
            self.ctx_engine.notify_hangul_key_toggle()

        is_mod_only = vk in (0x10, 0x11, 0x12, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x5C)
        if is_mod_only and not is_kr_ralt:
            if mod_mask == self._prev_mod_mask:
                return
            self._prev_mod_mask = mod_mask
            evt_type = "flags_changed"
        else:
            evt_type = "key_up" if is_up else "key_down"

        is_sec = self.ctx_engine.is_secure_input_active(self._front_ctx)
        is_numpad_ent = (vk == 0x0D and e0 == 1)
        tok, zone = classify_vk_windows(
            vk_code=vk,
            mod_mask=mod_mask,
            is_secure=is_sec,
            is_kr_right_alt_hangul=is_kr_ralt,
            is_numpad_enter=is_numpad_ent,
        )
        ime_lang = self.ctx_engine.get_ime_language(self._front_hwnd)
        hw_id = int(hdev) & 0xFFFF

        if not is_up and not is_autorepeat:
            self.gap_tracker.mark_human_input(now_m, now_ns)

        w = self._get_writer()
        if w is not None:
            w.push_keyboard(
                [
                    now_ns,
                    ep_ms,
                    evt_type,
                    tok,
                    zone,
                    is_autorepeat,
                    mod_mask,
                    caps_on,
                    ime_lang,
                    hw_id,
                    is_sec,
                    target_pid,
                ]
            )

    def _handle_raw_mouse(self, ms: RAWMOUSE) -> None:
        if self._paused:
            return
        if self._should_skip_cb and self._should_skip_cb(self._front_pid):
            return

        now_m = time.perf_counter()
        now_ns = time.perf_counter_ns()
        ep_ms = int(time.time() * 1000)

        u32 = ctypes.windll.user32
        pt = POINT()
        u32.GetCursorPos(byref(pt))
        cx, cy = int(pt.x), int(pt.y)
        dx, dy = int(ms.lLastX), int(ms.lLastY)

        bflags = int(ms.ulButtons) & 0xFFFF
        bdata_raw = int(ms.ulButtons >> 16) & 0xFFFF
        wheel_delta = c_int16(bdata_raw).value

        mod_mask, _ = self._current_mod_mask_and_caps()
        cursor_shape = self.ctx_engine.get_cursor_shape_name()
        win_under = self.ctx_engine.get_window_under_point(cx, cy)

        evt_type = "move"
        btn_num = -1
        click_state = 0
        pressure = 0.0
        scroll_unit = 0
        s_px_dy = 0.0
        s_px_dx = 0.0
        s_ln_dy = 0.0
        s_ln_dx = 0.0

        down_map = (
            (RI_MOUSE_LEFT_BUTTON_DOWN, 0, "left_down"),
            (RI_MOUSE_RIGHT_BUTTON_DOWN, 1, "right_down"),
            (RI_MOUSE_MIDDLE_BUTTON_DOWN, 2, "other_down"),
            (RI_MOUSE_BUTTON_4_DOWN, 3, "other_down"),
            (RI_MOUSE_BUTTON_5_DOWN, 4, "other_down"),
        )
        up_map = (
            (RI_MOUSE_LEFT_BUTTON_UP, 0, "left_up"),
            (RI_MOUSE_RIGHT_BUTTON_UP, 1, "right_up"),
            (RI_MOUSE_MIDDLE_BUTTON_UP, 2, "other_up"),
            (RI_MOUSE_BUTTON_4_UP, 3, "other_up"),
            (RI_MOUSE_BUTTON_5_UP, 4, "other_up"),
        )

        matched_btn = False
        for flg, bno, ename in down_map:
            if bflags & flg:
                evt_type = ename
                btn_num = bno
                self._buttons_down.add(bno)
                self._click_seq += 1
                if (now_m - self._last_click_mono) <= 0.45 and abs(cx - self._last_click_pos[0]) <= 6 and abs(cy - self._last_click_pos[1]) <= 6:
                    self._click_streak = min(3, self._click_streak + 1)
                else:
                    self._click_streak = 1
                self._last_click_mono = now_m
                self._last_click_pos = (cx, cy)
                click_state = self._click_streak
                pressure = 1.0
                matched_btn = True
                break

        if not matched_btn:
            for flg, bno, ename in up_map:
                if bflags & flg:
                    evt_type = ename
                    btn_num = bno
                    self._buttons_down.discard(bno)
                    click_state = max(1, self._click_streak)
                    pressure = 0.0
                    matched_btn = True
                    break

        if not matched_btn and (bflags & (RI_MOUSE_WHEEL | RI_MOUSE_HWHEEL)):
            evt_type = "scroll"
            # Windows Precision Touchpad는 120 미만의 세밀한 wheel_delta를 전송
            is_prec = 1 if (0 < abs(wheel_delta) < 120) else 0
            scroll_unit = is_prec
            if bflags & RI_MOUSE_WHEEL:
                if is_prec:
                    s_px_dy = round(float(wheel_delta) * (20.0 / 120.0), 2)
                else:
                    s_ln_dy = round(float(wheel_delta) / 120.0, 2)
                    s_px_dy = round(s_ln_dy * 20.0, 2)
            else:
                if is_prec:
                    s_px_dx = round(float(wheel_delta) * (20.0 / 120.0), 2)
                else:
                    s_ln_dx = round(float(wheel_delta) / 120.0, 2)
                    s_px_dx = round(s_ln_dx * 20.0, 2)
            matched_btn = True

        if not matched_btn:
            if dx == 0 and dy == 0:
                return
            if 0 in self._buttons_down:
                evt_type, btn_num, pressure = "left_drag", 0, 1.0
            elif 1 in self._buttons_down:
                evt_type, btn_num, pressure = "right_drag", 1, 1.0
            elif self._buttons_down:
                evt_type, btn_num, pressure = "other_drag", next(iter(self._buttons_down)), 1.0
            else:
                evt_type = "move"

        self.gap_tracker.mark_human_input(now_m, now_ns)
        w = self._get_writer()
        if w is not None:
            w.push_mouse(
                [
                    now_ns,
                    ep_ms,
                    evt_type,
                    cx,
                    cy,
                    dx,
                    dy,
                    btn_num,
                    click_state,
                    self._click_seq if btn_num >= 0 else 0,
                    pressure,
                    0,
                    scroll_unit,
                    cursor_shape,
                    win_under,
                    mod_mask,
                    s_px_dy,
                    s_px_dx,
                    s_ln_dy,
                    s_ln_dx,
                ]
            )

    def _win_loop(self, ready_evt: threading.Event | None = None) -> None:
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        self._setup_win32_signatures(u32, k32)
        self._thread_id = int(k32.GetCurrentThreadId())

        WNDPROC = ctypes.WINFUNCTYPE(c_size_t, c_void_p, c_uint, c_size_t, c_size_t)
        hdr_size = sizeof(RAWINPUTHEADER)

        def _wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_INPUT:
                try:
                    dw_size = c_uint(0)
                    u32.GetRawInputData(
                        c_void_p(lparam), RID_INPUT, None, byref(dw_size), hdr_size
                    )
                    if dw_size.value >= hdr_size:
                        buf = ctypes.create_string_buffer(dw_size.value)
                        if (
                            u32.GetRawInputData(
                                c_void_p(lparam), RID_INPUT, buf, byref(dw_size), hdr_size
                            )
                            == dw_size.value
                        ):
                            hdr = RAWINPUTHEADER.from_buffer_copy(buf)
                            hdev = int(hdr.hDevice or 0)
                            if hdr.dwType == RIM_TYPEKEYBOARD and dw_size.value >= hdr_size + sizeof(RAWKEYBOARD):
                                kb = RAWKEYBOARD.from_buffer_copy(buf, hdr_size)
                                self._handle_raw_keyboard(hdev, kb)
                            elif hdr.dwType == RIM_TYPEMOUSE and dw_size.value >= hdr_size + sizeof(RAWMOUSE):
                                ms = RAWMOUSE.from_buffer_copy(buf, hdr_size)
                                self._handle_raw_mouse(ms)
                except Exception:
                    pass
                return 0
            try:
                return int(u32.DefWindowProcW(c_void_p(hwnd), msg, wparam, lparam))
            except Exception:
                return 0

        self._wnd_proc_ref = WNDPROC(_wnd_proc)
        hinst = k32.GetModuleHandleW(None)
        cls_name = f"StudyAILoggerRawSink_{os.getpid()}_{self._thread_id}"

        wc = WNDCLASSEXW()
        wc.cbSize = sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = ctypes.cast(self._wnd_proc_ref, c_void_p)
        wc.hInstance = c_void_p(hinst) if hinst else None
        wc.lpszClassName = cls_name
        u32.RegisterClassExW(byref(wc))

        # HWND_MESSAGE = (HWND)-3
        hwnd_msg = c_void_p(-3 & ((1 << (sizeof(c_void_p) * 8)) - 1))
        hwnd = u32.CreateWindowExW(
            0,
            cls_name,
            "StudyAIRawSink",
            0,
            0,
            0,
            0,
            0,
            hwnd_msg,
            None,
            c_void_p(hinst) if hinst else None,
            None,
        )
        self._hwnd = int(hwnd or 0)
        if not self._hwnd:
            self.mode_name = f"Win32_RawInput_CreateWinFailed(err={k32.GetLastError()})"
            if ready_evt is not None:
                ready_evt.set()
            return

        rids = (RAWINPUTDEVICE * 2)()
        # Keyboard (UsagePage=1, Usage=6) + Mouse (UsagePage=1, Usage=2)
        rids[0] = RAWINPUTDEVICE(0x01, 0x06, RIDEV_INPUTSINK, c_void_p(self._hwnd))
        rids[1] = RAWINPUTDEVICE(0x01, 0x02, RIDEV_INPUTSINK, c_void_p(self._hwnd))
        if not u32.RegisterRawInputDevices(rids, 2, sizeof(RAWINPUTDEVICE)):
            self.mode_name = f"Win32_RawInput_RegisterFailed(err={k32.GetLastError()})"
        else:
            self.mode_name = "Win32_RawInput_Sink"

        if ready_evt is not None:
            ready_evt.set()

        msg = MSG()
        while self._running:
            ret = u32.GetMessageW(byref(msg), None, 0, 0)
            if ret <= 0:
                break
            u32.TranslateMessage(byref(msg))
            u32.DispatchMessageW(byref(msg))

        try:
            u32.DestroyWindow(c_void_p(self._hwnd))
            u32.UnregisterClassW(cls_name, c_void_p(hinst) if hinst else None)
        except Exception:
            pass
        self._hwnd = 0

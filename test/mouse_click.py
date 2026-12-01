import csv
from ctypes import (
    Structure,
    byref,
    c_bool,
    c_char_p,
    c_double,
    c_int32,
    c_long,
    c_uint16,
    c_uint32,
    c_uint64,
    c_void_p,
    cdll,
    create_string_buffer,
)
from datetime import datetime
import math
import os
import platform
import statistics
import subprocess
import threading
import time
from urllib.parse import urlparse

# pynput 사용 가능 여부 확인 (권한 허용 시 보조 연동)
try:
    from pynput import mouse
    HAS_PYNPUT = True
except ImportError:
    HAS_PYNPUT = False

# =====================================================================
# 설정값
# =====================================================================
MEASURE_SECONDS = 180  # 총 측정 시간: 3분 (180초)
MAX_SEGMENT_SECONDS = 60.0  # 한 창에 오래 머물더라도 최소 1분(60초)마다 시간순 행 분할 기록
POLL_INTERVAL = 0.008  # 약 125Hz 하드웨어 폴링 (CPU 점유율 ~0.1%)
CSV_FILENAME = os.path.join(os.path.dirname(os.path.abspath(__file__)), "activity_log.csv")


class CGPoint(Structure):
    _fields_ = [("x", c_double), ("y", c_double)]


# =====================================================================
# Safari (및 Chrome) 현재 활성 탭 제목 / URL 수집기 (AppleScript 연동)
# - 최초 1회 실행 시 'Safari 제어 허용' 팝업에서 [허용]을 누르면 이후 자동 동작합니다.
# - 백그라운드 스레드에서 비동기로 갱신하여 마우스/키보드 125Hz 폴링 지연을 0ms로 유지합니다.
# =====================================================================
def fetch_safari_active_tab(timeout_sec=2.0):
    """
    AppleScript(osascript)를 통해 현재 열려있는 사파리의 최상단 탭 제목과 URL을 가져옵니다.
    """
    script = '''
    tell application "System Events"
        if not (exists process "Safari") then
            return ""
        end if
    end tell
    tell application "Safari"
        if (count of windows) > 0 then
            try
                set tabTitle to name of current tab of front window
                set tabURL to URL of current tab of front window
                if tabURL is missing value then set tabURL to ""
                if tabTitle is missing value then set tabTitle to ""
                return tabTitle & " ||| " & tabURL
            on error
                return ""
            end try
        end if
    end tell
    return ""
    '''
    try:
        res = subprocess.check_output(
            ["osascript", "-e", script],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=timeout_sec,
        ).strip()
        if " ||| " in res:
            title, url = res.split(" ||| ", 1)
            return title.strip(), url.strip()
    except Exception:
        pass
    return "", ""


def extract_service_and_domain(title, url, app_name):
    """
    URL과 탭 제목을 기반으로 보기 쉬운 서비스명(예: YouTube, Netflix 등)과 도메인을 추출합니다.
    """

    domain = ""
    if url:
        try:
            parsed = urlparse(url)
            domain = parsed.netloc.lower()
            if domain.startswith("www."):
                domain = domain[4:]
        except Exception:
            domain = ""

    combined = f"{title} {domain}".lower()
    if "youtube.com" in domain or "youtu.be" in domain or "youtube" in combined:
        service = "YouTube"
    elif "netflix.com" in domain or "netflix" in combined:
        service = "Netflix"
    elif "chatgpt.com" in domain or "openai.com" in domain or "claude.ai" in domain or "gemini.google" in domain:
        service = "AI (ChatGPT/Claude/Gemini)"
    elif "github.com" in domain:
        service = "GitHub"
    elif "naver.com" in domain:
        service = "Naver"
    elif "google.com" in domain:
        service = "Google"
    elif "coupang.com" in domain:
        service = "Coupang"
    elif "instagram.com" in domain:
        service = "Instagram"
    elif domain:
        service = domain
    else:
        service = app_name

    return service, domain


class MacOSFullHIDTracker:
    """
    macOS ApplicationServices (CoreGraphics) & CoreFoundation 프레임워크를 통해
    권한 없이도 얻을 수 있는 모든 하드웨어(HID)/세션 입력 카운터, 플래그, 타이머, 활성 창 정보를 수집합니다.
    """
    kCGEventSourceStateCombinedSessionState = 0
    kCGEventSourceStateHIDSystemState = 1

    # CGEventType 전체 상수
    kCGEventLeftMouseDown = 1
    kCGEventLeftMouseUp = 2
    kCGEventRightMouseDown = 3
    kCGEventRightMouseUp = 4
    kCGEventMouseMoved = 5
    kCGEventLeftMouseDragged = 6
    kCGEventRightMouseDragged = 7
    kCGEventMouseEntered = 8
    kCGEventMouseExited = 9
    kCGEventKeyDown = 10
    kCGEventKeyUp = 11
    kCGEventFlagsChanged = 12
    kCGEventSystemDefined = 14
    kCGEventRotate = 18
    kCGEventScrollWheel = 22
    kCGEventOtherMouseDown = 25
    kCGEventOtherMouseUp = 26
    kCGEventOtherMouseDragged = 27
    kCGEventGesture = 29
    kCGEventMagnify = 30
    kCGEventSwipe = 31
    kCGAnyInputEventType = 0xFFFFFFFF

    # CGEventFlags 비트마스크 (조합키 상태)
    kCGEventFlagMaskAlphaShift  = 0x00010000  # CapsLock (⇪)
    kCGEventFlagMaskShift       = 0x00020000  # Shift (⇧)
    kCGEventFlagMaskControl     = 0x00040000  # Control (⌃)
    kCGEventFlagMaskAlternate   = 0x00080000  # Option / Alt (⌥)
    kCGEventFlagMaskCommand     = 0x00100000  # Command (⌘)
    kCGEventFlagMaskSecondaryFn = 0x00800000  # Fn / Globe (🌐)

    # macOS 주요 가상 키코드 (Virtual KeyCodes)
    KC_RETURN = 36
    KC_NUMPAD_ENTER = 76
    KC_TAB = 48
    KC_SPACE = 49
    KC_BACKSPACE = 51
    KC_FORWARD_DELETE = 117
    KC_ESCAPE = 53
    KC_ARROWS = (123, 124, 125, 126)

    def __init__(self):
        self.cg = cdll.LoadLibrary(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        self.cf = cdll.LoadLibrary(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        )

        self.cg.CGEventCreate.argtypes = [c_void_p]
        self.cg.CGEventCreate.restype = c_void_p
        self.cg.CGEventGetLocation.argtypes = [c_void_p]
        self.cg.CGEventGetLocation.restype = CGPoint
        self.cg.CFRelease.argtypes = [c_void_p]

        self.cg.CGEventSourceCounterForEventType.argtypes = [c_int32, c_uint32]
        self.cg.CGEventSourceCounterForEventType.restype = c_uint32

        self.cg.CGEventSourceSecondsSinceLastEventType.argtypes = [c_int32, c_uint32]
        self.cg.CGEventSourceSecondsSinceLastEventType.restype = c_double

        self.cg.CGEventSourceButtonState.argtypes = [c_int32, c_uint32]
        self.cg.CGEventSourceButtonState.restype = c_bool

        self.cg.CGEventSourceKeyState.argtypes = [c_int32, c_uint16]
        self.cg.CGEventSourceKeyState.restype = c_bool

        self.cg.CGEventSourceFlagsState.argtypes = [c_int32]
        self.cg.CGEventSourceFlagsState.restype = c_uint64

        self.cg.CGWindowListCopyWindowInfo.argtypes = [c_uint32, c_uint32]
        self.cg.CGWindowListCopyWindowInfo.restype = c_void_p
        self.cf.CFArrayGetCount.argtypes = [c_void_p]
        self.cf.CFArrayGetCount.restype = c_long
        self.cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, c_long]
        self.cf.CFArrayGetValueAtIndex.restype = c_void_p
        self.cf.CFDictionaryGetValue.argtypes = [c_void_p, c_void_p]
        self.cf.CFDictionaryGetValue.restype = c_void_p
        self.cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
        self.cf.CFStringCreateWithCString.restype = c_void_p
        self.cf.CFStringGetCString.argtypes = [c_void_p, c_char_p, c_long, c_uint32]
        self.cf.CFStringGetCString.restype = c_bool
        self.cf.CFNumberGetValue.argtypes = [c_void_p, c_int32, c_void_p]
        self.cf.CFNumberGetValue.restype = c_bool

        self._kCFStringEncodingUTF8 = 0x08000100
        self._kCFNumberSInt32Type = 3
        self._key_owner = self._cfstr("kCGWindowOwnerName")
        self._key_layer = self._cfstr("kCGWindowLayer")
        self._key_wid = self._cfstr("kCGWindowNumber")
        self._str_buf = create_string_buffer(256)

    def _cfstr(self, text):
        return self.cf.CFStringCreateWithCString(
            None, text.encode("utf-8"), self._kCFStringEncodingUTF8
        )

    def get_cursor_position(self):
        ev = self.cg.CGEventCreate(None)
        if not ev:
            return (0.0, 0.0)
        pt = self.cg.CGEventGetLocation(ev)
        self.cg.CFRelease(ev)
        return (float(pt.x), float(pt.y))

    def get_hid_counter(self, event_type):
        return int(
            self.cg.CGEventSourceCounterForEventType(
                self.kCGEventSourceStateHIDSystemState, event_type
            )
        )

    def get_session_counter(self, event_type):
        return int(
            self.cg.CGEventSourceCounterForEventType(
                self.kCGEventSourceStateCombinedSessionState, event_type
            )
        )

    def is_button_pressed(self, button_index):
        return bool(
            self.cg.CGEventSourceButtonState(
                self.kCGEventSourceStateHIDSystemState, button_index
            )
        )

    def is_key_pressed(self, keycode):
        return bool(
            self.cg.CGEventSourceKeyState(self.kCGEventSourceStateHIDSystemState, keycode)
        )

    def get_flags_state(self):
        return int(self.cg.CGEventSourceFlagsState(self.kCGEventSourceStateHIDSystemState))

    def get_frontmost_window_info(self):
        arr = self.cg.CGWindowListCopyWindowInfo(17, 0)
        if not arr:
            return ("Unknown", 0)
        app_name = "Unknown"
        win_id = 0
        try:
            count = self.cf.CFArrayGetCount(arr)
            for i in range(count):
                d = self.cf.CFArrayGetValueAtIndex(arr, i)
                layer_ref = self.cf.CFDictionaryGetValue(d, self._key_layer)
                layer = c_int32(-1)
                if layer_ref:
                    self.cf.CFNumberGetValue(layer_ref, self._kCFNumberSInt32Type, byref(layer))
                if layer.value == 0:
                    owner_ref = self.cf.CFDictionaryGetValue(d, self._key_owner)
                    wid_ref = self.cf.CFDictionaryGetValue(d, self._key_wid)
                    wid = c_int32(0)
                    if wid_ref:
                        self.cf.CFNumberGetValue(wid_ref, self._kCFNumberSInt32Type, byref(wid))
                    if owner_ref and self.cf.CFStringGetCString(
                        owner_ref, self._str_buf, 256, self._kCFStringEncodingUTF8
                    ):
                        app_name = self._str_buf.value.decode("utf-8", errors="ignore")
                        win_id = int(wid.value)
                        break
        finally:
            self.cg.CFRelease(arr)
        return (app_name, win_id)

    def snapshot_counters(self):
        return {
            "left_down": self.get_hid_counter(self.kCGEventLeftMouseDown),
            "left_up": self.get_hid_counter(self.kCGEventLeftMouseUp),
            "right_down": self.get_hid_counter(self.kCGEventRightMouseDown),
            "right_up": self.get_hid_counter(self.kCGEventRightMouseUp),
            "moved": self.get_hid_counter(self.kCGEventMouseMoved),
            "left_drag": self.get_hid_counter(self.kCGEventLeftMouseDragged),
            "right_drag": self.get_hid_counter(self.kCGEventRightMouseDragged),
            "other_down": self.get_hid_counter(self.kCGEventOtherMouseDown),
            "other_up": self.get_hid_counter(self.kCGEventOtherMouseUp),
            "other_drag": self.get_hid_counter(self.kCGEventOtherMouseDragged),
            "ui_enter": self.get_session_counter(self.kCGEventMouseEntered),
            "ui_exit": self.get_session_counter(self.kCGEventMouseExited),
            "scroll": self.get_hid_counter(self.kCGEventScrollWheel),
            "gesture": self.get_hid_counter(self.kCGEventGesture),
            "magnify": self.get_hid_counter(self.kCGEventMagnify),
            "rotate": self.get_hid_counter(self.kCGEventRotate),
            "swipe": self.get_hid_counter(self.kCGEventSwipe),
            "key_down": self.get_hid_counter(self.kCGEventKeyDown),
            "key_up": self.get_hid_counter(self.kCGEventKeyUp),
            "flags_changed": self.get_hid_counter(self.kCGEventFlagsChanged),
            "sys_defined": self.get_hid_counter(self.kCGEventSystemDefined),
        }


class ActiveContextMonitor:
    """
    백그라운드 스레드에서 현재 활성 앱(active_app)과 Safari 활성 탭(제목/URL)을 주기적으로 조회합니다.
    메인 125Hz 입력 폴링 루프에 전혀 지연을 주지 않습니다.
    """
    def __init__(self, tracker: MacOSFullHIDTracker):
        self.tracker = tracker
        self.lock = threading.Lock()
        self.running = False
        self.app_name = "Unknown"
        self.win_id = 0
        self.window_title = ""
        self.window_url = ""
        self.service_name = "Unknown"
        self.domain = ""
        self._thread = None

    def update_once(self, safari_timeout=2.0):
        app_name, wid = self.tracker.get_frontmost_window_info()
        title, url = "", ""
        if app_name == "Safari":
            title, url = fetch_safari_active_tab(timeout_sec=safari_timeout)
        service, domain = extract_service_and_domain(title, url, app_name)
        display_title = title if title else app_name

        with self.lock:
            self.app_name = app_name
            self.win_id = wid
            self.window_title = display_title
            self.window_url = url
            self.service_name = service
            self.domain = domain

    def start(self):
        self.running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self.running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _loop(self):
        while self.running:
            self.update_once(safari_timeout=1.5)
            time.sleep(0.35)

    def get_context(self):
        with self.lock:
            return {
                "app_name": self.app_name,
                "win_id": self.win_id,
                "window_title": self.window_title,
                "window_url": self.window_url,
                "service_name": self.service_name,
                "domain": self.domain,
            }


class WindowSegmentAccumulator:
    """
    특정 활성 창(또는 사파리 탭)이 유지되는 시간 구간 동안의 모든 마우스/키보드 입력을 누적하고
    창이 바뀌거나 일정 시간(1분)이 경과하면 시간순 CSV 행(Row) 데이터로 변환합니다.
    """
    def __init__(self, context_info, start_dt: datetime, start_mono: float, init_cnt: dict, start_pos: tuple):
        self.context = dict(context_info)
        self.start_dt = start_dt
        self.start_mono = start_mono
        self.init_cnt = dict(init_cnt)
        self.start_pos = start_pos

        self.total_dist = 0.0
        self.left_drag_dist = 0.0
        self.right_drag_dist = 0.0
        self.speeds = []
        self.direction_reversals = 0

        self.left_drag_count = 0
        self.right_drag_count = 0
        self.double_clicks = 0
        self.click_hold_durations_ms = []

        self.middle_clicks = 0
        self.back_clicks = 0
        self.forward_clicks = 0
        self.gesture_btn_clicks = 0

        self.scroll_bursts = 0

        self.key_hold_times_ms = []
        self.key_flight_times_ms = []
        self.mod_cmd = 0
        self.mod_shift = 0
        self.mod_ctrl = 0
        self.mod_opt = 0
        self.mod_fn = 0
        self.mod_caps = 0
        self.shortcut_combos = 0

        self.backspace_cnt = 0
        self.enter_cnt = 0
        self.tab_cnt = 0
        self.space_cnt = 0
        self.arrow_cnt = 0
        self.esc_cnt = 0

        self.max_idle_gap = 0.0
        self.current_idle_start = start_mono
        self.active_step_count = 0
        self.total_step_count = 0

    def finalize_row(self, seq_num: int, end_dt: datetime, end_mono: float, final_cnt: dict, end_pos: tuple):
        duration_sec = max(0.01, end_mono - self.start_mono)
        final_idle_gap = end_mono - self.current_idle_start
        if final_idle_gap > self.max_idle_gap:
            self.max_idle_gap = final_idle_gap

        left_click = max(0, final_cnt["left_down"] - self.init_cnt["left_down"])
        right_click = max(0, final_cnt["right_down"] - self.init_cnt["right_down"])
        other_click = max(0, final_cnt["other_down"] - self.init_cnt["other_down"])

        pure_move = max(0, final_cnt["moved"] - self.init_cnt["moved"])
        left_drag_ev = max(0, final_cnt["left_drag"] - self.init_cnt["left_drag"])
        right_drag_ev = max(0, final_cnt["right_drag"] - self.init_cnt["right_drag"])
        other_drag_ev = max(0, final_cnt["other_drag"] - self.init_cnt["other_drag"])
        move_events = pure_move + left_drag_ev + right_drag_ev + other_drag_ev

        scroll_events = max(0, final_cnt["scroll"] - self.init_cnt["scroll"])
        gesture_events = max(0, final_cnt["gesture"] - self.init_cnt["gesture"])
        magnify_events = max(0, final_cnt["magnify"] - self.init_cnt["magnify"])
        rotate_events = max(0, final_cnt["rotate"] - self.init_cnt["rotate"])
        swipe_events = max(0, final_cnt["swipe"] - self.init_cnt["swipe"])

        key_down = max(0, final_cnt["key_down"] - self.init_cnt["key_down"])
        key_up = max(0, final_cnt["key_up"] - self.init_cnt["key_up"])
        key_repeat = max(0, key_down - key_up)
        kpm = (key_up / duration_sec) * 60.0 if duration_sec >= 1.0 else 0.0

        mod_events = max(0, final_cnt["flags_changed"] - self.init_cnt["flags_changed"])
        sys_media_events = max(0, final_cnt["sys_defined"] - self.init_cnt["sys_defined"])
        ui_enter = max(0, final_cnt["ui_enter"] - self.init_cnt["ui_enter"])
        ui_exit = max(0, final_cnt["ui_exit"] - self.init_cnt["ui_exit"])

        net_disp = math.hypot(end_pos[0] - self.start_pos[0], end_pos[1] - self.start_pos[1])
        straightness = (net_disp / self.total_dist) if self.total_dist > 0 else 0.0
        speed_mean = statistics.mean(self.speeds) if self.speeds else 0.0
        speed_max = max(self.speeds) if self.speeds else 0.0
        click_hold_mean = (
            statistics.mean(self.click_hold_durations_ms) if self.click_hold_durations_ms else 0.0
        )

        hold_mean = statistics.mean(self.key_hold_times_ms) if self.key_hold_times_ms else 0.0
        hold_std = (
            statistics.stdev(self.key_hold_times_ms) if len(self.key_hold_times_ms) >= 2 else 0.0
        )
        flight_mean = (
            statistics.mean(self.key_flight_times_ms) if self.key_flight_times_ms else 0.0
        )
        flight_std = (
            statistics.stdev(self.key_flight_times_ms)
            if len(self.key_flight_times_ms) >= 2
            else 0.0
        )
        bs_ratio_pct = (self.backspace_cnt / key_down * 100.0) if key_down > 0 else 0.0
        active_ratio_pct = (
            (self.active_step_count / self.total_step_count) * 100.0
            if self.total_step_count > 0
            else 0.0
        )

        # 시간순 + 활성창 기준 컬럼 배치
        return {
            "순번": seq_num,
            "날짜": self.start_dt.strftime("%Y-%m-%d"),
            "시작_시간": self.start_dt.strftime("%H:%M:%S"),
            "종료_시간": end_dt.strftime("%H:%M:%S"),
            "체류_시간(초)": round(duration_sec, 1),
            # --- 열려있는 활성창 정보 (사파리 탭 제목/서비스/URL 포함) ---
            "활성_앱(active_app)": self.context["app_name"],
            "서비스_구분(YouTube/Netflix등)": self.context["service_name"],
            "창_탭_제목(window_title)": self.context["window_title"],
            "도메인(domain)": self.context["domain"],
            "사파리_URL": self.context["window_url"],
            # --- 핵심 키보드 입력 지표 ---
            "키보드_총입력(KeyDown)": key_down,
            "순수_타건(KeyUp)": key_up,
            "키_길게누름_반복(Repeat)": key_repeat,
            "타자속도(KPM)": round(kpm, 1),
            "단축키_조합(Cmd/Ctrl+키)": self.shortcut_combos,
            "Backspace_횟수": self.backspace_cnt,
            "오타수정_비율(%)": round(bs_ratio_pct, 1),
            "Enter_횟수": self.enter_cnt,
            "Tab_횟수": self.tab_cnt,
            "Space_횟수": self.space_cnt,
            "방향키_횟수": self.arrow_cnt,
            "Esc_횟수": self.esc_cnt,
            "Cmd_누름": self.mod_cmd,
            "Shift_누름": self.mod_shift,
            "Ctrl_누름": self.mod_ctrl,
            "Option_누름": self.mod_opt,
            "Fn_누름": self.mod_fn,
            "CapsLock_토글": self.mod_caps,
            "조합키_상태변화_총합": mod_events,
            "시스템_미디어키_이벤트": sys_media_events,
            "키_누름유지_평균(ms)": round(hold_mean, 1),
            "키_누름유지_표준편차(ms)": round(hold_std, 1),
            "키_간격_Flight_평균(ms)": round(flight_mean, 1),
            "키_간격_Flight_표준편차(ms)": round(flight_std, 1),
            # --- 핵심 마우스 클릭 & MX Master 물리 버튼 지표 ---
            "좌클릭_횟수": left_click,
            "더블클릭_횟수": self.double_clicks,
            "우클릭_횟수": right_click,
            "특수버튼_총클릭": other_click,
            "MX_휠클릭": self.middle_clicks,
            "MX_뒤로가기_클릭": self.back_clicks,
            "MX_앞으로가기_클릭": self.forward_clicks,
            "MX_제스처버튼_클릭": self.gesture_btn_clicks,
            "클릭_유지시간_평균(ms)": round(click_hold_mean, 1),
            # --- 마우스 이동 & 드래그 & 궤적 역학 ---
            "좌클릭_드래그_완료횟수": self.left_drag_count,
            "우클릭_드래그_완료횟수": self.right_drag_count,
            "마우스_총이동거리(px)": round(self.total_dist, 1),
            "좌드래그_이동거리(px)": round(self.left_drag_dist, 1),
            "우드래그_이동거리(px)": round(self.right_drag_dist, 1),
            "직선_변위(px)": round(net_disp, 1),
            "궤적_직선성(Straightness)": round(straightness, 3),
            "마우스_평균속도(px/s)": round(speed_mean, 1),
            "마우스_최고속도(px/s)": round(speed_max, 1),
            "방향_급전환_흔들림(Jitter)": self.direction_reversals,
            "이동_이벤트_총합": move_events,
            "UI영역_진입(Entered)": ui_enter,
            "UI영역_이탈(Exited)": ui_exit,
            # --- 휠 스크롤 & 제스처 ---
            "휠_스크롤_이벤트": scroll_events,
            "연속_스크롤_버스트": self.scroll_bursts,
            "멀티터치_제스처_이벤트": gesture_events,
            "핀치줌_확대축소": magnify_events,
            "회전_제스처": rotate_events,
            "스와이프_제스처": swipe_events,
            # --- 유휴 시간 및 활동 비율 ---
            "최장_무입력_공백(초)": round(self.max_idle_gap, 2),
            "실제_활동_비율(%)": round(active_ratio_pct, 1),
        }


def save_rows_to_csv(rows, csv_path):
    """
    시간순으로 기록된 활성창 기준 입력 데이터를 CSV 파일(UTF-8-SIG, 엑셀/넘버스 한글 호환)로 저장합니다.
    기존 파일이 있으면 이어서(Append) 기록하고, 없으면 헤더와 함께 새로 생성합니다.
    """
    if not rows:
        return
    fieldnames = list(rows[0].keys())
    file_exists = os.path.isfile(csv_path) and os.path.getsize(csv_path) > 0

    with open(csv_path, mode="a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()
        for row in rows:
            writer.writerow(row)


def main():
    if platform.system() != "Darwin":
        print("이 스크립트는 macOS 전용입니다.")
        return

    tracker = MacOSFullHIDTracker()
    ctx_monitor = ActiveContextMonitor(tracker)

    print("=" * 70)
    print("🔍 [사전 점검] 현재 활성 창 및 Safari 탭 감지 테스트 (최초 1회 팝업 시 [허용] 클릭)")
    print("=" * 70)
    # 측정 타이머 시작 전에 1회 호출하여 Safari 자동화 권한 팝업이 뜨더라도 3분 측정 시간이 깎이지 않게 함
    ctx_monitor.update_once(safari_timeout=15.0)
    init_ctx = ctx_monitor.get_context()
    print(f"• 현재 활성 앱 : {init_ctx['app_name']}")
    if init_ctx["app_name"] == "Safari":
        print(f"• 사파리 탭 제목: {init_ctx['window_title']} ({init_ctx['service_name']})")
        print(f"• 사파리 탭 URL : {init_ctx['window_url']}")

    ctx_monitor.start()

    print("\n" + "=" * 70)
    print(
        f"🚀 측정을 시작합니다! 총 {MEASURE_SECONDS // 60}분({MEASURE_SECONDS}초) 동안\n"
        f"   Safari(유튜브/넷플릭스 등), 코딩 창, 문서 등을 자유롭게 오가며 입력해 보세요."
    )
    print("=" * 70)

    start_wall_str = time.strftime("%H:%M:%S")
    start_mono = time.monotonic()
    prev_time = start_mono

    init_cnt = tracker.snapshot_counters()
    prev_cnt = dict(init_cnt)
    curr_pos = tracker.get_cursor_position()
    prev_pos = curr_pos
    prev_flags = tracker.get_flags_state()
    prev_vec = None

    curr_ctx = ctx_monitor.get_context()
    current_segment = WindowSegmentAccumulator(
        curr_ctx, datetime.now(), start_mono, init_cnt, curr_pos
    )
    completed_rows = []
    seq_num = 1

    # 마우스/키보드 순간 상태 추적용 변수
    left_pressing = False
    left_drag_start_cnt = init_cnt["left_drag"]
    left_down_mono = None
    last_left_click_mono = 0.0
    last_left_click_pos = curr_pos

    right_pressing = False
    right_drag_start_cnt = init_cnt["right_drag"]
    right_down_mono = None

    last_scroll_mono = 0.0
    key_down_mono = None
    last_key_event_mono = None

    # 디바운싱: 창/탭이 최소 0.3초 이상 유지될 때만 새 활성창 구간으로 전환
    pending_ctx = None
    pending_ctx_since = 0.0
    last_progress_print = start_mono

    end_timestamp = start_mono + MEASURE_SECONDS
    try:
        while True:
            now = time.monotonic()
            if now >= end_timestamp:
                break
            time.sleep(POLL_INTERVAL)
            now = time.monotonic()
            dt = max(1e-4, now - prev_time)

            curr_cnt = tracker.snapshot_counters()
            curr_pos = tracker.get_cursor_position()
            curr_flags = tracker.get_flags_state()

            current_segment.total_step_count += 1
            any_activity = False

            # 1) 마우스 이동 & 드래그 거리 & 속도 & 흔들림(Jitter)
            dx = curr_pos[0] - prev_pos[0]
            dy = curr_pos[1] - prev_pos[1]
            step_dist = math.hypot(dx, dy)
            if step_dist > 0.0:
                any_activity = True
                current_segment.total_dist += step_dist
                if curr_cnt["left_drag"] > prev_cnt["left_drag"] or left_pressing:
                    current_segment.left_drag_dist += step_dist
                if curr_cnt["right_drag"] > prev_cnt["right_drag"] or right_pressing:
                    current_segment.right_drag_dist += step_dist

                current_segment.speeds.append(step_dist / dt)
                if step_dist >= 2.0:
                    if prev_vec is not None:
                        if (prev_vec[0] * dx + prev_vec[1] * dy) < 0:
                            current_segment.direction_reversals += 1
                    prev_vec = (dx, dy)
                prev_pos = curr_pos

            # 2) 좌/우/특수 클릭 & 더블클릭 & 드래그 완료
            if curr_cnt["left_down"] > prev_cnt["left_down"]:
                any_activity = True
                left_pressing = True
                left_drag_start_cnt = curr_cnt["left_drag"]
                left_down_mono = now
                if (now - last_left_click_mono) <= 0.40 and math.hypot(
                    curr_pos[0] - last_left_click_pos[0], curr_pos[1] - last_left_click_pos[1]
                ) <= 5.0:
                    current_segment.double_clicks += 1
                last_left_click_mono = now
                last_left_click_pos = curr_pos

            if curr_cnt["left_up"] > prev_cnt["left_up"]:
                any_activity = True
                if left_pressing and (curr_cnt["left_drag"] > left_drag_start_cnt):
                    current_segment.left_drag_count += 1
                if left_down_mono is not None:
                    current_segment.click_hold_durations_ms.append((now - left_down_mono) * 1000.0)
                left_pressing = False
                left_down_mono = None

            if curr_cnt["right_down"] > prev_cnt["right_down"]:
                any_activity = True
                right_pressing = True
                right_drag_start_cnt = curr_cnt["right_drag"]
                right_down_mono = now

            if curr_cnt["right_up"] > prev_cnt["right_up"]:
                any_activity = True
                if right_pressing and (curr_cnt["right_drag"] > right_drag_start_cnt):
                    current_segment.right_drag_count += 1
                if right_down_mono is not None:
                    current_segment.click_hold_durations_ms.append((now - right_down_mono) * 1000.0)
                right_pressing = False
                right_down_mono = None

            if curr_cnt["other_down"] > prev_cnt["other_down"]:
                any_activity = True
                diff_other = curr_cnt["other_down"] - prev_cnt["other_down"]
                if tracker.is_button_pressed(2):
                    current_segment.middle_clicks += diff_other
                elif tracker.is_button_pressed(3):
                    current_segment.back_clicks += diff_other
                elif tracker.is_button_pressed(4):
                    current_segment.forward_clicks += diff_other
                else:
                    current_segment.gesture_btn_clicks += diff_other

            # 3) 스크롤 버스트
            if curr_cnt["scroll"] > prev_cnt["scroll"]:
                any_activity = True
                if (now - last_scroll_mono) > 0.35:
                    current_segment.scroll_bursts += 1
                last_scroll_mono = now

            # 4) 조합키 비트마스크
            if curr_flags != prev_flags:
                any_activity = True
                newly_pressed = curr_flags & (~prev_flags)
                if newly_pressed & MacOSFullHIDTracker.kCGEventFlagMaskCommand:
                    current_segment.mod_cmd += 1
                if newly_pressed & MacOSFullHIDTracker.kCGEventFlagMaskShift:
                    current_segment.mod_shift += 1
                if newly_pressed & MacOSFullHIDTracker.kCGEventFlagMaskControl:
                    current_segment.mod_ctrl += 1
                if newly_pressed & MacOSFullHIDTracker.kCGEventFlagMaskAlternate:
                    current_segment.mod_opt += 1
                if newly_pressed & MacOSFullHIDTracker.kCGEventFlagMaskSecondaryFn:
                    current_segment.mod_fn += 1
                if (curr_flags ^ prev_flags) & MacOSFullHIDTracker.kCGEventFlagMaskAlphaShift:
                    current_segment.mod_caps += 1
                prev_flags = curr_flags

            # 5) 키보드 타건 & 리듬 & 특수키
            if curr_cnt["key_down"] > prev_cnt["key_down"]:
                any_activity = True
                diff_kd = curr_cnt["key_down"] - prev_cnt["key_down"]
                if last_key_event_mono is not None:
                    flight_ms = (now - last_key_event_mono) * 1000.0
                    if 5.0 <= flight_ms <= 2000.0:
                        current_segment.key_flight_times_ms.append(flight_ms)
                key_down_mono = now
                last_key_event_mono = now

                if curr_flags & (
                    MacOSFullHIDTracker.kCGEventFlagMaskCommand
                    | MacOSFullHIDTracker.kCGEventFlagMaskControl
                ):
                    current_segment.shortcut_combos += diff_kd

                if tracker.is_key_pressed(MacOSFullHIDTracker.KC_BACKSPACE) or tracker.is_key_pressed(
                    MacOSFullHIDTracker.KC_FORWARD_DELETE
                ):
                    current_segment.backspace_cnt += diff_kd
                elif tracker.is_key_pressed(MacOSFullHIDTracker.KC_RETURN) or tracker.is_key_pressed(
                    MacOSFullHIDTracker.KC_NUMPAD_ENTER
                ):
                    current_segment.enter_cnt += diff_kd
                elif tracker.is_key_pressed(MacOSFullHIDTracker.KC_TAB):
                    current_segment.tab_cnt += diff_kd
                elif tracker.is_key_pressed(MacOSFullHIDTracker.KC_SPACE):
                    current_segment.space_cnt += diff_kd
                elif tracker.is_key_pressed(MacOSFullHIDTracker.KC_ESCAPE):
                    current_segment.esc_cnt += diff_kd
                elif any(tracker.is_key_pressed(kc) for kc in MacOSFullHIDTracker.KC_ARROWS):
                    current_segment.arrow_cnt += diff_kd

            if curr_cnt["key_up"] > prev_cnt["key_up"]:
                any_activity = True
                if key_down_mono is not None:
                    hold_ms = (now - key_down_mono) * 1000.0
                    if 1.0 <= hold_ms <= 1500.0:
                        current_segment.key_hold_times_ms.append(hold_ms)
                    key_down_mono = None
                last_key_event_mono = now

            # 6) 유휴 시간(Idle) 갱신
            if any_activity:
                current_segment.active_step_count += 1
                idle_gap = now - current_segment.current_idle_start
                if idle_gap > current_segment.max_idle_gap:
                    current_segment.max_idle_gap = idle_gap
                current_segment.current_idle_start = now

            # 7) 활성 창(또는 사파리 탭) 변경 감지 및 시간순 구간(Segment) 분할
            latest_ctx = ctx_monitor.get_context()
            ctx_changed = (
                latest_ctx["app_name"] != current_segment.context["app_name"]
                or latest_ctx["window_title"] != current_segment.context["window_title"]
            )
            segment_elapsed = now - current_segment.start_mono

            should_split = False
            next_ctx = latest_ctx

            if ctx_changed and latest_ctx["app_name"] != "Unknown":
                if pending_ctx is None or (
                    pending_ctx["app_name"] != latest_ctx["app_name"]
                    or pending_ctx["window_title"] != latest_ctx["window_title"]
                ):
                    pending_ctx = latest_ctx
                    pending_ctx_since = now
                elif (now - pending_ctx_since) >= 0.30:
                    should_split = True
                    next_ctx = pending_ctx
                    pending_ctx = None
            else:
                pending_ctx = None
                if segment_elapsed >= MAX_SEGMENT_SECONDS:
                    should_split = True
                    next_ctx = current_segment.context

            if should_split:
                now_dt = datetime.now()
                row = current_segment.finalize_row(seq_num, now_dt, now, curr_cnt, curr_pos)
                completed_rows.append(row)
                print(
                    f"  ✓ [{row['시작_시간']}~{row['종료_시간']} ({row['체류_시간(초)']}s)] "
                    f"앱: {row['활성_앱(active_app)']} | 탭/제목: {row['창_탭_제목(window_title)'][:35]} | "
                    f"타건: {row['순수_타건(KeyUp)']}회, 좌클릭: {row['좌클릭_횟수']}회, "
                    f"스크롤: {row['휠_스크롤_이벤트']}회, 이동: {row['마우스_총이동거리(px)']}px"
                )
                seq_num += 1
                current_segment = WindowSegmentAccumulator(
                    next_ctx, now_dt, now, curr_cnt, curr_pos
                )

            # 30초마다 진행 상황 표시
            if (now - last_progress_print) >= 30.0:
                rem = max(0, int(round(end_timestamp - now)))
                print(f"⏱️  진행 중... (남은 시간: 약 {rem}초 | 현재 활성창: {current_segment.context['app_name']} - {current_segment.context['window_title'][:30]})")
                last_progress_print = now

            prev_cnt = curr_cnt
            prev_time = now

    except KeyboardInterrupt:
        print("\n⚠️ 사용자에 의해 측정이 조기 종료되었습니다. 현재까지의 데이터를 저장합니다.")

    # 마지막 구간 마감 처리
    final_now = time.monotonic()
    final_cnt = tracker.snapshot_counters()
    final_pos = tracker.get_cursor_position()
    if (final_now - current_segment.start_mono) >= 0.2:
        row = current_segment.finalize_row(seq_num, datetime.now(), final_now, final_cnt, final_pos)
        completed_rows.append(row)
        print(
            f"  ✓ [{row['시작_시간']}~{row['종료_시간']} ({row['체류_시간(초)']}s)] "
            f"앱: {row['활성_앱(active_app)']} | 탭/제목: {row['창_탭_제목(window_title)'][:35]} | "
            f"타건: {row['순수_타건(KeyUp)']}회, 좌클릭: {row['좌클릭_횟수']}회, "
            f"스크롤: {row['휠_스크롤_이벤트']}회, 이동: {row['마우스_총이동거리(px)']}px"
        )

    ctx_monitor.stop()
    end_wall_str = time.strftime("%H:%M:%S")

    # CSV 파일로 저장
    save_rows_to_csv(completed_rows, CSV_FILENAME)

    # 콘솔 요약 리포트 출력
    print("\n" + "=" * 80)
    print(f"📊 측정 완료 ({start_wall_str} ~ {end_wall_str}) | 총 {len(completed_rows)}개 시간순 활성창 구간 기록됨")
    print(f"💾 CSV 저장 경로: {CSV_FILENAME}")
    print("=" * 80)
    print(
        f"{'시간 구간':<19} | {'체류':>5} | {'활성 앱':<12} | {'서비스/탭 제목':<26} | {'타건':>5} | {'클릭':>4} | {'스크롤':>5} | {'이동(px)':>8}"
    )
    print("-" * 80)
    for r in completed_rows:
        t_range = f"{r['시작_시간']}~{r['종료_시간']}"
        dur = f"{r['체류_시간(초)']}s"
        app = r["활성_앱(active_app)"][:12]
        title_disp = f"[{r['서비스_구분(YouTube/Netflix등)']}] {r['창_탭_제목(window_title)']}"[:26]
        clicks = r["좌클릭_횟수"] + r["우클릭_횟수"] + r["특수버튼_총클릭"]
        print(
            f"{t_range:<19} | {dur:>5} | {app:<12} | {title_disp:<26} | "
            f"{r['순수_타건(KeyUp)']:>5} | {clicks:>4} | {r['휠_스크롤_이벤트']:>5} | {r['마우스_총이동거리(px)']:>8.1f}"
        )
    print("=" * 80)


if __name__ == "__main__":
    main()





"""
공부시간 측정 AI 앱 (v2) — Windows 창 컨텍스트(30컬럼) 및 시스템 동적 텔레메트리(37컬럼) 수집 엔진
외부 C 확장 없이 Windows 기본 Win32 API(user32, kernel32, psapi, iphlpapi, imm32, ole32)를
ctypes로 직접 호출하여 macOS 수집기와 100% 동일한 99컬럼 스키마를 생성합니다.
"""

from __future__ import annotations

import ctypes
from ctypes import (
    POINTER,
    Structure,
    byref,
    c_char,
    c_float,
    c_int,
    c_int32,
    c_long,
    c_size_t,
    c_ubyte,
    c_uint,
    c_uint16,
    c_uint32,
    c_uint64,
    c_ulong,
    c_void_p,
    c_wchar,
    c_wchar_p,
    sizeof,
)
import hashlib
import json
import os
import re
import socket
import sys
import time
from typing import Any

from schema_v2 import truncate_title_for_privacy

IS_WINDOWS = sys.platform == "win32"

MASKED_PRIVATE_APPS = {
    "kakaotalk",
    "카카오톡",
    "messages",
    "메시지",
    "mail",
    "outlook",
    "1password",
    "bitwarden",
    "keepass",
    "telegram",
    "wechat",
    "line",
    # 금융 · 공공 보안 프로그램 (3중 Hands-Off 및 제목 마스킹)
    "astx",
    "touchen",
    "nosstarter",
    "veraport",
    "inigline",
    "ksign",
    "anypin",
}

BANKING_SECURITY_PROCS = {
    "astx.exe",
    "nosstarter.npe",
    "nossvc.exe",
    "touchen_nxkey.exe",
    "veraport.exe",
    "iniline.exe",
    "ipinside.exe",
}

INCOGNITO_TITLE_SUFFIXES = (
    "- incognito",
    "- 시크릿 모드",
    "- inprivate",
    "- 시크릿 창",
    "— 사생활 보호 모드",
    "- private browsing",
    "(사생활 보호)",
    "[inprivate]",
)

BROWSER_EXES = {
    "chrome.exe",
    "msedge.exe",
    "whale.exe",
    "brave.exe",
    "firefox.exe",
    "vivaldi.exe",
    "arc.exe",
    "zen.exe",
}

TERMINAL_EXES = {
    "windowsterminal.exe",
    "cmd.exe",
    "powershell.exe",
    "pwsh.exe",
    "mintty.exe",
    "alacritty.exe",
    "wezterm-gui.exe",
}

TITLE_DOMAIN_HINTS: list[tuple[tuple[str, ...], str, str]] = [
    # 검색 결과 페이지 우선 매칭 ("유튜브 - Google 검색" 등이 youtube.com으로 오인식되는 것 방지)
    (("google 검색", "google search", " - google"), "google.com", "/search"),
    (("naver 통합검색", "네이버 통합검색", " : 네이버 검색"), "search.naver.com", "/search"),
    (("youtube shorts", "#shorts"), "youtube.com", "/shorts"),
    (("youtube", "유튜브"), "youtube.com", "/watch"),
    (("chatgpt",), "chatgpt.com", ""),
    (("claude",), "claude.ai", ""),
    (("gemini",), "gemini.google.com", ""),
    (("perplexity",), "perplexity.ai", ""),
    (("google docs", "google 문서"), "docs.google.com", "/document"),
    (("google slides", "google 프레젠테이션"), "docs.google.com", "/presentation"),
    (("google sheets", "google 스프레드시트"), "docs.google.com", "/spreadsheets"),
    (("naver 웹툰", "네이버 웹툰"), "comic.naver.com", "/webtoon"),
    (("네이버", "naver"), "naver.com", ""),
    (("나무위키", "namuwiki"), "namu.wiki", "/w"),
    (("에브리타임", "everytime"), "everytime.kr", ""),
    (("github",), "github.com", ""),
    (("stack overflow",), "stackoverflow.com", "/questions"),
    (("인프런", "inflearn"), "inflearn.com", ""),
    (("netflix", "넷플릭스"), "netflix.com", "/watch"),
    (("instagram", "인스타그램"), "instagram.com", ""),
    (("쿠팡", "coupang"), "coupang.com", ""),
    (("무신사", "musinsa"), "musinsa.com", ""),
    (("올리브영", "oliveyoung"), "oliveyoung.co.kr", ""),
]

# 창 제목에서 실제 파일 확장자로 인정할 화이트리스트 (URL 도메인 'www.google.com', 'news.kbs.co.kr' 오인식 차단)
VALID_DOC_EXTENSIONS = {
    ".py", ".ipynb", ".js", ".jsx", ".ts", ".tsx", ".html", ".css", ".scss",
    ".json", ".yaml", ".yml", ".toml", ".xml", ".csv", ".tsv", ".sql", ".sh",
    ".zsh", ".bash", ".bat", ".ps1", ".c", ".cpp", ".cc", ".h", ".hpp", ".rs",
    ".go", ".java", ".kt", ".swift", ".rb", ".php", ".r", ".jl", ".lua", ".dart",
    ".md", ".txt", ".rtf", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt",
    ".pptx", ".hwp", ".hwpx", ".tex", ".bib", ".png", ".jpg", ".jpeg", ".gif",
    ".svg", ".webp", ".psd", ".ai", ".fig", ".mp4", ".mov", ".mp3", ".wav",
    ".zip", ".tar", ".gz", ".log",
}


# =====================================================================
# Win32 ctypes 구조체 (Windows 구동 시에만 실제 바인딩)
# =====================================================================

class POINT(Structure):
    _fields_ = [("x", c_long), ("y", c_long)]


class RECT(Structure):
    _fields_ = [("left", c_long), ("top", c_long), ("right", c_long), ("bottom", c_long)]


class FILETIME(Structure):
    _fields_ = [("dwLowDateTime", c_uint32), ("dwHighDateTime", c_uint32)]


class MEMORYSTATUSEX(Structure):
    _fields_ = [
        ("dwLength", c_uint32),
        ("dwMemoryLoad", c_uint32),
        ("ullTotalPhys", c_uint64),
        ("ullAvailPhys", c_uint64),
        ("ullTotalPageFile", c_uint64),
        ("ullAvailPageFile", c_uint64),
        ("ullTotalVirtual", c_uint64),
        ("ullAvailVirtual", c_uint64),
        ("ullAvailExtendedVirtual", c_uint64),
    ]


class SYSTEM_POWER_STATUS(Structure):
    _fields_ = [
        ("ACLineStatus", c_ubyte),
        ("BatteryFlag", c_ubyte),
        ("BatteryLifePercent", c_ubyte),
        ("SystemStatusFlag", c_ubyte),
        ("BatteryLifeTime", c_uint32),
        ("BatteryFullLifeTime", c_uint32),
    ]


class PROCESS_MEMORY_COUNTERS(Structure):
    _fields_ = [
        ("cb", c_uint32),
        ("PageFaultCount", c_uint32),
        ("PeakWorkingSetSize", c_size_t),
        ("WorkingSetSize", c_size_t),
        ("QuotaPeakPagedPoolUsage", c_size_t),
        ("QuotaPagedPoolUsage", c_size_t),
        ("QuotaPeakNonPagedPoolUsage", c_size_t),
        ("QuotaNonPagedPoolUsage", c_size_t),
        ("PagefileUsage", c_size_t),
        ("PeakPagefileUsage", c_size_t),
    ]


class IO_COUNTERS(Structure):
    _fields_ = [
        ("ReadOperationCount", c_uint64),
        ("WriteOperationCount", c_uint64),
        ("OtherOperationCount", c_uint64),
        ("ReadTransferCount", c_uint64),
        ("WriteTransferCount", c_uint64),
        ("OtherTransferCount", c_uint64),
    ]


class CURSORINFO(Structure):
    _fields_ = [
        ("cbSize", c_uint32),
        ("flags", c_uint32),
        ("hCursor", c_void_p),
        ("ptScreenPos", POINT),
    ]


class GUITHREADINFO(Structure):
    _fields_ = [
        ("cbSize", c_uint32),
        ("flags", c_uint32),
        ("hwndActive", c_void_p),
        ("hwndFocus", c_void_p),
        ("hwndCapture", c_void_p),
        ("hwndMenuOwner", c_void_p),
        ("hwndMoveSize", c_void_p),
        ("hwndCaret", c_void_p),
        ("rcCaret", RECT),
    ]


class MONITORINFO(Structure):
    _fields_ = [
        ("cbSize", c_uint32),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", c_uint32),
    ]


class GUID(Structure):
    _fields_ = [
        ("Data1", c_uint32),
        ("Data2", c_uint16),
        ("Data3", c_uint16),
        ("Data4", c_ubyte * 8),
    ]


def _ft_to_u64(ft: FILETIME) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


class WinNativeContextAndTelemetry:
    """
    Windows 10/11 환경에서 3_window_context.csv (30컬럼) 및
    4_system_telemetry.csv (37컬럼)를 저부하로 생성하는 수집 엔진입니다.
    """

    def __init__(self, workspace_dir: str = ""):
        self.workspace_dir = workspace_dir
        self._last_mono = time.perf_counter()
        self._last_wall = time.time()
        self._prev_sys_idle = 0
        self._prev_sys_kernel = 0
        self._prev_sys_user = 0
        self._prev_proc_ticks: dict[int, tuple[int, float]] = {}
        self._ime_toggle_fallback = "English_ABC"
        self._banking_sec_active = 0
        self._last_heavy_scan_mono = 0.0
        self._cached_displays_json = "[]"
        self._cached_zstack_json = "[]"
        self._cached_ports = ""
        self._cached_gui_cnt = 1
        self._cached_docker = 0
        self._cached_net_rx = 0
        self._cached_net_tx = 0
        self._cached_disk_r = 0
        self._cached_disk_w = 0
        self._cached_net_mode = "wifi_or_lan"
        self._cached_vpn = 0
        self._cached_env_hash = self._compute_env_hash()
        self._cursor_map: dict[int, str] = {}
        self._self_elevated = False

        if IS_WINDOWS:
            self.user32 = ctypes.windll.user32
            self.kernel32 = ctypes.windll.kernel32
            self.psapi = ctypes.windll.psapi
            self.imm32 = ctypes.windll.imm32
            self.advapi32 = ctypes.windll.advapi32
            self._init_cursors()
            self._self_elevated = self._check_pid_elevated(os.getpid()) == 1
            self._prime_cpu_counters()

    def _compute_env_hash(self) -> str:
        try:
            host = socket.gethostname()
            ip = socket.gethostbyname(host)
            return hashlib.sha256(f"{host}:{ip}".encode("utf-8")).hexdigest()[:12]
        except Exception:
            return "local_env"

    def _init_cursors(self) -> None:
        if not IS_WINDOWS:
            return
        self.user32.LoadCursorW.argtypes = [c_void_p, c_void_p]
        self.user32.LoadCursorW.restype = c_void_p
        pairs = [
            (32512, "Arrow"),
            (32513, "IBeam"),
            (32649, "PointingHand"),
            (32515, "Crosshair"),
            (32642, "Resize"),
            (32643, "Resize"),
            (32644, "Resize"),
            (32645, "Resize"),
        ]
        for cid, name in pairs:
            h = self.user32.LoadCursorW(None, c_void_p(cid))
            if h:
                self._cursor_map[int(h)] = name

    def _prime_cpu_counters(self) -> None:
        idle, kern, user = FILETIME(), FILETIME(), FILETIME()
        if self.kernel32.GetSystemTimes(byref(idle), byref(kern), byref(user)):
            self._prev_sys_idle = _ft_to_u64(idle)
            self._prev_sys_kernel = _ft_to_u64(kern)
            self._prev_sys_user = _ft_to_u64(user)

    def notify_hangul_key_toggle(self) -> None:
        self._ime_toggle_fallback = (
            "Korean" if self._ime_toggle_fallback != "Korean" else "English_ABC"
        )

    def get_ime_language(self, hwnd: int) -> str:
        if not IS_WINDOWS or not hwnd:
            return self._ime_toggle_fallback
        try:
            tid = self.user32.GetWindowThreadProcessId(c_void_p(hwnd), None)
            gti = GUITHREADINFO()
            gti.cbSize = sizeof(GUITHREADINFO)
            target_hwnd = hwnd
            if self.user32.GetGUIThreadInfo(tid, byref(gti)) and gti.hwndFocus:
                target_hwnd = int(gti.hwndFocus)
            ime_hwnd = self.imm32.ImmGetDefaultIMEWnd(c_void_p(target_hwnd))
            if ime_hwnd:
                res = c_size_t(0)
                # WM_IME_CONTROL = 0x0283, IMC_GETOPENSTATUS = 0x0005
                ok = self.user32.SendMessageTimeoutW(
                    c_void_p(ime_hwnd),
                    0x0283,
                    0x0005,
                    0,
                    0x0002,  # SMTO_ABORTIFHUNG
                    60,
                    byref(res),
                )
                if ok:
                    lang = "Korean" if res.value != 0 else "English_ABC"
                    self._ime_toggle_fallback = lang
                    return lang
        except Exception:
            pass
        return self._ime_toggle_fallback

    def get_cursor_shape_name(self) -> str:
        if not IS_WINDOWS:
            return "Arrow"
        ci = CURSORINFO()
        ci.cbSize = sizeof(CURSORINFO)
        if self.user32.GetCursorInfo(byref(ci)) and ci.hCursor:
            return self._cursor_map.get(int(ci.hCursor), "Arrow")
        return "Arrow"

    def get_window_under_point(self, x: int, y: int) -> int:
        if not IS_WINDOWS:
            return 0
        pt = POINT(x, y)
        h = self.user32.WindowFromPoint(pt)
        return int(h) if h else 0

    def _is_uac_or_locked_desktop(self) -> tuple[int, int]:
        """(is_uac_or_secure_desktop, is_screen_locked) 반환."""
        if not IS_WINDOWS:
            return (0, 0)
        hdesk = self.user32.OpenInputDesktop(0, False, 0x0001)
        if not hdesk:
            # UAC 보안 데스크톱 또는 잠금화면 전환 시 일반 프로세스에서 OpenInputDesktop 실패
            return (1, 0)
        buf = ctypes.create_unicode_buffer(64)
        needed = c_uint32(0)
        self.user32.GetUserObjectInformationW(hdesk, 2, buf, sizeof(buf), byref(needed))
        self.user32.CloseDesktop(hdesk)
        desk_name = buf.value.lower()
        if desk_name and desk_name != "default":
            return (1, 1 if "winlogon" in desk_name else 0)
        return (0, 0)

    def is_secure_input_active(self, front_ctx: dict[str, Any] | None = None) -> int:
        uac_sec, _locked = self._is_uac_or_locked_desktop()
        if uac_sec or self._banking_sec_active:
            return 1
        if front_ctx:
            if front_ctx.get("focused_ui_subrole") == "AXSecureTextField":
                return 1
            aid = str(front_ctx.get("app_id", "")).lower()
            if any(p in aid for p in ("1password", "bitwarden", "keepass", "astx", "touchen")):
                return 1
        return 0

    def _check_pid_elevated(self, pid: int) -> int:
        """대상 프로세스가 관리자 권한인지 확인합니다 (UIPI 먹통 오판 방어용)."""
        if not IS_WINDOWS or pid <= 4:
            return 0
        # PROCESS_QUERY_INFORMATION (0x0400)가 ACCESS_DENIED(5)로 막히면 고권한(관리자/시스템) 창
        hproc = self.kernel32.OpenProcess(0x0400, False, c_uint32(pid))
        if not hproc:
            err = self.kernel32.GetLastError()
            return 1 if err == 5 and not self._self_elevated else 0
        elevated = 0
        htok = c_void_p()
        try:
            if self.advapi32.OpenProcessToken(hproc, 0x0008, byref(htok)) and htok:
                elev_val = c_uint32(0)
                ret_len = c_uint32(0)
                # TokenElevation = 20
                if self.advapi32.GetTokenInformation(
                    htok, 20, byref(elev_val), sizeof(elev_val), byref(ret_len)
                ):
                    elevated = 1 if (elev_val.value != 0 and not self._self_elevated) else 0
                self.kernel32.CloseHandle(htok)
        finally:
            self.kernel32.CloseHandle(hproc)
        return elevated

    def _get_proc_exe_and_name(self, pid: int) -> tuple[str, str]:
        if not IS_WINDOWS or pid <= 0:
            return ("unknown.exe", "Unknown")
        # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000 (관리자 프로세스 경로도 조회 가능)
        hproc = self.kernel32.OpenProcess(0x1000, False, c_uint32(pid))
        if not hproc:
            return ("system_elevated.exe", "ElevatedProcess")
        try:
            buf = ctypes.create_unicode_buffer(520)
            sz = c_uint32(520)
            if self.kernel32.QueryFullProcessImageNameW(hproc, 0, buf, byref(sz)):
                full_path = buf.value
                exe_base = os.path.basename(full_path).lower()
                stem = os.path.splitext(os.path.basename(full_path))[0]
                return (exe_base, stem)
        finally:
            self.kernel32.CloseHandle(hproc)
        return ("unknown.exe", "Unknown")

    def _get_window_title(self, hwnd: int) -> str:
        if not IS_WINDOWS or not hwnd:
            return ""
        length = self.user32.GetWindowTextLengthW(c_void_p(hwnd))
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(min(length + 2, 512))
        self.user32.GetWindowTextW(c_void_p(hwnd), buf, len(buf))
        return buf.value

    def _infer_browser_url_and_incog(self, app_id: str, raw_title: str) -> tuple[str, str, int]:
        t_low = raw_title.lower().strip()
        is_incog = 1 if any(sfx in t_low for sfx in INCOGNITO_TITLE_SUFFIXES) else 0
        if is_incog or app_id not in BROWSER_EXES:
            return ("", "", is_incog)
        for keywords, dom, path1 in TITLE_DOMAIN_HINTS:
            if any(kw in t_low for kw in keywords):
                return (dom, path1, 0)
        return ("", "", 0)

    def _extract_doc_ext_and_edited(self, raw_title: str) -> tuple[str, int]:
        t = raw_title.strip()
        edited = 1 if (t.startswith("*") or t.startswith("●") or " • " in t or t.endswith("*")) else 0
        # URL이 포함된 브라우저 로딩/권한 팝업 제목에서 도메인 조각(.google, .kbs 등)이 확장자로 오인식되는 것을 차단
        t_low = t.lower()
        if "http://" in t_low or "https://" in t_low or "www." in t_low:
            return ("", edited)
        ext = ""
        for m in re.finditer(r"(\.[a-zA-Z0-9]{1,6})\b", t):
            cand = m.group(1).lower()
            if cand in VALID_DOC_EXTENSIONS:
                ext = cand
                break
        return (ext, edited)

    def _sanitize_window_title(
        self, raw_title: str, app_name: str, app_id: str, is_incog: int, ui_subrole: str
    ) -> str:
        if is_incog:
            return "[Masked:Incognito]"
        if ui_subrole == "AXSecureTextField" or self._banking_sec_active:
            return "[Masked:SecureInput]"
        check_str = f"{app_name} {app_id}".lower()
        for priv in MASKED_PRIVATE_APPS:
            if priv in check_str:
                return f"[Masked:{app_name}]"
        # 개인정보 최소화: 영어 40자 / 한글 20자 분량만 보존 (공백 카운트 제외) (도메인·확장자 추론은 원본 제목으로 선계산됨)
        return truncate_title_for_privacy(raw_title)

    def refresh_main_thread_ui_state(self, now_m: float) -> None:
        if not IS_WINDOWS:
            return
        if (now_m - self._last_heavy_scan_mono) < 2.5:
            return
        self._last_heavy_scan_mono = now_m
        self._refresh_zstack_and_displays()
        self._refresh_process_ecosystem()

    def _refresh_zstack_and_displays(self) -> None:
        if not IS_WINDOWS:
            return
        z_list: list[dict[str, Any]] = []
        WNDENUMPROC = ctypes.WINFUNCTYPE(c_int, c_void_p, c_size_t)

        def _enum_cb(hwnd: int, _lparam: int) -> int:
            if len(z_list) >= 8:
                return 0
            if self.user32.IsWindowVisible(hwnd) and not self.user32.IsIconic(hwnd):
                rc = RECT()
                self.user32.GetWindowRect(hwnd, byref(rc))
                w = rc.right - rc.left
                h = rc.bottom - rc.top
                if w >= 120 and h >= 80:
                    pid_val = c_uint32(0)
                    self.user32.GetWindowThreadProcessId(hwnd, byref(pid_val))
                    app_id, _ = self._get_proc_exe_and_name(pid_val.value)
                    z_list.append({"id": int(hwnd), "app": app_id, "w": w, "h": h})
            return 1

        self.user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
        self._cached_zstack_json = json.dumps(z_list, separators=(",", ":"))

        # EnumDisplayMonitors로 개별 모니터(1~N대) 좌표·해상도·주모니터 여부 전수 수집 (macOS displays_json 규격 통일)
        disp_list: list[dict[str, Any]] = []
        try:
            MONENUMPROC = ctypes.WINFUNCTYPE(c_int, c_void_p, c_void_p, POINTER(RECT), c_size_t)

            def _mon_cb(hmon: int, _hdc: int, _lprc: Any, _data: int) -> int:
                mi = MONITORINFO()
                mi.cbSize = sizeof(MONITORINFO)
                if self.user32.GetMonitorInfoW(c_void_p(hmon), byref(mi)):
                    mx = int(mi.rcMonitor.left)
                    my = int(mi.rcMonitor.top)
                    mw = max(0, int(mi.rcMonitor.right - mi.rcMonitor.left))
                    mh = max(0, int(mi.rcMonitor.bottom - mi.rcMonitor.top))
                    is_main = 1 if (mi.dwFlags & 1) else 0
                    disp_list.append(
                        {
                            "id": len(disp_list) + 1,
                            "x": mx,
                            "y": my,
                            "w": mw,
                            "h": mh,
                            "main": is_main,
                        }
                    )
                return 1

            self.user32.EnumDisplayMonitors(None, None, MONENUMPROC(_mon_cb), 0)
        except Exception:
            disp_list = []

        if disp_list:
            self._cached_displays_json = json.dumps(disp_list, separators=(",", ":"))
        else:
            sw = self.user32.GetSystemMetrics(0)
            sh = self.user32.GetSystemMetrics(1)
            self._cached_displays_json = json.dumps(
                [{"id": 1, "x": 0, "y": 0, "w": sw, "h": sh, "main": 1}], separators=(",", ":")
            )

    def _refresh_process_ecosystem(self) -> None:
        """선택적 psutil 또는 Win32 프로세스 스냅샷으로 보안앱·Docker·디스크·네트워크 지표를 갱신합니다."""
        try:
            import psutil  # type: ignore

            names = set()
            gui_cnt = 0
            for p in psutil.process_iter(["name"]):
                nm = (p.info.get("name") or "").lower()
                if nm:
                    names.add(nm)
                    if nm.endswith(".exe"):
                        gui_cnt += 1
            self._banking_sec_active = 1 if (names & BANKING_SECURITY_PROCS) else 0
            self._cached_docker = 1 if any(x in names for x in ("docker.exe", "vmmem", "vmmemwsl")) else 0
            self._cached_gui_cnt = min(gui_cnt, 200)
            dio = psutil.disk_io_counters()
            if dio:
                self._cached_disk_r = int(dio.read_bytes)
                self._cached_disk_w = int(dio.write_bytes)
            nio = psutil.net_io_counters()
            if nio:
                self._cached_net_rx = int(nio.bytes_recv)
                self._cached_net_tx = int(nio.bytes_sent)
            stats = psutil.net_if_stats()
            self._cached_vpn = 1 if any(
                st.isup and any(vk in nic.lower() for vk in ("tun", "tap", "vpn", "wireguard", "tailscale"))
                for nic, st in stats.items()
            ) else 0
        except Exception:
            self._banking_sec_active = 0

    def capture_window_context(self) -> dict[str, Any]:
        if not IS_WINDOWS:
            return {
                "pid": 0,
                "app_id": "unknown",
                "app_name": "Unknown",
                "active_window_id": 0,
                "win_x": 0,
                "win_y": 0,
                "win_w": 0,
                "win_h": 0,
                "is_fullscreen": 0,
                "is_minimized": 0,
                "has_modal_sheet": 0,
                "is_elevated_window": 0,
                "virtual_desktop_id": 0,
                "is_os_launcher_open": 0,
                "sanitized_title": "",
                "doc_ext": "",
                "is_doc_edited": 0,
                "focused_ui_role": "",
                "focused_ui_subrole": "",
                "ui_scrollbar_pos_pct": -1.0,
                "selected_text_char_len": 0,
                "caret_char_offset": -1,
                "url_domain": "",
                "url_path_depth1": "",
                "is_incognito": 0,
                "displays_json": "[]",
                "onscreen_zstack_json": "[]",
            }

        hwnd = int(self.user32.GetForegroundWindow() or 0)
        pid_c = c_uint32(0)
        if hwnd:
            self.user32.GetWindowThreadProcessId(c_void_p(hwnd), byref(pid_c))
        pid = int(pid_c.value)
        app_id, app_name = self._get_proc_exe_and_name(pid)
        raw_title = self._get_window_title(hwnd)

        rc = RECT()
        if hwnd:
            self.user32.GetWindowRect(c_void_p(hwnd), byref(rc))
        win_x, win_y = int(rc.left), int(rc.top)
        win_w, win_h = max(0, int(rc.right - rc.left)), max(0, int(rc.bottom - rc.top))

        is_min = 1 if (hwnd and self.user32.IsIconic(c_void_p(hwnd))) else 0
        is_full = 0
        if hwnd and not is_min:
            hmon = self.user32.MonitorFromWindow(c_void_p(hwnd), 2)
            if hmon:
                mi = MONITORINFO()
                mi.cbSize = sizeof(MONITORINFO)
                if self.user32.GetMonitorInfoW(hmon, byref(mi)):
                    mw = mi.rcMonitor.right - mi.rcMonitor.left
                    mh = mi.rcMonitor.bottom - mi.rcMonitor.top
                    if win_w >= mw and win_h >= mh:
                        is_full = 1

        popup = int(self.user32.GetWindow(c_void_p(hwnd), 6) or 0) if hwnd else 0
        has_modal = 1 if (popup and popup != hwnd) else 0
        is_elev = self._check_pid_elevated(pid)
        is_launcher = (
            1
            if app_id in {"startmenuexperiencehost.exe", "searchhost.exe", "searchui.exe", "powertoys.powerlauncher.exe"}
            else 0
        )

        uac_sec, _ = self._is_uac_or_locked_desktop()
        ui_subrole = "AXSecureTextField" if (uac_sec or self._banking_sec_active) else ""
        url_dom, url_path1, is_incog = self._infer_browser_url_and_incog(app_id, raw_title)
        doc_ext, is_edited = self._extract_doc_ext_and_edited(raw_title)
        san_title = self._sanitize_window_title(raw_title, app_name, app_id, is_incog, ui_subrole)

        return {
            "pid": pid,
            "app_id": app_id,
            "app_name": app_name,
            "active_window_id": hwnd,
            "win_x": win_x,
            "win_y": win_y,
            "win_w": win_w,
            "win_h": win_h,
            "is_fullscreen": is_full,
            "is_minimized": is_min,
            "has_modal_sheet": has_modal,
            "is_elevated_window": is_elev,
            "virtual_desktop_id": 0,
            "is_os_launcher_open": is_launcher,
            "sanitized_title": san_title,
            "doc_ext": doc_ext,
            "is_doc_edited": is_edited,
            "focused_ui_role": "Window",
            "focused_ui_subrole": ui_subrole,
            "ui_scrollbar_pos_pct": -1.0,
            "selected_text_char_len": 0,
            "caret_char_offset": -1,
            "url_domain": url_dom,
            "url_path_depth1": url_path1,
            "is_incognito": is_incog,
            "displays_json": self._cached_displays_json,
            "onscreen_zstack_json": self._cached_zstack_json,
        }

    def _get_sys_cpu_pct(self) -> tuple[float, float]:
        idle, kern, user = FILETIME(), FILETIME(), FILETIME()
        if not self.kernel32.GetSystemTimes(byref(idle), byref(kern), byref(user)):
            return (0.0, 0.0)
        i_now, k_now, u_now = _ft_to_u64(idle), _ft_to_u64(kern), _ft_to_u64(user)
        di = max(0, i_now - self._prev_sys_idle)
        dk = max(0, k_now - self._prev_sys_kernel)
        du = max(0, u_now - self._prev_sys_user)
        self._prev_sys_idle, self._prev_sys_kernel, self._prev_sys_user = i_now, k_now, u_now
        total = dk + du
        if total <= 0:
            return (0.0, 0.0)
        sys_only = max(0, dk - di)
        return (round(min(100.0, du * 100.0 / total), 2), round(min(100.0, sys_only * 100.0 / total), 2))

    def _get_front_proc_stats(self, pid: int) -> tuple[float, float, int]:
        if not IS_WINDOWS or pid <= 4:
            return (0.0, 0.0, 1)
        hproc = self.kernel32.OpenProcess(0x1000 | 0x0010, False, c_uint32(pid))
        if not hproc:
            hproc = self.kernel32.OpenProcess(0x1000, False, c_uint32(pid))
        if not hproc:
            return (0.0, 0.0, 1)
        cpu_pct = 0.0
        mem_mb = 0.0
        try:
            ct, et, kt, ut = FILETIME(), FILETIME(), FILETIME(), FILETIME()
            now_m = time.perf_counter()
            if self.kernel32.GetProcessTimes(hproc, byref(ct), byref(et), byref(kt), byref(ut)):
                ticks = _ft_to_u64(kt) + _ft_to_u64(ut)
                prev = self._prev_proc_ticks.get(pid)
                if prev is not None:
                    dt = max(0.05, now_m - prev[1])
                    ncpu = max(1, os.cpu_count() or 1)
                    # FILETIME = 100ns 단위
                    cpu_pct = round(min(100.0 * ncpu, ((ticks - prev[0]) * 1e-7 / dt) * 100.0), 2)
                self._prev_proc_ticks[pid] = (ticks, now_m)
            pmc = PROCESS_MEMORY_COUNTERS()
            pmc.cb = sizeof(PROCESS_MEMORY_COUNTERS)
            if self.psapi.GetProcessMemoryInfo(hproc, byref(pmc), pmc.cb):
                mem_mb = round(pmc.WorkingSetSize / (1024.0 * 1024.0), 1)
        finally:
            self.kernel32.CloseHandle(hproc)
        return (cpu_pct, mem_mb, 1)

    def _is_windows_audio_playing(self) -> int:
        """WASAPI IAudioMeterInformation COM 인터페이스로 현재 스피커 출력 파형 유무를 감지합니다."""
        if not IS_WINDOWS:
            return 0
        try:
            ole32 = ctypes.windll.ole32
            ole32.CoInitializeEx(None, 0)
            CLSID_MMDeviceEnumerator = GUID(
                0xBCDE0395, 0xE52F, 0x467C, (c_ubyte * 8)(0x8E, 0x3D, 0xC4, 0x57, 0x92, 0x91, 0x69, 0x2E)
            )
            IID_IMMDeviceEnumerator = GUID(
                0xA95664D2, 0x9614, 0x4F35, (c_ubyte * 8)(0xA7, 0x46, 0xDE, 0x8D, 0xB6, 0x36, 0x17, 0xE6)
            )
            IID_IAudioMeterInformation = GUID(
                0xC02216F6, 0x8C67, 0x4B5B, (c_ubyte * 8)(0x9D, 0x00, 0xD0, 0x08, 0xE7, 0x3E, 0x00, 0x64)
            )
            p_enum = c_void_p()
            hr = ole32.CoCreateInstance(
                byref(CLSID_MMDeviceEnumerator),
                None,
                23,
                byref(IID_IMMDeviceEnumerator),
                byref(p_enum),
            )
            if hr != 0 or not p_enum:
                return 0
            # IMMDeviceEnumerator::GetDefaultAudioEndpoint (vtable index 4)
            vt_enum = ctypes.cast(p_enum, POINTER(POINTER(c_void_p))).contents
            GetDefaultAudioEndpoint = ctypes.WINFUNCTYPE(
                c_long, c_void_p, c_int, c_int, POINTER(c_void_p)
            )(vt_enum[4])
            ReleaseEnum = ctypes.WINFUNCTYPE(c_ulong, c_void_p)(vt_enum[2])
            p_dev = c_void_p()
            hr = GetDefaultAudioEndpoint(p_enum, 0, 1, byref(p_dev))
            ReleaseEnum(p_enum)
            if hr != 0 or not p_dev:
                return 0
            # IMMDevice::Activate (vtable index 3)
            vt_dev = ctypes.cast(p_dev, POINTER(POINTER(c_void_p))).contents
            Activate = ctypes.WINFUNCTYPE(
                c_long, c_void_p, POINTER(GUID), c_uint32, c_void_p, POINTER(c_void_p)
            )(vt_dev[3])
            ReleaseDev = ctypes.WINFUNCTYPE(c_ulong, c_void_p)(vt_dev[2])
            p_meter = c_void_p()
            hr = Activate(p_dev, byref(IID_IAudioMeterInformation), 23, None, byref(p_meter))
            ReleaseDev(p_dev)
            if hr != 0 or not p_meter:
                return 0
            # IAudioMeterInformation::GetPeakValue (vtable index 3)
            vt_meter = ctypes.cast(p_meter, POINTER(POINTER(c_void_p))).contents
            GetPeakValue = ctypes.WINFUNCTYPE(c_long, c_void_p, POINTER(c_float))(vt_meter[3])
            ReleaseMeter = ctypes.WINFUNCTYPE(c_ulong, c_void_p)(vt_meter[2])
            peak = c_float(0.0)
            GetPeakValue(p_meter, byref(peak))
            ReleaseMeter(p_meter)
            return 1 if peak.value > 0.0005 else 0
        except Exception:
            return 0

    def capture_system_telemetry(self, front_ctx: dict[str, Any]) -> list[Any]:
        now_ns = time.perf_counter_ns()
        ep_ms = int(time.time() * 1000)
        now_m = time.perf_counter()
        now_w = time.time()

        # 절전 복귀 감지 (벽시계 점프 > 단조시계 점프 + 15초)
        sleep_evt = "wake" if (now_w - self._last_wall) - (now_m - self._last_mono) > 15.0 else "none"
        self._last_mono, self._last_wall = now_m, now_w

        if not IS_WINDOWS:
            return [now_ns, ep_ms] + [0] * 35

        sps = SYSTEM_POWER_STATUS()
        batt_pct = -1
        ac_on = 1
        if self.kernel32.GetSystemPowerStatus(byref(sps)):
            if sps.BatteryFlag == 128 or sps.BatteryLifePercent == 255:
                batt_pct = -1
                ac_on = 1
            else:
                batt_pct = int(sps.BatteryLifePercent)
                ac_on = 1 if sps.ACLineStatus == 1 else 0

        cpu_u, cpu_s = self._get_sys_cpu_pct()
        f_pid = int(front_ctx.get("pid") or 0)
        f_cpu, f_mem, f_thr = self._get_front_proc_stats(f_pid)

        app_id = str(front_ctx.get("app_id", "")).lower()
        term_cpu = f_cpu if app_id in TERMINAL_EXES else 0.0
        term_fg = app_id if app_id in TERMINAL_EXES else ""
        term_child = 1 if app_id in TERMINAL_EXES else 0

        ms = MEMORYSTATUSEX()
        ms.dwLength = sizeof(MEMORYSTATUSEX)
        ram_pct = 0.0
        swap_mb = 0.0
        if self.kernel32.GlobalMemoryStatusEx(byref(ms)):
            ram_pct = round(float(ms.dwMemoryLoad), 1)
            used_page = max(0, int(ms.ullTotalPageFile) - int(ms.ullAvailPageFile))
            used_phys = max(0, int(ms.ullTotalPhys) - int(ms.ullAvailPhys))
            swap_mb = round(max(0, used_page - used_phys) / (1024.0 * 1024.0), 1)

        audio_on = self._is_windows_audio_playing()
        dom_low = str(front_ctx.get("url_domain", "")).lower()
        vdec_on = 1 if (audio_on and any(v in dom_low for v in ("youtube", "netflix", "inflearn", "tving"))) else 0

        _uac, locked = self._is_uac_or_locked_desktop()
        clip_seq = int(self.user32.GetClipboardSequenceNumber())

        return [
            now_ns,
            ep_ms,
            batt_pct,
            ac_on,
            sleep_evt,
            cpu_u,
            cpu_s,
            f_cpu,
            f_mem,
            f_thr,
            term_cpu,
            term_fg,
            term_child,
            0.0,        # gpu_device_util_pct
            vdec_on,    # gpu_video_decoder_active
            ram_pct,
            swap_mb,
            self._cached_disk_r,
            self._cached_disk_w,
            self._cached_net_rx,
            self._cached_net_tx,
            audio_on,
            "default_wasapi" if audio_on else "idle",
            "win_audio_default",
            0,          # is_mic_active
            locked,
            0,          # is_display_asleep
            0,          # is_screen_sharing
            clip_seq,
            0,          # is_notif_toast_visible
            0,          # fs_workspace_event
            self._cached_ports,
            self._cached_gui_cnt,
            self._cached_docker,
            self._cached_env_hash,
            self._cached_net_mode,
            self._cached_vpn,
        ]

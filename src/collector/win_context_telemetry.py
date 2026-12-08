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
from urllib.parse import urlparse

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

# 실제 활성창일 때만 Hands-Off(보안 입력 마스킹)를 거는 비밀번호·보안모듈 앱 식별자
SENSITIVE_FOREGROUND_APP_KEYWORDS = (
    "1password",
    "bitwarden",
    "keepass",
    "lastpass",
    "dashlane",
    "astx",
    "touchen",
    "nossvc",
    "nosstarter",
    "veraport",
    "iniline",
    "ipinside",
    "delfino",
    "anypin",
)

# 실제 활성 브라우저 탭이 금융·결제·공인인증·국세청 사이트일 때만 Hands-Off 적용
SENSITIVE_BANKING_DOMAINS = (
    "kbstar.com",
    "shinhan.com",
    "wooribank.com",
    "kebhana.com",
    "hanabank.com",
    "ibk.co.kr",
    "nonghyup.com",
    "nhbank.com",
    "kakaobank.com",
    "tossbank.com",
    "kbanknow.com",
    "sc.co.kr",
    "citibank.co.kr",
    "hometax.go.kr",
    "gov.kr",
    "wetax.go.kr",
    "kiwoom.com",
    "miraeasset.com",
    "samsungpop.com",
    "nhqv.com",
    "kbsec.com",
    "koreainvestment.com",
    "tossinvest.com",
    "upbit.com",
    "bithumb.com",
    "inicis.com",
    "kcp.co.kr",
    "tosspayments.com",
    "nicepay.co.kr",
    "pay.naver.com",
    "kakaopay.com",
)

SENSITIVE_BANKING_TITLE_KEYWORDS = (
    "인터넷뱅킹",
    "인터넷 뱅킹",
    "공인인증",
    "공동인증",
    "금융인증",
    "카드결제",
    "계좌이체",
    "비밀번호 입력",
    "간편인증",
)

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
    # 1) Google / Naver 세부 서비스 최우선 매칭 (포털 검색·일반 매칭보다 반드시 선행)
    (("google gemini", " - gemini", "제미나이"), "gemini.google.com", ""),
    (("google scholar", "구글 학술검색"), "scholar.google.com", "/scholar"),
    (("google ai studio", "aistudio"), "aistudio.google.com", ""),
    (("google colab", "colaboratory"), "colab.research.google.com", ""),
    (("google docs", "google 문서"), "docs.google.com", "/document"),
    (("google slides", "google 프레젠테이션"), "docs.google.com", "/presentation"),
    (("google sheets", "google 스프레드시트"), "docs.google.com", "/spreadsheets"),
    (("google drive", "google 드라이브"), "drive.google.com", ""),
    (("google calendar", "google 캘린더"), "calendar.google.com", ""),
    (("gmail",), "mail.google.com", ""),
    (("naver 웹툰", "네이버 웹툰", "네이버웹툰"), "comic.naver.com", "/webtoon"),
    (("네이버 시리즈", "naver series"), "series.naver.com", ""),
    (("네이버 쇼핑", "네이버플러스 스토어", "스마트스토어"), "shopping.naver.com", ""),
    (("네이버 뉴스", "naver news"), "news.naver.com", ""),
    (("네이버 블로그", "naver blog"), "blog.naver.com", ""),
    (("치지직", "chzzk"), "chzzk.naver.com", ""),
    # 2) 검색 결과 페이지 매칭 (" - google" 같은 과광범위 토큰 금지 -> 명시적 검색 꼬리표만 허용)
    (("google 검색", "google search", " - google 검색", " - google search"), "google.com", "/search"),
    (("naver 통합검색", "네이버 통합검색", " : 네이버 검색"), "search.naver.com", "/search"),
    ((" - bing",), "bing.com", "/search"),
    ((" at duckduckgo", "duckduckgo"), "duckduckgo.com", "/search"),
    # 3) 영상 · 음악 · 숏폼 · OTT (YouTube Music BGM을 일반 YouTube보다 먼저 분리)
    (("youtube music", "유튜브 뮤직"), "music.youtube.com", ""),
    (("youtube shorts", "#shorts"), "youtube.com", "/shorts"),
    (("youtube", "유튜브"), "youtube.com", "/watch"),
    (("쿠팡플레이", "coupang play"), "coupangplay.com", "/watch"),
    (("netflix", "넷플릭스"), "netflix.com", "/watch"),
    (("티빙", "tving"), "tving.com", "/watch"),
    (("웨이브", "wavve"), "wavve.com", "/watch"),
    (("디즈니+", "disney+"), "disneyplus.com", "/watch"),
    (("트위치", "twitch"), "twitch.tv", ""),
    (("아프리카tv", "soop"), "sooplive.co.kr", ""),
    # 4) 웹 AI 서비스 (C4 / R2)
    (("chatgpt",), "chatgpt.com", ""),
    (("claude",), "claude.ai", ""),
    (("gemini", "제미나이"), "gemini.google.com", ""),
    (("perplexity", "퍼플렉시티"), "perplexity.ai", ""),
    (("deepseek", "딥시크"), "deepseek.com", ""),
    (("microsoft copilot", "copilot"), "copilot.microsoft.com", ""),
    (("뤼튼", "wrtn"), "wrtn.ai", ""),
    (("poe - ", " - poe"), "poe.com", ""),
    # 5) 학술 논문 · 공식 기술문서 · 개발 블로그 (C6 자료 탐색·문서 정독)
    (("arxiv",), "arxiv.org", "/abs"),
    (("pubmed",), "pubmed.ncbi.nlm.nih.gov", ""),
    (("semantic scholar",), "semanticscholar.org", ""),
    (("ieee xplore", " - ieee"), "ieee.org", ""),
    (("sciencedirect",), "sciencedirect.com", ""),
    (("springer",), "springer.com", ""),
    (("dbpia", "디비피아"), "dbpia.co.kr", ""),
    (("riss", "학술연구정보서비스"), "riss.kr", ""),
    (("kci", "한국학술지인용색인"), "kci.go.kr", ""),
    (("mdn web docs", " - mdn"), "developer.mozilla.org", "/docs"),
    (("python 3.", "python documentation"), "docs.python.org", "/3"),
    (("pytorch",), "pytorch.org", "/docs"),
    (("tensorflow",), "tensorflow.org", ""),
    (("hugging face", "huggingface"), "huggingface.co", ""),
    (("read the docs", "readthedocs"), "readthedocs.io", ""),
    (("위키독스", "wikidocs"), "wikidocs.net", ""),
    (("stack overflow", "stackoverflow"), "stackoverflow.com", "/questions"),
    (("owasp",), "owasp.org", ""),
    (("kisa", "한국인터넷진흥원", "보호나라"), "kisa.or.kr", ""),
    (("velog", "벨로그"), "velog.io", ""),
    (("tistory", "티스토리"), "tistory.com", ""),
    ((" - medium", "medium.com"), "medium.com", ""),
    (("위키백과", "wikipedia"), "wikipedia.org", "/wiki"),
    # 6) 코드 저장소 · 노트북 (X1~X4)
    (("github", "깃허브"), "github.com", ""),
    (("gitlab",), "gitlab.com", ""),
    (("bitbucket",), "bitbucket.org", ""),
    (("kaggle",), "kaggle.com", ""),
    # 7) 온라인 강의 플랫폼 (C7)
    (("인프런", "inflearn"), "inflearn.com", ""),
    (("coursera", "코세라"), "coursera.org", ""),
    (("udemy", "유데미"), "udemy.com", ""),
    (("패스트캠퍼스", "fastcampus"), "fastcampus.co.kr", ""),
    (("부스트코스", "boostcourse"), "boostcourse.org", ""),
    (("kocw",), "kocw.net", ""),
    (("k-mooc", "케이무크"), "kmooc.kr", ""),
    # 8) 웹툰 · SNS (D5 / D4 / D2)
    (("카카오웹툰", "kakao webtoon"), "webtoon.kakao.com", ""),
    (("카카오페이지", "kakaopage"), "page.kakao.com", ""),
    (("리디", "ridibooks"), "ridibooks.com", ""),
    (("instagram", "인스타그램"), "instagram.com", ""),
    ((" / x", " on x:", "트위터", "twitter"), "x.com", ""),
    (("threads", "스레드"), "threads.net", ""),
    (("tiktok", "틱톡"), "tiktok.com", ""),
    (("facebook", "페이스북"), "facebook.com", ""),
    # 9) 커뮤니티 · 위키 · 쇼핑 (D3 웹 서핑)
    (("나무위키", "namuwiki"), "namu.wiki", "/w"),
    (("디시인사이드", "갤러리 - ", "마이너 갤러리"), "dcinside.com", ""),
    (("에펨코리아", "펨코", "fmkorea"), "fmkorea.com", ""),
    (("더쿠", "theqoo"), "theqoo.net", ""),
    (("루리웹", "ruliweb"), "ruliweb.com", ""),
    (("클리앙", "clien"), "clien.net", ""),
    (("인벤", "inven"), "inven.co.kr", ""),
    (("에브리타임", "everytime"), "everytime.kr", ""),
    (("블라인드", "teamblind"), "teamblind.com", ""),
    (("reddit", " : r/"), "reddit.com", "/r"),
    (("쿠팡", "coupang"), "coupang.com", ""),
    (("무신사", "musinsa"), "musinsa.com", ""),
    (("올리브영", "oliveyoung"), "oliveyoung.co.kr", ""),
    (("29cm",), "29cm.co.kr", ""),
    (("마켓컬리", "컬리 - ", "kurly"), "kurly.com", ""),
    (("알리익스프레스", "aliexpress"), "aliexpress.com", ""),
    (("11번가",), "11st.co.kr", ""),
    (("g마켓", "지마켓", "gmarket"), "gmarket.co.kr", ""),
    (("다나와", "danawa"), "danawa.com", ""),
    (("당근", "daangn"), "daangn.com", ""),
    # 10) 일반 포털 메인 폴백
    (("네이버", "naver"), "naver.com", ""),
    (("다음 뉴스", " - daum"), "daum.net", ""),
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


def extract_domain_and_path1(raw_url: str) -> tuple[str, str]:
    """
    브라우저 주소창 원문 URL에서 개인정보(검색어·영상ID·문서ID·파라미터)를 RAM에서 즉시 폐기하고
    오직 `(url_domain, url_path_depth1)` 2조각만 추출합니다.
    예: 'https://www.youtube.com/shorts/abc123?si=xyz' -> ('youtube.com', '/shorts')
    """
    u = (raw_url or "").strip()
    if not u or " " in u:
        return ("", "")
    u_low = u.lower()
    if u_low.startswith(("chrome://", "edge://", "about:", "file://", "javascript:", "data:", "view-source:")):
        return ("", "")
    if "://" not in u:
        if "." not in u.split("/", 1)[0]:
            return ("", "")
        u = "https://" + u
    try:
        parsed = urlparse(u)
    except Exception:
        return ("", "")
    host = (parsed.hostname or "").strip().lower()
    if not host or ("." not in host and host != "localhost"):
        return ("", "")
    if host.startswith("www."):
        host = host[4:]
    segs = [s for s in (parsed.path or "").split("/") if s]
    path1 = f"/{segs[0].lower()[:32]}" if segs else ""
    return (host, path1)


class VARIANT_I4(Structure):
    """COM IUIAutomation CreatePropertyCondition용 최소 24바이트 VARIANT (VT_I4=3)."""
    _fields_ = [
        ("vt", c_uint16),
        ("wReserved1", c_uint16),
        ("wReserved2", c_uint16),
        ("wReserved3", c_uint16),
        ("lVal", c_int32),
        ("pad", c_uint32),
        ("pad2", c_uint64),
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
        # UIA 주소창 URL / 선택 글자 수 저부하 캐시 (스레드 안전 · 0.45초 쓰로틀링)
        self._last_uia_url_mono = 0.0
        self._last_uia_url_key: tuple[int, str] = (0, "")
        self._cached_uia_url: tuple[str, str] = ("", "")
        self._last_uia_sel_mono = 0.0
        self._cached_uia_sel: int | None = None
        self._pdh = None
        self._pdh_gpu_query = c_void_p()
        self._pdh_gpu_counter = c_void_p()
        self._pdh_gpu_ready = False
        self._last_gpu_mono = 0.0
        self._cached_gpu_pct = 0.0

        if IS_WINDOWS:
            self.user32 = ctypes.windll.user32
            self.kernel32 = ctypes.windll.kernel32
            self.psapi = ctypes.windll.psapi
            self.imm32 = ctypes.windll.imm32
            self.advapi32 = ctypes.windll.advapi32
            self.ole32 = ctypes.windll.ole32
            self.oleaut32 = ctypes.windll.oleaut32
            self._setup_win32_signatures()
            self._init_cursors()
            self._self_elevated = self._check_pid_elevated(os.getpid()) == 1
            self._prime_cpu_counters()
            self._init_gpu_pdh_counter()

    def _setup_win32_signatures(self) -> None:
        if not IS_WINDOWS:
            return
        self._WNDENUMPROC = ctypes.WINFUNCTYPE(c_int, c_void_p, c_size_t)
        self._MONENUMPROC = ctypes.WINFUNCTYPE(c_int, c_void_p, c_void_p, POINTER(RECT), c_size_t)

        # user32
        self.user32.LoadCursorW.argtypes = [c_void_p, c_void_p]
        self.user32.LoadCursorW.restype = c_void_p
        self.user32.GetCursorInfo.argtypes = [POINTER(CURSORINFO)]
        self.user32.GetCursorInfo.restype = c_int
        self.user32.WindowFromPoint.argtypes = [POINT]
        self.user32.WindowFromPoint.restype = c_void_p
        self.user32.GetForegroundWindow.argtypes = []
        self.user32.GetForegroundWindow.restype = c_void_p
        self.user32.GetWindowThreadProcessId.argtypes = [c_void_p, POINTER(c_uint32)]
        self.user32.GetWindowThreadProcessId.restype = c_uint32
        self.user32.GetGUIThreadInfo.argtypes = [c_uint32, POINTER(GUITHREADINFO)]
        self.user32.GetGUIThreadInfo.restype = c_int
        self.user32.SendMessageTimeoutW.argtypes = [
            c_void_p,
            c_uint,
            c_size_t,
            c_size_t,
            c_uint,
            c_uint,
            POINTER(c_size_t),
        ]
        self.user32.SendMessageTimeoutW.restype = c_size_t
        self.user32.OpenInputDesktop.argtypes = [c_uint32, c_int, c_uint32]
        self.user32.OpenInputDesktop.restype = c_void_p
        self.user32.GetUserObjectInformationW.argtypes = [
            c_void_p,
            c_int,
            c_void_p,
            c_uint32,
            POINTER(c_uint32),
        ]
        self.user32.GetUserObjectInformationW.restype = c_int
        self.user32.CloseDesktop.argtypes = [c_void_p]
        self.user32.CloseDesktop.restype = c_int
        self.user32.GetWindowTextLengthW.argtypes = [c_void_p]
        self.user32.GetWindowTextLengthW.restype = c_int
        self.user32.GetWindowTextW.argtypes = [c_void_p, c_wchar_p, c_int]
        self.user32.GetWindowTextW.restype = c_int
        self.user32.IsWindowVisible.argtypes = [c_void_p]
        self.user32.IsWindowVisible.restype = c_int
        self.user32.IsIconic.argtypes = [c_void_p]
        self.user32.IsIconic.restype = c_int
        self.user32.GetWindowRect.argtypes = [c_void_p, POINTER(RECT)]
        self.user32.GetWindowRect.restype = c_int
        self.user32.EnumWindows.argtypes = [self._WNDENUMPROC, c_size_t]
        self.user32.EnumWindows.restype = c_int
        self.user32.MonitorFromWindow.argtypes = [c_void_p, c_uint32]
        self.user32.MonitorFromWindow.restype = c_void_p
        self.user32.GetMonitorInfoW.argtypes = [c_void_p, POINTER(MONITORINFO)]
        self.user32.GetMonitorInfoW.restype = c_int
        self.user32.EnumDisplayMonitors.argtypes = [
            c_void_p,
            c_void_p,
            self._MONENUMPROC,
            c_size_t,
        ]
        self.user32.EnumDisplayMonitors.restype = c_int
        self.user32.GetSystemMetrics.argtypes = [c_int]
        self.user32.GetSystemMetrics.restype = c_int
        self.user32.GetWindow.argtypes = [c_void_p, c_uint]
        self.user32.GetWindow.restype = c_void_p
        self.user32.GetClipboardSequenceNumber.argtypes = []
        self.user32.GetClipboardSequenceNumber.restype = c_uint32

        # imm32
        self.imm32.ImmGetDefaultIMEWnd.argtypes = [c_void_p]
        self.imm32.ImmGetDefaultIMEWnd.restype = c_void_p

        # kernel32
        self.kernel32.GetSystemTimes.argtypes = [
            POINTER(FILETIME),
            POINTER(FILETIME),
            POINTER(FILETIME),
        ]
        self.kernel32.GetSystemTimes.restype = c_int
        self.kernel32.OpenProcess.argtypes = [c_uint32, c_int, c_uint32]
        self.kernel32.OpenProcess.restype = c_void_p
        self.kernel32.CloseHandle.argtypes = [c_void_p]
        self.kernel32.CloseHandle.restype = c_int
        self.kernel32.GetLastError.argtypes = []
        self.kernel32.GetLastError.restype = c_uint32
        self.kernel32.QueryFullProcessImageNameW.argtypes = [
            c_void_p,
            c_uint32,
            c_wchar_p,
            POINTER(c_uint32),
        ]
        self.kernel32.QueryFullProcessImageNameW.restype = c_int
        self.kernel32.GetProcessTimes.argtypes = [
            c_void_p,
            POINTER(FILETIME),
            POINTER(FILETIME),
            POINTER(FILETIME),
            POINTER(FILETIME),
        ]
        self.kernel32.GetProcessTimes.restype = c_int
        self.kernel32.GetSystemPowerStatus.argtypes = [POINTER(SYSTEM_POWER_STATUS)]
        self.kernel32.GetSystemPowerStatus.restype = c_int
        self.kernel32.GlobalMemoryStatusEx.argtypes = [POINTER(MEMORYSTATUSEX)]
        self.kernel32.GlobalMemoryStatusEx.restype = c_int

        # advapi32 & psapi
        self.advapi32.OpenProcessToken.argtypes = [c_void_p, c_uint32, POINTER(c_void_p)]
        self.advapi32.OpenProcessToken.restype = c_int
        self.advapi32.GetTokenInformation.argtypes = [
            c_void_p,
            c_int,
            c_void_p,
            c_uint32,
            POINTER(c_uint32),
        ]
        self.advapi32.GetTokenInformation.restype = c_int
        self.psapi.GetProcessMemoryInfo.argtypes = [
            c_void_p,
            POINTER(PROCESS_MEMORY_COUNTERS),
            c_uint32,
        ]
        self.psapi.GetProcessMemoryInfo.restype = c_int

        # ole32
        self.ole32.CoInitializeEx.argtypes = [c_void_p, c_uint32]
        self.ole32.CoInitializeEx.restype = c_long
        self.ole32.CoUninitialize.argtypes = []
        self.ole32.CoUninitialize.restype = None
        self.ole32.CoCreateInstance.argtypes = [
            POINTER(GUID),
            c_void_p,
            c_uint32,
            POINTER(GUID),
            POINTER(c_void_p),
        ]
        self.ole32.CoCreateInstance.restype = c_long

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

    def _init_gpu_pdh_counter(self) -> None:
        """Windows 10/11 내장 pdh.dll로 GPU Engine 사용률 카운터를 초기화합니다 (한국어 OS 호환)."""
        if not IS_WINDOWS:
            return
        try:
            pdh = ctypes.windll.pdh
            pdh.PdhOpenQueryW.argtypes = [c_wchar_p, c_size_t, POINTER(c_void_p)]
            pdh.PdhOpenQueryW.restype = c_ulong
            pdh.PdhAddEnglishCounterW.argtypes = [c_void_p, c_wchar_p, c_size_t, POINTER(c_void_p)]
            pdh.PdhAddEnglishCounterW.restype = c_ulong
            pdh.PdhCollectQueryData.argtypes = [c_void_p]
            pdh.PdhCollectQueryData.restype = c_ulong
            pdh.PdhGetFormattedCounterArrayW.argtypes = [
                c_void_p,
                c_uint32,
                POINTER(c_uint32),
                POINTER(c_uint32),
                c_void_p,
            ]
            pdh.PdhGetFormattedCounterArrayW.restype = c_ulong

            q = c_void_p()
            c = c_void_p()
            if pdh.PdhOpenQueryW(None, 0, byref(q)) != 0 or not q:
                return
            if pdh.PdhAddEnglishCounterW(q, r"\GPU Engine(*)\Utilization Percentage", 0, byref(c)) != 0 or not c:
                return
            pdh.PdhCollectQueryData(q)
            self._pdh = pdh
            self._pdh_gpu_query = q
            self._pdh_gpu_counter = c
            self._pdh_gpu_ready = True
        except Exception:
            self._pdh_gpu_ready = False

    def _get_gpu_util_pct(self) -> float:
        """Windows 작업 관리자와 동일하게 GPU 엔진별(3D·VideoDecode 등) 합산 최대 사용률(%)을 반환합니다."""
        if not IS_WINDOWS or not self._pdh_gpu_ready or self._pdh is None:
            return 0.0
        now_m = time.perf_counter()
        if (now_m - self._last_gpu_mono) < 0.9:
            return self._cached_gpu_pct
        self._last_gpu_mono = now_m
        try:
            if self._pdh.PdhCollectQueryData(self._pdh_gpu_query) != 0:
                return self._cached_gpu_pct

            class _PDH_FMT_VAL(ctypes.Structure):
                _fields_ = [("CStatus", c_uint32), ("_pad", c_uint32), ("doubleValue", ctypes.c_double)]

            class _PDH_ITEM(ctypes.Structure):
                _fields_ = [("szName", c_wchar_p), ("FmtValue", _PDH_FMT_VAL)]

            PDH_FMT_DOUBLE = 0x00000200
            PDH_MORE_DATA = 0x800007D2
            buf_size = c_uint32(0)
            item_cnt = c_uint32(0)
            st = self._pdh.PdhGetFormattedCounterArrayW(
                self._pdh_gpu_counter, PDH_FMT_DOUBLE, byref(buf_size), byref(item_cnt), None
            )
            if st not in (0, PDH_MORE_DATA) or buf_size.value == 0:
                return self._cached_gpu_pct

            raw_buf = (c_ubyte * buf_size.value)()
            st2 = self._pdh.PdhGetFormattedCounterArrayW(
                self._pdh_gpu_counter, PDH_FMT_DOUBLE, byref(buf_size), byref(item_cnt), ctypes.byref(raw_buf)
            )
            if st2 != 0 or item_cnt.value == 0:
                return self._cached_gpu_pct

            items = ctypes.cast(raw_buf, POINTER(_PDH_ITEM))
            eng_sums: dict[str, float] = {}
            for i in range(item_cnt.value):
                it = items[i]
                if it.FmtValue.CStatus not in (0, 1):
                    continue
                val = float(it.FmtValue.doubleValue)
                if not (0.0 <= val <= 100.0):
                    continue
                nm = (it.szName or "").lower()
                # 인스턴스명에서 engtype_3d / engtype_videodecode 등 엔진 종류 추출
                eng_key = "all"
                pos = nm.find("engtype_")
                if pos >= 0:
                    eng_key = nm[pos:]
                eng_sums[eng_key] = eng_sums.get(eng_key, 0.0) + val

            gpu_pct = min(100.0, max(eng_sums.values())) if eng_sums else 0.0
            self._cached_gpu_pct = round(gpu_pct, 1)
            return self._cached_gpu_pct
        except Exception:
            return self._cached_gpu_pct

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
        self.user32.GetUserObjectInformationW(c_void_p(hdesk), 2, buf, sizeof(buf), byref(needed))
        self.user32.CloseDesktop(c_void_p(hdesk))
        desk_name = buf.value.lower()
        if desk_name and desk_name != "default":
            return (1, 1 if "winlogon" in desk_name else 0)
        return (0, 0)

    def _is_sensitive_foreground(self, app_id: str, app_name: str, raw_title: str, url_dom: str) -> bool:
        """
        백그라운드에 상주하는 한국 금융 보안 서비스(veraport/astx/nossvc 등)만으로 전체 세션을 마스킹하지 않고,
        실제 현재 활성창(전면 창)이 비밀번호 관리앱·보안모듈 창 또는 금융·결제·인증 사이트일 때만 True를 반환합니다.
        """
        chk_app = f"{app_id} {app_name}".lower()
        if any(k in chk_app for k in SENSITIVE_FOREGROUND_APP_KEYWORDS):
            return True
        dom_low = (url_dom or "").strip().lower()
        if dom_low and any(bdom in dom_low for bdom in SENSITIVE_BANKING_DOMAINS):
            return True
        t_low = (raw_title or "").strip().lower()
        if t_low and any(kw in t_low for kw in SENSITIVE_BANKING_TITLE_KEYWORDS):
            return True
        return False

    def is_secure_input_active(self, front_ctx: dict[str, Any] | None = None) -> int:
        uac_sec, _locked = self._is_uac_or_locked_desktop()
        if uac_sec:
            return 1
        if front_ctx:
            if front_ctx.get("focused_ui_subrole") == "AXSecureTextField":
                return 1
            aid = str(front_ctx.get("app_id", "")).lower()
            aname = str(front_ctx.get("app_name", "")).lower()
            dom = str(front_ctx.get("url_domain", "")).lower()
            if self._is_sensitive_foreground(aid, aname, "", dom):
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
            if self.advapi32.OpenProcessToken(c_void_p(hproc), 0x0008, byref(htok)) and htok:
                elev_val = c_uint32(0)
                ret_len = c_uint32(0)
                # TokenElevation = 20
                if self.advapi32.GetTokenInformation(
                    htok, 20, byref(elev_val), sizeof(elev_val), byref(ret_len)
                ):
                    elevated = 1 if (elev_val.value != 0 and not self._self_elevated) else 0
                self.kernel32.CloseHandle(htok)
        finally:
            self.kernel32.CloseHandle(c_void_p(hproc))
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
            if self.kernel32.QueryFullProcessImageNameW(c_void_p(hproc), 0, buf, byref(sz)):
                full_path = buf.value
                exe_base = os.path.basename(full_path).lower()
                stem = os.path.splitext(os.path.basename(full_path))[0]
                return (exe_base, stem)
        finally:
            self.kernel32.CloseHandle(c_void_p(hproc))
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

    def _read_browser_url_via_uia(self, hwnd: int, raw_title: str) -> tuple[str, str]:
        """
        Windows UI Automation으로 활성 브라우저(Chrome/Edge/Whale/Brave/Firefox 등) 주소창의
        URL을 RAM에서만 잠시 읽어 `extract_domain_and_path1()`으로 즉시 잘라 반환합니다.
        (전체 URL·검색어·영상ID는 절대 보관·저장하지 않음, 권한 팝업 0개)
        """
        if not IS_WINDOWS or not hwnd:
            return ("", "")
        now_m = time.perf_counter()
        cache_key = (int(hwnd), raw_title)
        if cache_key == self._last_uia_url_key and (now_m - self._last_uia_url_mono) < 0.45:
            return self._cached_uia_url

        dom, path1 = ("", "")
        # 1순위: uiautomation 패키지가 설치된 환경이면 안전하게 주소창 EditControl 조회
        try:
            import uiautomation as auto  # type: ignore

            win_ctrl = auto.ControlFromHandle(int(hwnd))
            if win_ctrl is not None:
                for kw in ("주소창", "주소 및 검색창", "Address and search bar", "Search or enter address", "URL"):
                    edit = win_ctrl.EditControl(searchDepth=8, SubName=kw)
                    if edit.Exists(0, 0):
                        val = edit.GetValuePattern().Value
                        d_try, p_try = extract_domain_and_path1(str(val or ""))
                        if d_try:
                            dom, path1 = d_try, p_try
                            break
        except Exception:
            pass

        # 2순위: 외부 패키지 없는 순수 ctypes COM IUIAutomation (Edit ControlType=50004 전수 스캔)
        if not dom:
            need_uninit = False
            try:
                hr_init = int(self.ole32.CoInitializeEx(None, 0))
                if hr_init in (0, 1):
                    need_uninit = True
                CLSID_CUIAutomation = GUID(
                    0xFF48DBA4, 0x60EF, 0x4201, (c_ubyte * 8)(0xAA, 0x87, 0x54, 0x10, 0x3E, 0xEF, 0x59, 0x4E)
                )
                IID_IUIAutomation = GUID(
                    0x30CBE57D, 0xD9D0, 0x452A, (c_ubyte * 8)(0xAB, 0x13, 0x7A, 0xC5, 0xAC, 0x48, 0x25, 0xEE)
                )
                p_uia = c_void_p()
                hr = self.ole32.CoCreateInstance(
                    byref(CLSID_CUIAutomation), None, 23, byref(IID_IUIAutomation), byref(p_uia)
                )
                if hr == 0 and p_uia:
                    vt_uia = ctypes.cast(p_uia, POINTER(POINTER(c_void_p))).contents
                    Release = ctypes.WINFUNCTYPE(c_ulong, c_void_p)
                    ElementFromHandle = ctypes.WINFUNCTYPE(c_long, c_void_p, c_void_p, POINTER(c_void_p))(vt_uia[6])
                    CreatePropertyCondition = ctypes.WINFUNCTYPE(
                        c_long, c_void_p, c_int, VARIANT_I4, POINTER(c_void_p)
                    )(vt_uia[23])

                    p_win = c_void_p()
                    p_cond = c_void_p()
                    p_arr = c_void_p()
                    try:
                        if ElementFromHandle(p_uia, c_void_p(hwnd), byref(p_win)) == 0 and p_win:
                            var_edit = VARIANT_I4(vt=3, lVal=50004)  # UIA_EditControlTypeId = 50004
                            # UIA_ControlTypePropertyId = 30003
                            if CreatePropertyCondition(p_uia, 30003, var_edit, byref(p_cond)) == 0 and p_cond:
                                vt_el = ctypes.cast(p_win, POINTER(POINTER(c_void_p))).contents
                                FindAll = ctypes.WINFUNCTYPE(
                                    c_long, c_void_p, c_int, c_void_p, POINTER(c_void_p)
                                )(vt_el[6])
                                # TreeScope_Descendants = 4
                                if FindAll(p_win, 4, p_cond, byref(p_arr)) == 0 and p_arr:
                                    vt_arr = ctypes.cast(p_arr, POINTER(POINTER(c_void_p))).contents
                                    GetLen = ctypes.WINFUNCTYPE(c_long, c_void_p, POINTER(c_int))(vt_arr[3])
                                    GetElem = ctypes.WINFUNCTYPE(c_long, c_void_p, c_int, POINTER(c_void_p))(vt_arr[4])
                                    cnt = c_int(0)
                                    GetLen(p_arr, byref(cnt))
                                    for idx in range(min(cnt.value, 12)):
                                        p_item = c_void_p()
                                        if GetElem(p_arr, idx, byref(p_item)) != 0 or not p_item:
                                            continue
                                        p_vp = c_void_p()
                                        try:
                                            vt_it = ctypes.cast(p_item, POINTER(POINTER(c_void_p))).contents
                                            GetPat = ctypes.WINFUNCTYPE(
                                                c_long, c_void_p, c_int, POINTER(c_void_p)
                                            )(vt_it[16])
                                            # UIA_ValuePatternId = 10002
                                            if GetPat(p_item, 10002, byref(p_vp)) == 0 and p_vp:
                                                vt_vp = ctypes.cast(p_vp, POINTER(POINTER(c_void_p))).contents
                                                GetVal = ctypes.WINFUNCTYPE(c_long, c_void_p, POINTER(c_void_p))(vt_vp[4])
                                                bstr_ptr = c_void_p()
                                                if GetVal(p_vp, byref(bstr_ptr)) == 0 and bstr_ptr.value:
                                                    try:
                                                        raw_val = ctypes.wstring_at(bstr_ptr.value)
                                                        d_try, p_try = extract_domain_and_path1(raw_val)
                                                        if d_try:
                                                            dom, path1 = d_try, p_try
                                                            break
                                                    finally:
                                                        self.oleaut32.SysFreeString(bstr_ptr)
                                        finally:
                                            if p_vp:
                                                Release(ctypes.cast(p_vp, POINTER(POINTER(c_void_p))).contents[2])(p_vp)
                                            Release(ctypes.cast(p_item, POINTER(POINTER(c_void_p))).contents[2])(p_item)
                    finally:
                        if p_arr:
                            Release(ctypes.cast(p_arr, POINTER(POINTER(c_void_p))).contents[2])(p_arr)
                        if p_cond:
                            Release(ctypes.cast(p_cond, POINTER(POINTER(c_void_p))).contents[2])(p_cond)
                        if p_win:
                            Release(ctypes.cast(p_win, POINTER(POINTER(c_void_p))).contents[2])(p_win)
                        Release(vt_uia[2])(p_uia)
            except Exception:
                pass
            finally:
                if need_uninit:
                    try:
                        self.ole32.CoUninitialize()
                    except Exception:
                        pass

        self._last_uia_url_mono = now_m
        self._last_uia_url_key = cache_key
        self._cached_uia_url = (dom, path1)
        return (dom, path1)

    def _get_selected_text_char_len(self, hwnd: int, ui_subrole: str) -> int | None:
        """
        현재 포커스된 컨트롤에서 드래그·블록 선택된 글자의 '길이(숫자)'만 추출합니다.
        (원문 텍스트는 즉시 폐기, 보안 입력창은 원천 제외, 미지원·조회 실패 시 0 대신 None(CSV NaN) 반환)
        """
        if not IS_WINDOWS or not hwnd or ui_subrole == "AXSecureTextField":
            return None
        now_m = time.perf_counter()
        if (now_m - self._last_uia_sel_mono) < 0.45:
            return self._cached_uia_sel

        sel_len: int | None = None
        # 1순위: Win32 Edit/RichEdit(메모장 등) 고속 EM_GETSEL(0x00B0) — 0.01ms 무부하
        try:
            pid_val = c_uint32(0)
            tid = self.user32.GetWindowThreadProcessId(c_void_p(hwnd), byref(pid_val))
            gti = GUITHREADINFO()
            gti.cbSize = sizeof(GUITHREADINFO)
            if tid and self.user32.GetGUIThreadInfo(tid, byref(gti)) and gti.hwndFocus:
                start_pos = c_uint32(0)
                end_pos = c_uint32(0)
                res_out = c_size_t(0)
                # EM_GETSEL = 0x00B0, SMTO_ABORTIFHUNG = 0x0002, timeout = 30ms
                ok = self.user32.SendMessageTimeoutW(
                    gti.hwndFocus,
                    0x00B0,
                    ctypes.addressof(start_pos),
                    ctypes.addressof(end_pos),
                    0x0002,
                    30,
                    byref(res_out),
                )
                if ok and (end_pos.value != start_pos.value or end_pos.value > 0):
                    diff = abs(int(end_pos.value) - int(start_pos.value))
                    if 0 <= diff <= 500000:
                        sel_len = diff
        except Exception:
            pass

        # 2순위: 순수 ctypes COM IUIAutomation GetFocusedElement -> TextPattern(10014) -> GetSelection
        if sel_len is None:
            need_uninit = False
            try:
                hr_init = int(self.ole32.CoInitializeEx(None, 0))
                if hr_init in (0, 1):
                    need_uninit = True
                CLSID_CUIAutomation = GUID(
                    0xFF48DBA4, 0x60EF, 0x4201, (c_ubyte * 8)(0xAA, 0x87, 0x54, 0x10, 0x3E, 0xEF, 0x59, 0x4E)
                )
                IID_IUIAutomation = GUID(
                    0x30CBE57D, 0xD9D0, 0x452A, (c_ubyte * 8)(0xAB, 0x13, 0x7A, 0xC5, 0xAC, 0x48, 0x25, 0xEE)
                )
                p_uia = c_void_p()
                if self.ole32.CoCreateInstance(
                    byref(CLSID_CUIAutomation), None, 23, byref(IID_IUIAutomation), byref(p_uia)
                ) == 0 and p_uia:
                    vt_uia = ctypes.cast(p_uia, POINTER(POINTER(c_void_p))).contents
                    Release = ctypes.WINFUNCTYPE(c_ulong, c_void_p)
                    GetFocusedElement = ctypes.WINFUNCTYPE(c_long, c_void_p, POINTER(c_void_p))(vt_uia[8])
                    p_foc = c_void_p()
                    p_tp = c_void_p()
                    p_rarr = c_void_p()
                    try:
                        if GetFocusedElement(p_uia, byref(p_foc)) == 0 and p_foc:
                            vt_foc = ctypes.cast(p_foc, POINTER(POINTER(c_void_p))).contents
                            GetPat = ctypes.WINFUNCTYPE(c_long, c_void_p, c_int, POINTER(c_void_p))(vt_foc[16])
                            # UIA_TextPatternId = 10014
                            if GetPat(p_foc, 10014, byref(p_tp)) == 0 and p_tp:
                                vt_tp = ctypes.cast(p_tp, POINTER(POINTER(c_void_p))).contents
                                GetSelection = ctypes.WINFUNCTYPE(c_long, c_void_p, POINTER(c_void_p))(vt_tp[5])
                                if GetSelection(p_tp, byref(p_rarr)) == 0 and p_rarr:
                                    vt_ra = ctypes.cast(p_rarr, POINTER(POINTER(c_void_p))).contents
                                    GetLen = ctypes.WINFUNCTYPE(c_long, c_void_p, POINTER(c_int))(vt_ra[3])
                                    GetElem = ctypes.WINFUNCTYPE(c_long, c_void_p, c_int, POINTER(c_void_p))(vt_ra[4])
                                    cnt = c_int(0)
                                    GetLen(p_rarr, byref(cnt))
                                    total_chars = 0
                                    for idx in range(min(cnt.value, 4)):
                                        p_rng = c_void_p()
                                        if GetElem(p_rarr, idx, byref(p_rng)) != 0 or not p_rng:
                                            continue
                                        try:
                                            vt_rg = ctypes.cast(p_rng, POINTER(POINTER(c_void_p))).contents
                                            GetText = ctypes.WINFUNCTYPE(
                                                c_long, c_void_p, c_int, POINTER(c_void_p)
                                            )(vt_rg[12])
                                            bstr_ptr = c_void_p()
                                            # maxLength=4096 상한 (원문은 len만 세고 즉시 SysFreeString 폐기)
                                            if GetText(p_rng, 4096, byref(bstr_ptr)) == 0 and bstr_ptr.value:
                                                try:
                                                    raw_txt = ctypes.wstring_at(bstr_ptr.value)
                                                    cleaned = (
                                                        raw_txt.replace("\ufffc", "")
                                                        .replace("\u200b", "")
                                                        .replace("\ufeff", "")
                                                        .replace("\x00", "")
                                                        .strip()
                                                    )
                                                    total_chars += len(cleaned)
                                                finally:
                                                    self.oleaut32.SysFreeString(bstr_ptr)
                                        finally:
                                            Release(ctypes.cast(p_rng, POINTER(POINTER(c_void_p))).contents[2])(p_rng)
                                    sel_len = total_chars
                    finally:
                        if p_rarr:
                            Release(ctypes.cast(p_rarr, POINTER(POINTER(c_void_p))).contents[2])(p_rarr)
                        if p_tp:
                            Release(ctypes.cast(p_tp, POINTER(POINTER(c_void_p))).contents[2])(p_tp)
                        if p_foc:
                            Release(ctypes.cast(p_foc, POINTER(POINTER(c_void_p))).contents[2])(p_foc)
                        Release(vt_uia[2])(p_uia)
            except Exception:
                pass
            finally:
                if need_uninit:
                    try:
                        self.ole32.CoUninitialize()
                    except Exception:
                        pass

        self._last_uia_sel_mono = now_m
        self._cached_uia_sel = sel_len
        return sel_len

    def _infer_browser_url_and_incog(self, app_id: str, raw_title: str, hwnd: int = 0) -> tuple[str, str, int]:
        t_low = raw_title.lower().strip()
        is_incog = 1 if any(sfx in t_low for sfx in INCOGNITO_TITLE_SUFFIXES) else 0
        if is_incog or app_id not in BROWSER_EXES:
            return ("", "", is_incog)
        # 1순위: UI Automation 실제 주소창에서 RAM 즉시 절삭한 (도메인, 1단계경로) 추출 (/shorts, gemini 등 100% 정확)
        if hwnd:
            uia_dom, uia_path1 = self._read_browser_url_via_uia(hwnd, raw_title)
            if uia_dom:
                return (uia_dom, uia_path1, 0)
        # 2순위 폴백: 창 제목 힌트 테이블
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
        if ui_subrole == "AXSecureTextField":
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

        def _enum_cb(hwnd: int, _lparam: int) -> int:
            if len(z_list) >= 8:
                return 0
            if not hwnd:
                return 1
            hw_ptr = c_void_p(hwnd)
            if self.user32.IsWindowVisible(hw_ptr) and not self.user32.IsIconic(hw_ptr):
                rc = RECT()
                self.user32.GetWindowRect(hw_ptr, byref(rc))
                w = rc.right - rc.left
                h = rc.bottom - rc.top
                if w >= 120 and h >= 80:
                    pid_val = c_uint32(0)
                    self.user32.GetWindowThreadProcessId(hw_ptr, byref(pid_val))
                    app_id, _ = self._get_proc_exe_and_name(pid_val.value)
                    z_list.append({"id": int(hwnd), "app": app_id, "w": w, "h": h})
            return 1

        self.user32.EnumWindows(self._WNDENUMPROC(_enum_cb), 0)
        self._cached_zstack_json = json.dumps(z_list, separators=(",", ":"))

        # EnumDisplayMonitors로 개별 모니터(1~N대) 좌표·해상도·주모니터 여부 전수 수집 (macOS displays_json 규격 통일)
        disp_list: list[dict[str, Any]] = []
        try:
            def _mon_cb(hmon: int, _hdc: int, _lprc: Any, _data: int) -> int:
                if not hmon:
                    return 1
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

            self.user32.EnumDisplayMonitors(None, None, self._MONENUMPROC(_mon_cb), 0)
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
            # 백그라운드 상주 보안 서비스는 참고 플래그로만 유지하고 전역 마스킹에는 사용하지 않음
            self._banking_sec_active = 0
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
                if self.user32.GetMonitorInfoW(c_void_p(hmon), byref(mi)):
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
        url_dom, url_path1, is_incog = self._infer_browser_url_and_incog(app_id, raw_title, hwnd=hwnd)
        is_front_sensitive = self._is_sensitive_foreground(app_id, app_name, raw_title, url_dom)
        ui_subrole = "AXSecureTextField" if (uac_sec or is_front_sensitive) else ""
        doc_ext, is_edited = self._extract_doc_ext_and_edited(raw_title)
        san_title = self._sanitize_window_title(raw_title, app_name, app_id, is_incog, ui_subrole)
        sel_char_len = self._get_selected_text_char_len(hwnd, ui_subrole)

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
            "selected_text_char_len": "" if sel_char_len is None else sel_char_len,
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
            if self.kernel32.GetProcessTimes(c_void_p(hproc), byref(ct), byref(et), byref(kt), byref(ut)):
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
            if self.psapi.GetProcessMemoryInfo(c_void_p(hproc), byref(pmc), pmc.cb):
                mem_mb = round(pmc.WorkingSetSize / (1024.0 * 1024.0), 1)
        finally:
            self.kernel32.CloseHandle(c_void_p(hproc))
        return (cpu_pct, mem_mb, 1)

    def _is_windows_audio_playing(self) -> int:
        """WASAPI IAudioMeterInformation COM 인터페이스로 현재 스피커 출력 파형 유무를 감지합니다."""
        if not IS_WINDOWS:
            return 0
        need_uninit = False
        try:
            # S_OK(0) 또는 S_FALSE(1) 반환 시 반드시 CoUninitialize() 쌍 호출 필요
            # RPC_E_CHANGED_MODE(-2147417850)는 이미 STA로 초기화된 스레드이므로 해제하지 않고 진행
            hr_init = int(self.ole32.CoInitializeEx(None, 0))
            if hr_init in (0, 1):
                need_uninit = True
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
            hr = self.ole32.CoCreateInstance(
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
        finally:
            if need_uninit:
                try:
                    self.ole32.CoUninitialize()
                except Exception:
                    pass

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
        is_pure_music = (dom_low == "music.youtube.com") or any(
            m in app_id for m in ("spotify", "melon", "applemusic", "itunes", "foobar2000")
        )
        is_video_site = any(
            v in dom_low
            for v in (
                "youtube.com",
                "netflix",
                "inflearn",
                "tving",
                "wavve",
                "coupangplay",
                "disneyplus",
                "chzzk",
                "twitch",
                "sooplive",
                "tiktok",
                "coursera",
                "udemy",
                "fastcampus",
                "boostcourse",
                "kocw",
                "kmooc",
            )
        )
        is_video_player_app = any(
            vp in app_id for vp in ("potplayer", "vlc", "mpv", "kmplayer", "gom", "wmplayer")
        )
        vdec_on = 1 if (audio_on and not is_pure_music and (is_video_site or is_video_player_app)) else 0

        _uac, locked = self._is_uac_or_locked_desktop()
        clip_seq = int(self.user32.GetClipboardSequenceNumber())
        gpu_pct = self._get_gpu_util_pct()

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
            gpu_pct,    # gpu_device_util_pct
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

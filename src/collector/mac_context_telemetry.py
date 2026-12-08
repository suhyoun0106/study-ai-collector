"""
공부시간 측정 AI 앱 (v2) — macOS 창 컨텍스트(35컬럼) 및 시스템 동적 텔레메트리(57컬럼) 수집 엔진
외부 패키지 없이 macOS 기본 C 프레임워크(CoreGraphics, IOKit, CoreAudio, Carbon, libSystem)를
직접 호출하여 서브프로세스 병목 없이 초저부하로 동작합니다.
"""

from __future__ import annotations

import ctypes
from ctypes import (
    POINTER,
    Structure,
    byref,
    c_bool,
    c_char,
    c_char_p,
    c_double,
    c_int,
    c_int32,
    c_int64,
    c_size_t,
    c_ubyte,
    c_uint,
    c_uint32,
    c_uint64,
    c_void_p,
    cast,
    sizeof,
)
import hashlib
import json
import math
import os
import plistlib
import socket
import subprocess
import threading
import time
from typing import Any
from urllib.parse import unquote, urlparse

from schema_v2 import truncate_title_for_privacy


# =====================================================================
# C 구조체 정의 (macOS arm64 / x86_64 호환)
# =====================================================================

class CGPoint(Structure):
    _fields_ = [("x", c_double), ("y", c_double)]


class CGSize(Structure):
    _fields_ = [("width", c_double), ("height", c_double)]


class CGRect(Structure):
    _fields_ = [("origin", CGPoint), ("size", CGSize)]


class CFRange(Structure):
    _fields_ = [("location", c_int64), ("length", c_int64)]


class ProcessSerialNumber(Structure):
    _fields_ = [("highLongOfPSN", c_uint32), ("lowLongOfPSN", c_uint32)]


class host_cpu_load_info_data_t(Structure):
    _fields_ = [("cpu_ticks", c_uint32 * 4)]


class vm_statistics64_head_t(Structure):
    _fields_ = [
        ("free_count", c_uint32),
        ("active_count", c_uint32),
        ("inactive_count", c_uint32),
        ("wire_count", c_uint32),
        ("_pad_u64", c_uint64 * 15),
        ("compressor_page_count", c_uint32),
        ("_tail_pad", c_uint32 * 11),
    ]


class xsw_usage(Structure):
    _fields_ = [
        ("xsu_total", c_uint64),
        ("xsu_avail", c_uint64),
        ("xsu_used", c_uint64),
        ("xsu_pagesize", c_uint32),
        ("xsu_encrypted", c_bool),
    ]


class rusage_info_v4(Structure):
    _fields_ = [
        ("ri_uuid", c_ubyte * 16),
        ("ri_user_time", c_uint64),
        ("ri_system_time", c_uint64),
        ("ri_pkg_idle_wkups", c_uint64),
        ("ri_interrupt_wkups", c_uint64),
        ("ri_pageins", c_uint64),
        ("ri_wired_size", c_uint64),
        ("ri_resident_size", c_uint64),
        ("ri_phys_footprint", c_uint64),
        ("ri_proc_start_abstime", c_uint64),
        ("ri_proc_exit_abstime", c_uint64),
        ("ri_child_user_time", c_uint64),
        ("ri_child_system_time", c_uint64),
        ("ri_child_pkg_idle_wkups", c_uint64),
        ("ri_child_interrupt_wkups", c_uint64),
        ("ri_child_pageins", c_uint64),
        ("ri_child_elapsed_abstime", c_uint64),
        ("ri_diskio_bytesread", c_uint64),
        ("ri_diskio_byteswritten", c_uint64),
        ("ri_cpu_time_qos_default", c_uint64),
        ("ri_cpu_time_qos_maintenance", c_uint64),
        ("ri_cpu_time_qos_background", c_uint64),
        ("ri_cpu_time_qos_utility", c_uint64),
        ("ri_cpu_time_qos_legacy", c_uint64),
        ("ri_cpu_time_qos_user_initiated", c_uint64),
        ("ri_cpu_time_qos_user_interactive", c_uint64),
        ("ri_billed_system_time", c_uint64),
        ("ri_serviced_system_time", c_uint64),
        ("ri_logical_writes", c_uint64),
        ("ri_lifetime_max_phys_footprint", c_uint64),
        ("ri_instructions", c_uint64),
        ("ri_cycles", c_uint64),
        ("ri_billed_energy", c_uint64),
        ("ri_serviced_energy", c_uint64),
        ("ri_interval_max_phys_footprint", c_uint64),
        ("ri_runnable_time", c_uint64),
    ]


class proc_bsdinfo(Structure):
    _fields_ = [
        ("pbi_flags", c_uint32),
        ("pbi_status", c_uint32),
        ("pbi_xstatus", c_uint32),
        ("pbi_pid", c_uint32),
        ("pbi_ppid", c_uint32),
        ("pbi_uid", c_uint32),
        ("pbi_gid", c_uint32),
        ("pbi_ruid", c_uint32),
        ("pbi_rgid", c_uint32),
        ("pbi_svuid", c_uint32),
        ("pbi_svgid", c_uint32),
        ("rfu_1", c_uint32),
        ("pbi_comm", c_char * 16),
        ("pbi_name", c_char * 32),
        ("pbi_nfiles", c_uint32),
        ("pbi_pgid", c_uint32),
        ("pbi_pjobc", c_uint32),
        ("e_tdev", c_uint32),
        ("e_tpgid", c_uint32),
        ("pbi_nice", c_int32),
        ("pbi_start_tvsec", c_uint64),
        ("pbi_start_tvusec", c_uint64),
    ]


class proc_taskinfo(Structure):
    _fields_ = [
        ("pti_virtual_size", c_uint64),
        ("pti_resident_size", c_uint64),
        ("pti_total_user", c_uint64),
        ("pti_total_system", c_uint64),
        ("pti_threads_user", c_uint64),
        ("pti_threads_system", c_uint64),
        ("pti_policy", c_int32),
        ("pti_faults", c_int32),
        ("pti_pageins", c_int32),
        ("pti_cow_faults", c_int32),
        ("pti_messages_sent", c_int32),
        ("pti_messages_received", c_int32),
        ("pti_syscalls_mach", c_int32),
        ("pti_syscalls_unix", c_int32),
        ("pti_csw", c_int32),
        ("pti_threadnum", c_int32),
        ("pti_numrunning", c_int32),
        ("pti_priority", c_int32),
    ]


class if_data(Structure):
    _fields_ = [
        ("ifi_type", c_ubyte),
        ("ifi_typelen", c_ubyte),
        ("ifi_physical", c_ubyte),
        ("ifi_addrlen", c_ubyte),
        ("ifi_hdrlen", c_ubyte),
        ("ifi_recvquota", c_ubyte),
        ("ifi_xmitquota", c_ubyte),
        ("ifi_unused1", c_ubyte),
        ("ifi_mtu", c_uint32),
        ("ifi_metric", c_uint32),
        ("ifi_baudrate", c_uint32),
        ("ifi_ipackets", c_uint32),
        ("ifi_ierrors", c_uint32),
        ("ifi_opackets", c_uint32),
        ("ifi_oerrors", c_uint32),
        ("ifi_collisions", c_uint32),
        ("ifi_ibytes", c_uint32),
        ("ifi_obytes", c_uint32),
    ]


class sockaddr(Structure):
    _fields_ = [("sa_len", c_ubyte), ("sa_family", c_ubyte), ("sa_data", c_char * 14)]


class ifaddrs(Structure):
    pass


ifaddrs._fields_ = [
    ("ifa_next", POINTER(ifaddrs)),
    ("ifa_name", c_char_p),
    ("ifa_flags", c_uint),
    ("ifa_addr", POINTER(sockaddr)),
    ("ifa_netmask", POINTER(sockaddr)),
    ("ifa_dstaddr", POINTER(sockaddr)),
    ("ifa_data", c_void_p),
]


class AudioObjectPropertyAddress(Structure):
    _fields_ = [("mSelector", c_uint32), ("mScope", c_uint32), ("mElement", c_uint32)]


def _fourcc(s: str) -> int:
    return (ord(s[0]) << 24) | (ord(s[1]) << 16) | (ord(s[2]) << 8) | ord(s[3])


MASKED_PRIVATE_APPS = {
    "kakaotalk",
    "카카오톡",
    "messages",
    "메시지",
    "mail",
    "메일",
    "1password",
    "bitwarden",
    "keychain access",
    "키체인 접근",
    "telegram",
    "wechat",
    "line",
}

# 실제 활성창일 때만 Hands-Off(보안 입력 마스킹)를 거는 비밀번호·보안모듈 앱 식별자
# (백그라운드에 상주 중인 금융 보안앱이 IsSecureEventInputEnabled()를 전역으로 잠가둔 경우 오탐 방지)
SENSITIVE_FOREGROUND_APP_KEYWORDS = (
    "1password",
    "bitwarden",
    "keepass",
    "lastpass",
    "dashlane",
    "keychain access",
    "키체인 접근",
    "passwords",
    "암호",
    "astx",
    "touchen",
    "nossvc",
    "nosstarter",
    "veraport",
    "iniline",
    "crossex",
    "ipinside",
    "delfino",
    "anypin",
    "securityagent",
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

CHROMIUM_BROWSERS = {
    "Google Chrome",
    "Brave Browser",
    "Microsoft Edge",
    "Arc",
    "Whale",
    "Vivaldi",
}

TERMINAL_APPS = {
    "Terminal",
    "터미널",
    "iTerm2",
    "iTerm",
    "Warp",
    "Alacritty",
    "WezTerm",
    "Ghostty",
}

COMMON_DEV_PORTS = (3000, 3001, 4200, 5000, 5173, 5174, 5432, 6379, 8000, 8080, 8888, 11434)

# 마우스 히트 테스트 및 Z-Stack에서 제외할 시스템 투명 오버레이/데코레이션 번들
SYSTEM_PASSTHROUGH_BUNDLES = {
    "com.apple.screencaptureui",
    "com.apple.WindowManager",
    "com.apple.TextInputMenuAgent",
    "com.apple.TextInputSwitcher",
    "com.apple.AccessibilityVisualsAgent",
}

# PreventUserIdleDisplaySleep 어서션 중 실제 영상 재생이 아닌 시스템 데몬·화면유지 유틸리티 제외 목록
NON_VIDEO_DISPLAY_ASSERT_PROCS = {
    "caffeinate",
    "amphetamine",
    "keepingyouawake",
    "lungo",
    "aldente",
    "powerd",
    "windowserver",
    "loginwindow",
    "screensharingd",
    "corebrightnessd",
    "sharingd",
    "useractivityd",
}

# 창 제목에서 실제 파일 확장자로 인정할 화이트리스트 (날짜 '11.26', 버전 'v1.2' 등 오인식 방지)
VALID_DOC_EXTENSIONS = {
    ".py", ".ipynb", ".js", ".jsx", ".ts", ".tsx", ".html", ".css", ".scss",
    ".json", ".yaml", ".yml", ".toml", ".xml", ".csv", ".tsv", ".sql", ".sh",
    ".zsh", ".bash", ".c", ".cpp", ".cc", ".h", ".hpp", ".rs", ".go", ".java",
    ".kt", ".swift", ".m", ".mm", ".rb", ".php", ".r", ".jl", ".lua", ".dart",
    ".md", ".txt", ".rtf", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt",
    ".pptx", ".hwp", ".hwpx", ".pages", ".numbers", ".key", ".tex", ".bib",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".psd", ".ai", ".fig",
    ".sketch", ".mp4", ".mov", ".mp3", ".wav", ".zip", ".tar", ".gz", ".log",
}


class MacNativeContextAndTelemetry:
    """
    macOS 창·내부 탭·Z-Order 스택(35컬럼) 및 컴퓨터 내부 동적 텔레메트리(57컬럼)를 수집합니다.
    """

    def __init__(self, workspace_dir: str):
        self.workspace_dir = workspace_dir
        self.downloads_dir = os.path.expanduser("~/Downloads")

        self.libc = ctypes.cdll.LoadLibrary("/usr/lib/libSystem.B.dylib")
        self.cg = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        self.cf = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        )
        self.iokit = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/IOKit.framework/IOKit")
        self.ca = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/CoreAudio.framework/CoreAudio"
        )
        self.carbon = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/Carbon.framework/Carbon"
        )
        self.objc = ctypes.cdll.LoadLibrary("/usr/lib/libobjc.A.dylib")
        ctypes.cdll.LoadLibrary("/System/Library/Frameworks/AppKit.framework/AppKit")

        try:
            self.sl = ctypes.cdll.LoadLibrary(
                "/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight"
            )
        except Exception:
            self.sl = None

        try:
            self.cmio = ctypes.cdll.LoadLibrary(
                "/System/Library/Frameworks/CoreMediaIO.framework/CoreMediaIO"
            )
        except Exception:
            self.cmio = None

        self._setup_signatures()

        # 캐시 및 차분 계산용 상태값
        self._last_ime_check = 0.0
        self._cached_ime = "English_ABC"
        self._cached_secure_input = 0
        self._last_front_sensitive: bool | None = None
        self._last_cursor_seed = -1
        self._cached_cursor_shape = "Arrow"
        self._cached_zstack: list[dict[str, Any]] = []
        self._passthrough_wids: set[int] = set()

        self._browser_cache_key = ("", "")
        self._browser_cache_val = ("", "", "", 0)

        self._prev_cpu_ticks: list[int] | None = None
        self._prev_front_rusage: tuple[int, float, int] | None = None
        self._prev_term_rusage: tuple[float, int] | None = None
        self._prev_power_asleep = False
        self._own_pid = os.getpid()

        # 워크스페이스 및 다운로드 폴더 파일 이벤트 감시 기준
        self._git_head_mtime = self._safe_mtime(os.path.join(workspace_dir, ".git", "logs", "HEAD"))
        self._downloads_mtime = self._safe_mtime(self.downloads_dir)
        self._workspace_latest_mtime = self._scan_workspace_mtime()

        # CPU 코어 수 및 전체 물리 RAM / 페이지 크기 확인
        ncpu = c_int(1)
        sz = c_size_t(sizeof(ncpu))
        if self.libc.sysctlbyname(b"hw.logicalcpu", byref(ncpu), byref(sz), None, 0) == 0:
            self.cpu_cores = max(1, ncpu.value)
        else:
            self.cpu_cores = max(1, os.cpu_count() or 1)

        mem_bytes = c_uint64(8 * 1024**3)
        sz_m = c_size_t(sizeof(mem_bytes))
        if self.libc.sysctlbyname(b"hw.memsize", byref(mem_bytes), byref(sz_m), None, 0) == 0:
            self.total_ram_bytes = max(1, int(mem_bytes.value))
        else:
            self.total_ram_bytes = 8 * 1024**3

        pg_sz = c_uint64(16384)
        sz_p = c_size_t(sizeof(pg_sz))
        if self.libc.sysctlbyname(b"hw.pagesize", byref(pg_sz), byref(sz_p), None, 0) == 0:
            self.page_size_bytes = max(4096, int(pg_sz.value))
        else:
            self.page_size_bytes = 16384

    def _setup_signatures(self) -> None:
        # CoreFoundation
        self.cf.CFRelease.argtypes = [c_void_p]
        self.cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
        self.cf.CFStringCreateWithCString.restype = c_void_p
        self.cf.CFStringGetCString.argtypes = [c_void_p, c_char_p, c_int64, c_uint32]
        self.cf.CFStringGetCString.restype = c_bool
        self.cf.CFArrayGetCount.argtypes = [c_void_p]
        self.cf.CFArrayGetCount.restype = c_int64
        self.cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, c_int64]
        self.cf.CFArrayGetValueAtIndex.restype = c_void_p
        self.cf.CFDictionaryGetCount.argtypes = [c_void_p]
        self.cf.CFDictionaryGetCount.restype = c_int64
        self.cf.CFDictionaryGetKeysAndValues.argtypes = [
            c_void_p,
            POINTER(c_void_p),
            POINTER(c_void_p),
        ]
        self.cf.CFDictionaryGetValue.argtypes = [c_void_p, c_void_p]
        self.cf.CFDictionaryGetValue.restype = c_void_p
        self.cf.CFNumberGetValue.argtypes = [c_void_p, c_int32, c_void_p]
        self.cf.CFNumberGetValue.restype = c_bool
        self.cf.CFBooleanGetValue.argtypes = [c_void_p]
        self.cf.CFBooleanGetValue.restype = c_bool
        self.cf.CFPropertyListCreateData.argtypes = [
            c_void_p,
            c_void_p,
            c_int64,
            c_uint64,
            POINTER(c_void_p),
        ]
        self.cf.CFPropertyListCreateData.restype = c_void_p
        self.cf.CFDataGetLength.argtypes = [c_void_p]
        self.cf.CFDataGetLength.restype = c_int64
        self.cf.CFDataGetBytePtr.argtypes = [c_void_p]
        self.cf.CFDataGetBytePtr.restype = POINTER(c_char)

        # CoreGraphics & Accessibility
        self.cg.GetFrontProcess.argtypes = [c_void_p]
        self.cg.GetFrontProcess.restype = c_int32
        self.cg.GetProcessPID.argtypes = [c_void_p, c_void_p]
        self.cg.GetProcessPID.restype = c_int32
        self.cg.CopyProcessName.argtypes = [c_void_p, c_void_p]
        self.cg.CopyProcessName.restype = c_int32
        self.cg.CGWindowListCopyWindowInfo.argtypes = [c_uint32, c_uint32]
        self.cg.CGWindowListCopyWindowInfo.restype = c_void_p
        self.cg.CGRectMakeWithDictionaryRepresentation.argtypes = [c_void_p, POINTER(CGRect)]
        self.cg.CGRectMakeWithDictionaryRepresentation.restype = c_bool
        self.cg.CGSessionCopyCurrentDictionary.argtypes = []
        self.cg.CGSessionCopyCurrentDictionary.restype = c_void_p

        self.cg.CGGetActiveDisplayList.argtypes = [c_uint32, POINTER(c_uint32), POINTER(c_uint32)]
        self.cg.CGGetActiveDisplayList.restype = c_int32
        self.cg.CGDisplayBounds.argtypes = [c_uint32]
        self.cg.CGDisplayBounds.restype = CGRect
        self.cg.CGDisplayIsMain.argtypes = [c_uint32]
        self.cg.CGDisplayIsMain.restype = c_bool
        self.cg.CGDisplayIsBuiltin.argtypes = [c_uint32]
        self.cg.CGDisplayIsBuiltin.restype = c_bool
        self.cg.CGDisplayIsAsleep.argtypes = [c_uint32]
        self.cg.CGDisplayIsAsleep.restype = c_bool
        self.cg.CGDisplayIsInMirrorSet.argtypes = [c_uint32]
        self.cg.CGDisplayIsInMirrorSet.restype = c_bool
        self.cg.CGDisplayCopyDisplayMode.argtypes = [c_uint32]
        self.cg.CGDisplayCopyDisplayMode.restype = c_void_p
        self.cg.CGDisplayModeGetRefreshRate.argtypes = [c_void_p]
        self.cg.CGDisplayModeGetRefreshRate.restype = c_double
        self.cg.CGDisplayModeRelease.argtypes = [c_void_p]

        self.cg.AXIsProcessTrusted.argtypes = []
        self.cg.AXIsProcessTrusted.restype = c_bool
        self.cg.AXUIElementCreateApplication.argtypes = [c_int32]
        self.cg.AXUIElementCreateApplication.restype = c_void_p
        self.cg.AXUIElementCopyAttributeValue.argtypes = [c_void_p, c_void_p, POINTER(c_void_p)]
        self.cg.AXUIElementCopyAttributeValue.restype = c_int32
        self.cg.AXValueGetValue.argtypes = [c_void_p, c_int32, c_void_p]
        self.cg.AXValueGetValue.restype = c_bool

        # Carbon
        self.carbon.IsSecureEventInputEnabled.argtypes = []
        self.carbon.IsSecureEventInputEnabled.restype = c_bool
        self.carbon.TISCopyCurrentKeyboardInputSource.argtypes = []
        self.carbon.TISCopyCurrentKeyboardInputSource.restype = c_void_p
        self.carbon.TISGetInputSourceProperty.argtypes = [c_void_p, c_void_p]
        self.carbon.TISGetInputSourceProperty.restype = c_void_p
        self._kTISInputSourceID = c_void_p.in_dll(self.carbon, "kTISPropertyInputSourceID")

        # IOKit
        self.iokit.IOServiceMatching.argtypes = [c_char_p]
        self.iokit.IOServiceMatching.restype = c_void_p
        self.iokit.IOServiceGetMatchingService.argtypes = [c_uint32, c_void_p]
        self.iokit.IOServiceGetMatchingService.restype = c_uint32
        self.iokit.IORegistryEntryCreateCFProperties.argtypes = [
            c_uint32,
            POINTER(c_void_p),
            c_void_p,
            c_uint32,
        ]
        self.iokit.IORegistryEntryCreateCFProperties.restype = c_int
        self.iokit.IOObjectRelease.argtypes = [c_uint32]
        self.iokit.IOPMCopyAssertionsStatus.argtypes = [POINTER(c_void_p)]
        self.iokit.IOPMCopyAssertionsStatus.restype = c_int
        self.iokit.IOPMCopyAssertionsByProcess.argtypes = [POINTER(c_void_p)]
        self.iokit.IOPMCopyAssertionsByProcess.restype = c_int

        # CoreAudio
        self.ca.AudioObjectGetPropertyData.argtypes = [
            c_uint32,
            POINTER(AudioObjectPropertyAddress),
            c_uint32,
            c_void_p,
            POINTER(c_uint32),
            c_void_p,
        ]
        self.ca.AudioObjectGetPropertyData.restype = c_int32

        # libSystem
        self.libc.mach_host_self.argtypes = []
        self.libc.mach_host_self.restype = c_uint32
        self.libc.host_statistics.argtypes = [
            c_uint32,
            c_int,
            POINTER(host_cpu_load_info_data_t),
            POINTER(c_uint32),
        ]
        self.libc.host_statistics.restype = c_int
        self.libc.host_statistics64.argtypes = [
            c_uint32,
            c_int,
            POINTER(vm_statistics64_head_t),
            POINTER(c_uint32),
        ]
        self.libc.host_statistics64.restype = c_int
        self.libc.sysctlbyname.argtypes = [c_char_p, c_void_p, POINTER(c_size_t), c_void_p, c_size_t]
        self.libc.sysctlbyname.restype = c_int
        self.libc.proc_pid_rusage.argtypes = [c_int, c_int, POINTER(rusage_info_v4)]
        self.libc.proc_pid_rusage.restype = c_int
        self.libc.proc_pidinfo.argtypes = [c_int, c_int, c_uint64, c_void_p, c_int]
        self.libc.proc_pidinfo.restype = c_int
        self.libc.proc_listallpids.argtypes = [c_void_p, c_int]
        self.libc.proc_listallpids.restype = c_int
        self.libc.getifaddrs.argtypes = [POINTER(POINTER(ifaddrs))]
        self.libc.getifaddrs.restype = c_int
        self.libc.freeifaddrs.argtypes = [POINTER(ifaddrs)]

        # Objective-C Runtime
        self.objc.objc_autoreleasePoolPush.argtypes = []
        self.objc.objc_autoreleasePoolPush.restype = c_void_p
        self.objc.objc_autoreleasePoolPop.argtypes = [c_void_p]
        self.objc.objc_getClass.argtypes = [c_char_p]
        self.objc.objc_getClass.restype = c_void_p
        self.objc.sel_registerName.argtypes = [c_char_p]
        self.objc.sel_registerName.restype = c_void_p

        self._msg_ptr = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p)(("objc_msgSend", self.objc))
        self._msg_ptr_idx = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p, c_uint64)(
            ("objc_msgSend", self.objc)
        )
        self._msg_int = ctypes.CFUNCTYPE(c_int64, c_void_p, c_void_p)(("objc_msgSend", self.objc))
        self._msg_cstr = ctypes.CFUNCTYPE(c_char_p, c_void_p, c_void_p)(
            ("objc_msgSend", self.objc)
        )
        self._msg_responds = ctypes.CFUNCTYPE(c_bool, c_void_p, c_void_p, c_void_p)(
            ("objc_msgSend", self.objc)
        )
        self._msg_point = ctypes.CFUNCTYPE(CGPoint, c_void_p, c_void_p)(
            ("objc_msgSend", self.objc)
        )
        self._msg_size = ctypes.CFUNCTYPE(CGSize, c_void_p, c_void_p)(
            ("objc_msgSend", self.objc)
        )
        self._sel_responds = self.objc.sel_registerName(b"respondsToSelector:")
        self._sel_hotspot = self.objc.sel_registerName(b"hotSpot")
        self._sel_image = self.objc.sel_registerName(b"image")
        self._sel_size = self.objc.sel_registerName(b"size")
        self._sel_tiff = self.objc.sel_registerName(b"TIFFRepresentation")
        self._sel_length = self.objc.sel_registerName(b"length")
        self._sel_bytes = self.objc.sel_registerName(b"bytes")

        # AppKit NSCursor 표준 싱글톤 활성화를 위해 NSApplication.sharedApplication 초기화
        try:
            nsapp_cls = self.objc.objc_getClass(b"NSApplication")
            if nsapp_cls:
                self._msg_ptr(nsapp_cls, self.objc.sel_registerName(b"sharedApplication"))
        except Exception:
            pass
        self._cursor_sig_map: dict[tuple[int, int, int, int, int], str] = {}
        self._cursor_hash_map: dict[str, str] = {}
        self._init_standard_cursor_signatures()

        # SkyLight
        if self.sl is not None:
            try:
                self.sl.CGSMainConnectionID.argtypes = []
                self.sl.CGSMainConnectionID.restype = c_int
                self.sl.CGSGetActiveSpace.argtypes = [c_int]
                self.sl.CGSGetActiveSpace.restype = c_uint64
                self.sl.CGSCopyManagedDisplaySpaces.argtypes = [c_int]
                self.sl.CGSCopyManagedDisplaySpaces.restype = c_void_p
                self.sl.CGSCurrentCursorSeed.argtypes = []
                self.sl.CGSCurrentCursorSeed.restype = c_int
            except Exception:
                self.sl = None

        # 자주 쓰는 CFString 상수 생성
        self._sbuf = ctypes.create_string_buffer(1024)
        self._k_owner = self._cfstr("kCGWindowOwnerName")
        self._k_pid = self._cfstr("kCGWindowOwnerPID")
        self._k_layer = self._cfstr("kCGWindowLayer")
        self._k_wid = self._cfstr("kCGWindowNumber")
        self._k_bounds = self._cfstr("kCGWindowBounds")
        self._k_alpha = self._cfstr("kCGWindowAlpha")
        self._k_locked = self._cfstr("CGSSessionScreenIsLocked")
        self._k_spaces = self._cfstr("Spaces")

        # AX 속성 키
        self._ax_focused_win = self._cfstr("AXFocusedWindow")
        self._ax_title = self._cfstr("AXTitle")
        self._ax_doc = self._cfstr("AXDocument")
        self._ax_edited = self._cfstr("AXEdited")
        self._ax_full = self._cfstr("AXFullScreen")
        self._ax_min = self._cfstr("AXMinimized")
        self._ax_modal = self._cfstr("AXModal")
        self._ax_sheets = self._cfstr("AXSheets")
        self._ax_focused_ui = self._cfstr("AXFocusedUIElement")
        self._ax_role = self._cfstr("AXRole")
        self._ax_subrole = self._cfstr("AXSubrole")
        self._ax_sel_range = self._cfstr("AXSelectedTextRange")
        self._ax_vscroll = self._cfstr("AXVerticalScrollBar")
        self._ax_val = self._cfstr("AXValue")

        # IOKit 디스플레이 절전 방지 어서션 키 (Apple Silicon 영상 재생 감지용)
        self._pm_disp_sleep = self._cfstr("PreventUserIdleDisplaySleep")
        self._pm_no_disp_sleep = self._cfstr("NoDisplaySleepAssertion")
        self._pm_assert_true_type = self._cfstr("AssertionTrueType")
        self._pm_assert_type = self._cfstr("AssertType")
        self._pm_assert_name = self._cfstr("AssertName")
        self._pm_proc_name = self._cfstr("Process Name")

    def _cfstr(self, s: str) -> c_void_p:
        return self.cf.CFStringCreateWithCString(None, s.encode("utf-8"), 0x08000100)

    def _from_cfstr(self, ref: c_void_p) -> str:
        if not ref:
            return ""
        if self.cf.CFStringGetCString(ref, self._sbuf, 1024, 0x08000100):
            return self._sbuf.value.decode("utf-8", errors="ignore")
        return ""

    def _nsstr_to_py(self, ns_obj: c_void_p) -> str:
        if not ns_obj:
            return ""
        cptr = self._msg_cstr(ns_obj, self.objc.sel_registerName(b"UTF8String"))
        return cptr.decode("utf-8", errors="ignore") if cptr else ""

    # =================================================================
    # 빠른 입력 보조 헬퍼 (키보드/마우스 이벤트에서 호출)
    # =================================================================

    def _is_sensitive_foreground(
        self,
        app_id: str,
        app_name: str,
        raw_title: str,
        url_dom: str,
        ui_subrole: str = "",
    ) -> bool:
        """현재 포그라운드 활성창이 실제 비밀번호 필드·보안앱·금융/결제 탭일 때만 True.
        백그라운드에 상주하는 금융 보안앱이 Carbon IsSecureEventInputEnabled()를 전역으로
        잠가두어 일반 공부/코딩 앱까지 마스킹되는 현상을 차단합니다.
        """
        if ui_subrole == "AXSecureTextField":
            return True
        ident = f"{app_id} {app_name}".lower()
        if any(kw in ident for kw in SENSITIVE_FOREGROUND_APP_KEYWORDS):
            return True
        dom_low = (url_dom or "").lower()
        if dom_low and any(bdom in dom_low for bdom in SENSITIVE_BANKING_DOMAINS):
            return True
        t_low = (raw_title or "").lower()
        if t_low and any(kw in t_low for kw in SENSITIVE_BANKING_TITLE_KEYWORDS):
            return True
        return False

    def is_secure_input_active(self) -> int:
        # 포그라운드 창 컨텍스트가 확인된 이후에는 실제 민감 포그라운드(비밀번호 필드/보안앱/금융탭)일 때만 1
        if self._last_front_sensitive is not None:
            self._cached_secure_input = 1 if self._last_front_sensitive else 0
            return self._cached_secure_input
        try:
            self._cached_secure_input = 1 if self.carbon.IsSecureEventInputEnabled() else 0
        except Exception:
            self._cached_secure_input = 0
        return self._cached_secure_input

    @property
    def cached_ime(self) -> str:
        return self._cached_ime

    @property
    def cached_cursor_shape(self) -> str:
        return self._cached_cursor_shape

    @property
    def cached_secure_input(self) -> int:
        return self._cached_secure_input

    def refresh_main_thread_ui_state(self, now_mono: float) -> None:
        """Carbon TIS / AppKit NSCursor는 메인 스레드에서만 안전하게 갱신합니다."""
        if threading.current_thread() is not threading.main_thread():
            return
        self.is_secure_input_active()
        self.get_ime_language(now_mono)
        self.get_cursor_shape()

    def get_ime_language(self, now_mono: float) -> str:
        if (now_mono - self._last_ime_check) < 0.25:
            return self._cached_ime
        self._last_ime_check = now_mono
        try:
            src = self.carbon.TISCopyCurrentKeyboardInputSource()
            if src:
                prop = self.carbon.TISGetInputSourceProperty(src, self._kTISInputSourceID)
                sid = self._from_cfstr(prop)
                self.cf.CFRelease(src)
                low = sid.lower()
                if "korean" in low or "hangul" in low or "2set" in low or "3set" in low:
                    self._cached_ime = "Korean"
                elif "abc" in low or "us" in low or "english" in low or "british" in low:
                    self._cached_ime = "English_ABC"
                elif "japanese" in low or "kotoeri" in low:
                    self._cached_ime = "Japanese"
                elif "chinese" in low or "pinyin" in low:
                    self._cached_ime = "Chinese"
                elif sid:
                    self._cached_ime = sid.split(".")[-1][:24]
        except Exception:
            pass
        return self._cached_ime

    def _extract_cursor_features(
        self, cur: c_void_p
    ) -> tuple[tuple[int, int, int, int, int], str] | None:
        if not cur:
            return None
        hs = self._msg_point(cur, self._sel_hotspot)
        img = self._msg_ptr(cur, self._sel_image)
        if not img:
            return None
        sz = self._msg_size(img, self._sel_size)
        tiff = self._msg_ptr(img, self._sel_tiff)
        tlen = int(self._msg_int(tiff, self._sel_length)) if tiff else 0
        thash = ""
        if tiff and tlen > 0:
            bptr = self._msg_ptr(tiff, self._sel_bytes)
            if bptr:
                raw = ctypes.string_at(bptr, min(tlen, 65536))
                thash = hashlib.md5(raw).hexdigest()[:12]
        sig = (
            int(round(hs.x)),
            int(round(hs.y)),
            int(round(sz.width)),
            int(round(sz.height)),
            tlen,
        )
        return (sig, thash)

    def _init_standard_cursor_signatures(self) -> None:
        pool = self.objc.objc_autoreleasePoolPush()
        try:
            cls = self.objc.objc_getClass(b"NSCursor")
            if not cls:
                return
            checks = [
                (b"arrowCursor", "Arrow"),
                (b"IBeamCursor", "IBeam"),
                (b"pointingHandCursor", "PointingHand"),
                (b"crosshairCursor", "Crosshair"),
                (b"openHandCursor", "HandDrag"),
                (b"closedHandCursor", "HandDrag"),
                (b"resizeLeftRightCursor", "Resize"),
                (b"resizeUpDownCursor", "Resize"),
            ]
            for sel_name, label in checks:
                sel = self.objc.sel_registerName(sel_name)
                if self._msg_responds(cls, self._sel_responds, sel):
                    ref_cur = self._msg_ptr(cls, sel)
                    feats = self._extract_cursor_features(ref_cur)
                    if feats is not None:
                        sig, thash = feats
                        self._cursor_sig_map.setdefault(sig, label)
                        if thash:
                            self._cursor_hash_map[thash] = label
        except Exception:
            pass
        finally:
            self.objc.objc_autoreleasePoolPop(pool)

    def get_cursor_shape(self) -> str:
        if self.sl is not None:
            try:
                seed = self.sl.CGSCurrentCursorSeed()
                if seed == self._last_cursor_seed:
                    return self._cached_cursor_shape
                self._last_cursor_seed = seed
            except Exception:
                pass

        pool = self.objc.objc_autoreleasePoolPush()
        try:
            cls = self.objc.objc_getClass(b"NSCursor")
            if cls:
                sel_sys = self.objc.sel_registerName(b"currentSystemCursor")
                sel_cur = self.objc.sel_registerName(b"currentCursor")
                cur = (
                    self._msg_ptr(cls, sel_sys)
                    if self._msg_responds(cls, self._sel_responds, sel_sys)
                    else None
                )
                if not cur and self._msg_responds(cls, self._sel_responds, sel_cur):
                    cur = self._msg_ptr(cls, sel_cur)
                if cur:
                    feats = self._extract_cursor_features(cur)
                    if feats is not None:
                        sig, thash = feats
                        if thash and thash in self._cursor_hash_map:
                            self._cached_cursor_shape = self._cursor_hash_map[thash]
                            return self._cached_cursor_shape
                        if sig in self._cursor_sig_map:
                            self._cached_cursor_shape = self._cursor_sig_map[sig]
                            return self._cached_cursor_shape
                        # 핫스팟+크기 기반 휴리스틱 폴백 (웹 브라우저/Electron 커스텀 커서 대응)
                        hx, hy, sw, sh, _ = sig
                        if (hx, hy) == (5, 5) and (sw, sh) == (28, 40):
                            self._cached_cursor_shape = "Arrow"
                            return "Arrow"
                        if 20 <= sw <= 26 and 20 <= sh <= 26 and 9 <= hx <= 14 and 9 <= hy <= 14:
                            self._cached_cursor_shape = "IBeam"
                            return "IBeam"
                        if (sw, sh) == (32, 32) and 6 <= hy <= 10:
                            self._cached_cursor_shape = "PointingHand"
                            return "PointingHand"
                    self._cached_cursor_shape = "CustomOrWait"
        except Exception:
            pass
        finally:
            self.objc.objc_autoreleasePoolPop(pool)
        return self._cached_cursor_shape

    def is_passthrough_window_id(self, wid: int) -> bool:
        """투명 시스템 오버레이(screencaptureui 등) 창 ID인지 여부를 반환합니다."""
        return wid in self._passthrough_wids

    def resolve_window_under_point(self, x: float, y: float) -> int:
        for w in self._cached_zstack:
            if w.get("bundle_id") in SYSTEM_PASSTHROUGH_BUNDLES:
                continue
            if w["x"] <= x <= (w["x"] + w["w"]) and w["y"] <= y <= (w["y"] + w["h"]):
                return int(w["win_id"])
        return 0

    # =================================================================
    # NSWorkspace 실행 중 앱 정보 & 카테고리 조회
    # =================================================================

    def _query_running_apps_snapshot(self) -> dict[int, dict[str, Any]]:
        """실행 중인 앱 PID -> {bundle_id, name, policy, bundle_path} 매핑을 반환합니다."""
        apps_by_pid: dict[int, dict[str, Any]] = {}
        pool = self.objc.objc_autoreleasePoolPush()
        try:
            ws_cls = self.objc.objc_getClass(b"NSWorkspace")
            ws = self._msg_ptr(ws_cls, self.objc.sel_registerName(b"sharedWorkspace"))
            arr = self._msg_ptr(ws, self.objc.sel_registerName(b"runningApplications"))
            if not arr:
                return apps_by_pid
            cnt = self._msg_int(arr, self.objc.sel_registerName(b"count"))
            sel_obj = self.objc.sel_registerName(b"objectAtIndex:")
            sel_pid = self.objc.sel_registerName(b"processIdentifier")
            sel_bid = self.objc.sel_registerName(b"bundleIdentifier")
            sel_name = self.objc.sel_registerName(b"localizedName")
            sel_pol = self.objc.sel_registerName(b"activationPolicy")
            sel_burl = self.objc.sel_registerName(b"bundleURL")
            sel_path = self.objc.sel_registerName(b"path")

            for i in range(cnt):
                app = self._msg_ptr_idx(arr, sel_obj, i)
                if not app:
                    continue
                pid = int(self._msg_int(app, sel_pid))
                bid = self._nsstr_to_py(self._msg_ptr(app, sel_bid))
                name = self._nsstr_to_py(self._msg_ptr(app, sel_name))
                pol = int(self._msg_int(app, sel_pol))  # 0 = Regular GUI App
                burl = self._msg_ptr(app, sel_burl)
                bpath = self._nsstr_to_py(self._msg_ptr(burl, sel_path)) if burl else ""
                apps_by_pid[pid] = {
                    "bundle_id": bid,
                    "name": name,
                    "policy": pol,
                    "bundle_path": bpath,
                }
        except Exception:
            pass
        finally:
            self.objc.objc_autoreleasePoolPop(pool)
        return apps_by_pid

    def _get_app_category(self, bundle_id: str, bundle_path: str) -> str:
        if not bundle_id:
            return "unknown"
        if bundle_id in self._bundle_meta_cache:
            return self._bundle_meta_cache[bundle_id]
        cat = "general"
        if bundle_path:
            plist_path = os.path.join(bundle_path, "Contents", "Info.plist")
            if os.path.isfile(plist_path):
                try:
                    with open(plist_path, "rb") as f:
                        pl = plistlib.load(f)
                    raw_cat = str(pl.get("LSApplicationCategoryType", ""))
                    if raw_cat:
                        cat = raw_cat.replace("public.app-category.", "")
                except Exception:
                    pass
        self._bundle_meta_cache[bundle_id] = cat
        return cat

    # =================================================================
    # 3_window_context.csv (30컬럼) 스냅샷 생성
    # =================================================================

    def capture_window_context(self) -> dict[str, Any]:
        apps_map = self._query_running_apps_snapshot()

        # 1) 최상단 포커스 앱 (GetFrontProcess)
        front_pid = 0
        front_name = "Unknown"
        psn = ProcessSerialNumber(0, 0)
        if self.cg.GetFrontProcess(byref(psn)) == 0:
            pid_c = c_int32(0)
            self.cg.GetProcessPID(byref(psn), byref(pid_c))
            front_pid = int(pid_c.value)
            name_ref = c_void_p()
            if self.cg.CopyProcessName(byref(psn), byref(name_ref)) == 0 and name_ref:
                front_name = self._from_cfstr(name_ref) or "Unknown"
                self.cf.CFRelease(name_ref)

        app_info = apps_map.get(front_pid, {})
        bundle_id = app_info.get("bundle_id", "") or front_name
        if front_name == "Unknown" and app_info.get("name"):
            front_name = app_info["name"]
        app_id = bundle_id.strip().lower()

        # 2) 가시 창 Z-Order 스택 & 오버레이(Mission Control / Spotlight / 알림 배너) 스캔
        zstack: list[dict[str, Any]] = []
        passthrough_wids: set[int] = set()
        active_win_id = 0
        win_x, win_y, win_w, win_h = 0, 0, 0, 0
        found_active_bounds = False
        mission_control_open = 0
        spotlight_open = 0
        notif_banner_app = ""

        arr = self.cg.CGWindowListCopyWindowInfo(17, 0)  # OnScreenOnly | ExcludeDesktopElements
        if arr:
            try:
                cnt = self.cf.CFArrayGetCount(arr)
                for i in range(cnt):
                    d = self.cf.CFArrayGetValueAtIndex(arr, i)
                    if not d:
                        continue
                    w_pid = self._cfdict_int(d, self._k_pid)
                    w_wid = self._cfdict_int(d, self._k_wid)
                    w_layer = self._cfdict_int(d, self._k_layer)
                    w_alpha = self._cfdict_float(d, self._k_alpha, 1.0)
                    owner_name = self._from_cfstr(self.cf.CFDictionaryGetValue(d, self._k_owner))

                    rect = CGRect()
                    b_ref = self.cf.CFDictionaryGetValue(d, self._k_bounds)
                    if (
                        b_ref
                        and self.cg.CGRectMakeWithDictionaryRepresentation(b_ref, byref(rect))
                        and math.isfinite(rect.origin.x)
                        and math.isfinite(rect.origin.y)
                        and math.isfinite(rect.size.width)
                        and math.isfinite(rect.size.height)
                    ):
                        rx = int(round(rect.origin.x))
                        ry = int(round(rect.origin.y))
                        rw = int(round(rect.size.width))
                        rh = int(round(rect.size.height))
                    else:
                        rx = ry = rw = rh = 0

                    if rw <= 2 or rh <= 2 or w_alpha <= 0.01:
                        continue

                    owner_bid = apps_map.get(w_pid, {}).get("bundle_id", "") or owner_name

                    if owner_bid in SYSTEM_PASSTHROUGH_BUNDLES or owner_name in (
                        "스크린샷",
                        "Screenshot",
                        "WindowManager",
                    ):
                        passthrough_wids.add(w_wid)
                        continue

                    # 시스템 오버레이 감지 (바탕화면 위젯 음수 레이어 제외)
                    if owner_name == "Dock" and w_layer >= 18 and rw > 400 and rh > 300:
                        mission_control_open = 1
                    if owner_name in ("Spotlight", "Raycast", "Alfred") and w_layer > 0:
                        spotlight_open = 1
                    if (
                        owner_name in ("NotificationCenter", "알림 센터")
                        and w_layer >= 20
                        and rh < 250
                        and rw < 500
                    ):
                        notif_banner_app = "NotificationBanner"

                    if w_layer == 0 and w_pid == front_pid and not found_active_bounds:
                        active_win_id = w_wid
                        win_x, win_y, win_w, win_h = rx, ry, rw, rh
                        found_active_bounds = True

                    if len(zstack) < 25 and 0 <= w_layer <= 105:
                        zstack.append(
                            {
                                "win_id": w_wid,
                                "bundle_id": owner_bid,
                                "layer": w_layer,
                                "x": rx,
                                "y": ry,
                                "w": rw,
                                "h": rh,
                                "alpha": round(w_alpha, 2),
                            }
                        )
            finally:
                self.cf.CFRelease(arr)

        self._cached_zstack = zstack
        self._passthrough_wids = passthrough_wids

        # 3) 모니터 배치 & 전체화면 판정
        displays, any_asleep, any_mirror = self._get_displays_info()
        is_fullscreen = 0
        for disp in displays:
            if (
                abs(win_w - disp["w"]) <= 4
                and abs(win_h - disp["h"]) <= 40
                and abs(win_x - disp["x"]) <= 4
            ):
                is_fullscreen = 1
                break

        # 4) 가상 데스크톱 (Spaces) 조회
        virtual_desktop_id = self._get_active_space_id()

        # 5) AXUIElement 내부 창·문서·포커스 UI·진도율·선택 길이 조회
        ax_info = self._query_ax_details(front_pid)
        if ax_info["is_fullscreen"]:
            is_fullscreen = 1

        # 6) 브라우저 활성 시 도메인·경로·시크릿 여부 (제목이 바뀌었을 때만 캐시 갱신)
        raw_title = ax_info["title"]
        url_domain, url_path1, is_incog = ("", "", 0)
        if front_name == "Safari" or front_name in CHROMIUM_BROWSERS:
            cache_key = (front_name, raw_title)
            if cache_key == self._browser_cache_key and raw_title:
                b_title, url_domain, url_path1, is_incog = self._browser_cache_val
                if not raw_title and b_title:
                    raw_title = b_title
            else:
                b_title, raw_url, is_incog = self._fetch_browser_tabs(front_name)
                if not raw_title and b_title:
                    raw_title = b_title
                url_domain, url_path1 = self._sanitize_url(raw_url)
                self._browser_cache_key = (front_name, raw_title)
                self._browser_cache_val = (
                    raw_title,
                    url_domain,
                    url_path1,
                    is_incog,
                )

        # 7) 민감 앱·시크릿창·보안필드 자동 마스킹 (실제 포그라운드 기준)
        is_front_sensitive = self._is_sensitive_foreground(
            app_id,
            front_name,
            raw_title,
            url_domain,
            ax_info["ui_subrole"],
        )
        self._last_front_sensitive = is_front_sensitive
        self._cached_secure_input = 1 if is_front_sensitive else 0
        effective_subrole = "AXSecureTextField" if is_front_sensitive else ax_info["ui_subrole"]

        sanitized_title = self._sanitize_window_title(
            raw_title or front_name,
            front_name,
            app_id,
            is_incog,
            effective_subrole,
        )

        is_os_launcher_open = 1 if (mission_control_open or spotlight_open) else 0

        return {
            "pid": front_pid,
            "app_id": app_id,
            "app_name": front_name,
            "active_window_id": active_win_id,
            "win_x": win_x,
            "win_y": win_y,
            "win_w": win_w,
            "win_h": win_h,
            "is_fullscreen": is_fullscreen,
            "is_minimized": ax_info["is_minimized"],
            "has_modal_sheet": ax_info["has_modal"],
            "is_elevated_window": 0,
            "virtual_desktop_id": virtual_desktop_id,
            "is_os_launcher_open": is_os_launcher_open,
            "sanitized_title": sanitized_title,
            "doc_ext": ax_info["doc_ext"],
            "is_doc_edited": ax_info["is_edited"],
            "focused_ui_role": ax_info["ui_role"],
            "focused_ui_subrole": ax_info["ui_subrole"],
            "ui_scrollbar_pos_pct": ax_info["scroll_pct"],
            "selected_text_char_len": ax_info["sel_len"],
            "caret_char_offset": ax_info["caret_offset"],
            "url_domain": url_domain,
            "url_path_depth1": url_path1,
            "is_incognito": is_incog,
            "displays_json": json.dumps(displays, ensure_ascii=False, separators=(",", ":")),
            "onscreen_zstack_json": json.dumps(zstack, ensure_ascii=False, separators=(",", ":")),
            # 텔레메트리 공유 보조값
            "_notif_banner": notif_banner_app,
            "_any_display_asleep": any_asleep,
            "_any_mirror": any_mirror,
            "_running_apps_map": apps_map,
            "_displays_raw": displays,
        }

    def _cfdict_int(self, d: c_void_p, key: c_void_p, default: int = 0) -> int:
        ref = self.cf.CFDictionaryGetValue(d, key)
        if not ref:
            return default
        val = c_int64(default)
        if self.cf.CFNumberGetValue(ref, 4, byref(val)):  # kCFNumberSInt64Type = 4
            return int(val.value)
        return default

    def _cfdict_float(self, d: c_void_p, key: c_void_p, default: float = 0.0) -> float:
        ref = self.cf.CFDictionaryGetValue(d, key)
        if not ref:
            return default
        val = c_double(default)
        if self.cf.CFNumberGetValue(ref, 6, byref(val)):  # kCFNumberFloat64Type = 6
            return float(val.value)
        return default

    def _get_displays_info(self) -> tuple[list[dict[str, Any]], int, int]:
        displays: list[dict[str, Any]] = []
        any_asleep = 0
        any_mirror = 0
        dids = (c_uint32 * 16)()
        dcnt = c_uint32(0)
        if self.cg.CGGetActiveDisplayList(16, dids, byref(dcnt)) == 0:
            for i in range(dcnt.value):
                did = dids[i]
                b = self.cg.CGDisplayBounds(did)
                asleep = 1 if self.cg.CGDisplayIsAsleep(did) else 0
                mirror = 1 if self.cg.CGDisplayIsInMirrorSet(did) else 0
                if asleep:
                    any_asleep = 1
                if mirror:
                    any_mirror = 1
                hz = 60.0
                mode = self.cg.CGDisplayCopyDisplayMode(did)
                if mode:
                    r = self.cg.CGDisplayModeGetRefreshRate(mode)
                    if r > 0:
                        hz = round(float(r), 1)
                    self.cg.CGDisplayModeRelease(mode)
                displays.append(
                    {
                        "id": int(did),
                        "x": int(round(b.origin.x)) if math.isfinite(b.origin.x) else 0,
                        "y": int(round(b.origin.y)) if math.isfinite(b.origin.y) else 0,
                        "w": int(round(b.size.width)) if math.isfinite(b.size.width) else 0,
                        "h": int(round(b.size.height)) if math.isfinite(b.size.height) else 0,
                        "main": 1 if self.cg.CGDisplayIsMain(did) else 0,
                        "builtin": 1 if self.cg.CGDisplayIsBuiltin(did) else 0,
                        "hz": hz,
                    }
                )
        return displays, any_asleep, any_mirror

    def _get_active_space_id(self) -> str:
        if self.sl is None:
            return "0"
        try:
            cid = self.sl.CGSMainConnectionID()
            return str(int(self.sl.CGSGetActiveSpace(cid)))
        except Exception:
            return "0"

    def _ax_attr(self, elem: c_void_p, attr_key: c_void_p) -> c_void_p | None:
        out = c_void_p()
        if self.cg.AXUIElementCopyAttributeValue(elem, attr_key, byref(out)) == 0 and out.value:
            return out
        return None

    def _ax_bool(self, elem: c_void_p, attr_key: c_void_p) -> int:
        ref = self._ax_attr(elem, attr_key)
        if not ref:
            return 0
        res = 1 if self.cf.CFBooleanGetValue(ref) else 0
        self.cf.CFRelease(ref)
        return res

    def _ax_str(self, elem: c_void_p, attr_key: c_void_p) -> str:
        ref = self._ax_attr(elem, attr_key)
        if not ref:
            return ""
        s = self._from_cfstr(ref)
        self.cf.CFRelease(ref)
        return s

    def _query_ax_details(self, pid: int) -> dict[str, Any]:
        info = {
            "title": "",
            "doc_ext": "",
            "is_edited": 0,
            "is_fullscreen": 0,
            "is_minimized": 0,
            "has_modal": 0,
            "ui_role": "",
            "ui_subrole": "",
            "scroll_pct": -1.0,
            "sel_len": 0,
            "caret_offset": -1,
        }
        if pid <= 0 or not self.cg.AXIsProcessTrusted():
            return info

        app_ref = self.cg.AXUIElementCreateApplication(pid)
        if not app_ref:
            return info

        try:
            win_ref = self._ax_attr(app_ref, self._ax_focused_win)
            if win_ref:
                try:
                    info["title"] = self._ax_str(win_ref, self._ax_title)
                    doc_url = self._ax_str(win_ref, self._ax_doc)
                    if doc_url:
                        path_part = unquote(urlparse(doc_url).path or doc_url)
                        _, ext = os.path.splitext(path_part)
                        ext_low = ext.lower()[:12]
                        if (
                            ext_low in VALID_DOC_EXTENSIONS
                            or (1 < len(ext_low) <= 8 and ext_low[1:].isalnum() and not ext_low[1:].isdigit())
                        ):
                            info["doc_ext"] = ext_low
                    elif info["title"]:
                        # 창 제목에서 실제 파일 확장자만 보조 추출 (날짜 '11.26', 버전 'v1.2' 등 오인식 차단)
                        for part in info["title"].replace(" - ", "—").split("—"):
                            token = part.strip()
                            _, ext = os.path.splitext(token)
                            ext_low = ext.lower()
                            if ext_low in VALID_DOC_EXTENSIONS:
                                info["doc_ext"] = ext_low
                                break

                    info["is_edited"] = self._ax_bool(win_ref, self._ax_edited)
                    info["is_fullscreen"] = self._ax_bool(win_ref, self._ax_full)
                    info["is_minimized"] = self._ax_bool(win_ref, self._ax_min)
                    if self._ax_bool(win_ref, self._ax_modal):
                        info["has_modal"] = 1
                    else:
                        sheets = self._ax_attr(win_ref, self._ax_sheets)
                        if sheets:
                            if self.cf.CFArrayGetCount(sheets) > 0:
                                info["has_modal"] = 1
                            self.cf.CFRelease(sheets)

                    vscroll = self._ax_attr(win_ref, self._ax_vscroll)
                    if vscroll:
                        val_ref = self._ax_attr(vscroll, self._ax_val)
                        if val_ref:
                            dval = c_double(-1.0)
                            if self.cf.CFNumberGetValue(val_ref, 6, byref(dval)):
                                if 0.0 <= dval.value <= 1.0:
                                    info["scroll_pct"] = round(float(dval.value), 4)
                            self.cf.CFRelease(val_ref)
                        self.cf.CFRelease(vscroll)
                finally:
                    self.cf.CFRelease(win_ref)

            fui_ref = self._ax_attr(app_ref, self._ax_focused_ui)
            if fui_ref:
                try:
                    info["ui_role"] = self._ax_str(fui_ref, self._ax_role)
                    info["ui_subrole"] = self._ax_str(fui_ref, self._ax_subrole)

                    if info["ui_subrole"] != "AXSecureTextField":
                        rng_ref = self._ax_attr(fui_ref, self._ax_sel_range)
                        if rng_ref:
                            cfr = CFRange(0, 0)
                            if self.cg.AXValueGetValue(rng_ref, 4, byref(cfr)):  # kAXValueCFRangeType = 4
                                info["caret_offset"] = max(0, int(cfr.location))
                                info["sel_len"] = max(0, int(cfr.length))
                            self.cf.CFRelease(rng_ref)

                        if info["scroll_pct"] < 0:
                            vs2 = self._ax_attr(fui_ref, self._ax_vscroll)
                            if vs2:
                                vr2 = self._ax_attr(vs2, self._ax_val)
                                if vr2:
                                    dv2 = c_double(-1.0)
                                    if self.cf.CFNumberGetValue(vr2, 6, byref(dv2)):
                                        if 0.0 <= dv2.value <= 1.0:
                                            info["scroll_pct"] = round(float(dv2.value), 4)
                                    self.cf.CFRelease(vr2)
                                self.cf.CFRelease(vs2)
                finally:
                    self.cf.CFRelease(fui_ref)
        finally:
            self.cf.CFRelease(app_ref)

        return info

    def _fetch_browser_tabs(self, browser_name: str) -> tuple[str, str, int]:
        """브라우저 탭 제목이 변경되었을 때만 1회 호출되어 활성 탭 제목·URL·시크릿 여부를 가져옵니다."""
        if browser_name == "Safari":
            script = '''
            tell application "Safari"
                if (count of windows) is 0 then return ""
                set curTab to current tab of front window
                set tTitle to name of curTab
                set tURL to URL of curTab
                if tTitle is missing value then set tTitle to ""
                if tURL is missing value then set tURL to ""
                return tTitle & "|||" & tURL & "|||0"
            end tell
            '''
        else:
            script = f'''
            tell application "{browser_name}"
                if (count of windows) is 0 then return ""
                set fw to front window
                set isIncog to 0
                try
                    if mode of fw is "incognito" then set isIncog to 1
                end try
                set curTab to active tab of fw
                set tTitle to title of curTab
                set tURL to URL of curTab
                return tTitle & "|||" & tURL & "|||" & isIncog
            end tell
            '''
        try:
            out = subprocess.check_output(
                ["/usr/bin/osascript", "-e", script],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=1.2,
            ).strip()
            parts = out.split("|||")
            if len(parts) == 3:
                return (
                    parts[0].strip(),
                    parts[1].strip(),
                    int(parts[2] or 0),
                )
        except Exception:
            pass
        return ("", "", 0)

    def _sanitize_url(self, raw_url: str) -> tuple[str, str]:
        if not raw_url:
            return ("", "")
        try:
            parsed = urlparse(raw_url)
            domain = (parsed.netloc or "").lower()
            if domain.startswith("www."):
                domain = domain[4:]
            segs = [s for s in (parsed.path or "").split("/") if s]
            path1 = f"/{segs[0][:24]}" if segs else "/"
            return (domain, path1)
        except Exception:
            return ("", "")

    def _sanitize_window_title(
        self,
        title: str,
        app_name: str,
        bundle_id: str,
        is_incog: int,
        ui_subrole: str,
    ) -> str:
        if is_incog:
            return "[Masked:Incognito]"
        if ui_subrole == "AXSecureTextField":
            return "[Masked:SecureInput]"
        check_str = f"{app_name} {bundle_id}".lower()
        for priv in MASKED_PRIVATE_APPS:
            if priv in check_str:
                return f"[Masked:{app_name}]"
        # 개인정보 최소화: 영어 40자 / 한글 20자 분량만 보존 (공백 카운트 제외)
        return truncate_title_for_privacy(title)

    # =================================================================
    # 4_system_telemetry.csv (37컬럼) 스냅샷 생성
    # =================================================================

    def _io_service_dict(self, service_name: bytes) -> dict[str, Any] | None:
        svc = self.iokit.IOServiceGetMatchingService(0, self.iokit.IOServiceMatching(service_name))
        if not svc:
            return None
        props = c_void_p()
        res = None
        try:
            if self.iokit.IORegistryEntryCreateCFProperties(svc, byref(props), None, 0) == 0 and props:
                xml_data = self.cf.CFPropertyListCreateData(None, props, 100, 0, None)
                if xml_data:
                    length = self.cf.CFDataGetLength(xml_data)
                    ptr = self.cf.CFDataGetBytePtr(xml_data)
                    if length > 0 and ptr:
                        raw = ctypes.string_at(ptr, length)
                        res = plistlib.loads(raw)
                    self.cf.CFRelease(xml_data)
                self.cf.CFRelease(props)
        except Exception:
            res = None
        finally:
            self.iokit.IOObjectRelease(svc)
        return res

    def _get_ram_used_pct(self) -> float:
        vm = vm_statistics64_head_t()
        cnt = c_uint32(sizeof(vm_statistics64_head_t) // 4)
        if self.libc.host_statistics64(self.libc.mach_host_self(), 4, byref(vm), byref(cnt)) != 0:
            return 0.0
        used_pages = int(vm.active_count) + int(vm.wire_count) + int(vm.compressor_page_count)
        pct = (used_pages * self.page_size_bytes / max(1, self.total_ram_bytes)) * 100.0
        return round(min(100.0, max(0.0, pct)), 1)

    def _is_display_video_assertion_active(self) -> int:
        """
        IOKit 전원 어서션(PreventUserIdleDisplaySleep / NoDisplaySleepAssertion)을 통해
        화면에 실제 영상(브라우저 HTMLMediaElement, IINA/VLC/QuickTime 등)이 재생 중인지 판별합니다.
        - 백그라운드 탭으로 내려간 유튜브 BGM이나 순수 음악 앱(Spotify·Apple Music)은
          PreventUserIdleDisplaySleep을 걸지 않으므로 자동으로 0이 반환됩니다.
        - 1단계 IOPMCopyAssertionsStatus에서 전체 상태가 0이면 즉시 반환하여 오버헤드를 최소화합니다.
        """
        st_dict = c_void_p()
        try:
            if self.iokit.IOPMCopyAssertionsStatus(byref(st_dict)) != 0 or not st_dict.value:
                return 0
            any_disp_assert = False
            for k_ref in (self._pm_disp_sleep, self._pm_no_disp_sleep):
                v_ref = self.cf.CFDictionaryGetValue(st_dict, k_ref)
                if v_ref:
                    flag_val = c_int64(0)
                    if self.cf.CFNumberGetValue(v_ref, 4, byref(flag_val)) and flag_val.value > 0:
                        any_disp_assert = True
                        break
            if not any_disp_assert:
                return 0
        except Exception:
            return 0
        finally:
            if st_dict.value:
                self.cf.CFRelease(st_dict)

        by_pid = c_void_p()
        try:
            if self.iokit.IOPMCopyAssertionsByProcess(byref(by_pid)) != 0 or not by_pid.value:
                return 0
            cnt = int(self.cf.CFDictionaryGetCount(by_pid))
            if cnt <= 0 or cnt > 512:
                return 0
            keys = (c_void_p * cnt)()
            vals = (c_void_p * cnt)()
            self.cf.CFDictionaryGetKeysAndValues(by_pid, keys, vals)
            local_buf = ctypes.create_string_buffer(256)

            def _read_str(cf_str_ref: int | c_void_p | None) -> str:
                ptr = cf_str_ref.value if isinstance(cf_str_ref, c_void_p) else cf_str_ref
                if not ptr:
                    return ""
                if self.cf.CFStringGetCString(ptr, local_buf, 256, 0x08000100):
                    return local_buf.value.decode("utf-8", errors="ignore")
                return ""

            for i in range(cnt):
                pid_num = c_int64(0)
                if keys[i] and self.cf.CFNumberGetValue(keys[i], 4, byref(pid_num)):
                    if int(pid_num.value) == self._own_pid:
                        continue
                arr = vals[i]
                if not arr:
                    continue
                acnt = int(self.cf.CFArrayGetCount(arr))
                for j in range(acnt):
                    ad = self.cf.CFArrayGetValueAtIndex(arr, j)
                    if not ad:
                        continue
                    atype = _read_str(self.cf.CFDictionaryGetValue(ad, self._pm_assert_true_type))
                    if not atype:
                        atype = _read_str(self.cf.CFDictionaryGetValue(ad, self._pm_assert_type))
                    if atype not in ("PreventUserIdleDisplaySleep", "NoDisplaySleepAssertion"):
                        continue
                    pname = _read_str(self.cf.CFDictionaryGetValue(ad, self._pm_proc_name)).strip().lower()
                    if pname in NON_VIDEO_DISPLAY_ASSERT_PROCS:
                        continue
                    aname = _read_str(self.cf.CFDictionaryGetValue(ad, self._pm_assert_name)).strip().lower()
                    if any(skip in aname for skip in ("caffeinate", "amphetamine", "keepingyouawake")):
                        continue
                    return 1
            return 0
        except Exception:
            return 0
        finally:
            if by_pid.value:
                self.cf.CFRelease(by_pid)

    def capture_system_telemetry(self, ctx_snapshot: dict[str, Any]) -> list[Any]:
        now_mono = time.monotonic()
        ts_ns = time.monotonic_ns()
        ep_ms = int(time.time() * 1000)

        front_pid = int(ctx_snapshot.get("pid", 0))
        apps_map: dict[int, dict[str, Any]] = ctx_snapshot.get("_running_apps_map", {})
        displays_raw: list[dict[str, Any]] = ctx_snapshot.get("_displays_raw", [])

        # 1) 배터리 잔량 · AC 전원 연결 여부 (데스크톱 Mac 등 무배터리 기기는 -1 / 1)
        bat = self._io_service_dict(b"AppleSmartBattery")
        if bat:
            cur_cap = int(bat.get("CurrentCapacity", 0) or 0)
            max_cap = int(bat.get("MaxCapacity", 100) or 100)
            bat_pct: float | int = (
                cur_cap if max_cap == 100 else round((cur_cap / max(1, max_cap)) * 100.0, 1)
            )
            is_ac = 1 if bat.get("ExternalConnected", False) else 0
        else:
            bat_pct = -1
            is_ac = 1

        # 클립보드 변경 시퀀스 (NSPasteboard.changeCount — 원문 미열람)
        pool = self.objc.objc_autoreleasePoolPush()
        try:
            pb_cls = self.objc.objc_getClass(b"NSPasteboard")
            pb = self._msg_ptr(pb_cls, self.objc.sel_registerName(b"generalPasteboard"))
            clipboard_seq = int(self._msg_int(pb, self.objc.sel_registerName(b"changeCount")))
        except Exception:
            clipboard_seq = 0
        finally:
            self.objc.objc_autoreleasePoolPop(pool)

        # 2) 시스템 전체 CPU%
        sys_user_pct, sys_sys_pct = self._get_system_cpu_pct()

        # 3) 활성 앱 CPU%, RAM MB, 스레드 수 & 디스크 누적 R/W
        front_cpu_pct, front_mem_mb, front_threads, disk_r, disk_w = self._get_front_proc_stats(
            front_pid, now_mono
        )

        # 4) 터미널 프로세스 트리 CPU%, 실행 프로세스명, 자식 수 & GUI/Docker 실행 현황
        (
            term_cpu_pct,
            term_fg_proc,
            term_child_cnt,
            gui_cnt,
            docker_vm_on,
        ) = self._scan_process_tree_stats(apps_map, now_mono)

        # 5) GPU 엔진 점유율 / 하드웨어 비디오 디코더 활성 여부
        gpu_dict = self._io_service_dict(b"IOAccelerator") or {}
        perf = (
            gpu_dict.get("PerformanceStatistics", {})
            if isinstance(gpu_dict.get("PerformanceStatistics"), dict)
            else {}
        )
        gpu_util = int(
            perf.get("Device Utilization %", perf.get("GPU Activity(%)", 0)) or 0
        )
        renderer_util = int(perf.get("Renderer Utilization %", 0) or 0)
        tiler_util = int(perf.get("Tiler Utilization %", 0) or 0)
        gpu_util = max(gpu_util, renderer_util, tiler_util)
        # Intel 맥(Video Engine Utilization %) + Apple Silicon 맥(PreventUserIdleDisplaySleep 미디어 어서션) 통합 감지
        gpu_video_active = (
            1
            if (
                perf.get("Video Engine Utilization %", 0)
                or self._is_display_video_assertion_active()
            )
            else 0
        )

        # 6) 물리 RAM 실사용률(%) & Swap MB
        ram_used_pct = self._get_ram_used_pct()

        xsw = xsw_usage()
        sz_x = c_size_t(sizeof(xsw))
        swap_mb = 0.0
        if self.libc.sysctlbyname(b"vm.swapusage", byref(xsw), byref(sz_x), None, 0) == 0:
            swap_mb = round(xsw.xsu_used / 1_048_576.0, 1)

        # 7) 네트워크 누적 바이트 & 연결 방식 / VPN
        net_rx, net_tx, net_mode, is_vpn, env_hash = self._get_network_stats(displays_raw, is_ac)

        # 8) 오디오 출력 · 마이크 활성 상태
        audio_on, audio_route, audio_hash, mic_on = self._get_audio_states()

        # 9) 화면 잠금 · 절전 · 화면 공유(미러링) · OS 알림 토스트 노출 여부
        is_locked = self._is_screen_locked()
        is_asleep = int(ctx_snapshot.get("_any_display_asleep", 0))
        if is_asleep and not self._prev_power_asleep:
            power_event = "will_sleep"
        elif not is_asleep and self._prev_power_asleep:
            power_event = "did_wake"
        else:
            power_event = "active"
        self._prev_power_asleep = bool(is_asleep)

        screen_sharing = int(ctx_snapshot.get("_any_mirror", 0))
        is_notif_toast = 1 if ctx_snapshot.get("_notif_banner") else 0

        # 10) 워크스페이스 파일 변경 & 로컬 개발 포트
        fs_ev = self._check_fs_events()
        dev_ports = self._probe_localhost_dev_ports()

        return [
            ts_ns,
            ep_ms,
            bat_pct,
            is_ac,
            power_event,
            sys_user_pct,
            sys_sys_pct,
            front_cpu_pct,
            front_mem_mb,
            front_threads,
            term_cpu_pct,
            term_fg_proc,
            term_child_cnt,
            gpu_util,
            gpu_video_active,
            ram_used_pct,
            swap_mb,
            disk_r,
            disk_w,
            net_rx,
            net_tx,
            audio_on,
            audio_route,
            audio_hash,
            mic_on,
            is_locked,
            is_asleep,
            screen_sharing,
            clipboard_seq,
            is_notif_toast,
            fs_ev,
            dev_ports,
            gui_cnt,
            docker_vm_on,
            env_hash,
            net_mode,
            is_vpn,
        ]

    def _get_system_cpu_pct(self) -> tuple[float, float]:
        info = host_cpu_load_info_data_t()
        cnt = c_uint32(4)
        if self.libc.host_statistics(self.libc.mach_host_self(), 3, byref(info), byref(cnt)) != 0:
            return (0.0, 0.0)
        ticks = list(info.cpu_ticks)  # user, sys, idle, nice
        if self._prev_cpu_ticks is None:
            self._prev_cpu_ticks = ticks
            return (0.0, 0.0)
        du = max(0, ticks[0] - self._prev_cpu_ticks[0]) + max(0, ticks[3] - self._prev_cpu_ticks[3])
        ds = max(0, ticks[1] - self._prev_cpu_ticks[1])
        di = max(0, ticks[2] - self._prev_cpu_ticks[2])
        self._prev_cpu_ticks = ticks
        tot = du + ds + di
        if tot <= 0:
            return (0.0, 0.0)
        return (round((du / tot) * 100.0, 1), round((ds / tot) * 100.0, 1))

    def _get_front_proc_stats(
        self, pid: int, now_mono: float
    ) -> tuple[float, float, int, int, int]:
        if pid <= 0:
            return (0.0, 0.0, 0, 0, 0)
        ru = rusage_info_v4()
        cpu_pct = 0.0
        mem_mb = 0.0
        disk_r = 0
        disk_w = 0
        if self.libc.proc_pid_rusage(pid, 4, byref(ru)) == 0:
            mem_mb = round(ru.ri_phys_footprint / 1_048_576.0, 1)
            disk_r = int(ru.ri_diskio_bytesread)
            disk_w = int(ru.ri_diskio_byteswritten)
            tot_ns = int(ru.ri_user_time + ru.ri_system_time)
            if self._prev_front_rusage is not None and self._prev_front_rusage[0] == pid:
                dt = max(1e-3, now_mono - self._prev_front_rusage[1])
                d_ns = max(0, tot_ns - self._prev_front_rusage[2])
                # Apple Silicon mach_absolute_time tick(24MHz = ~41.67ns) 또는 ns 보정
                cpu_pct = min(100.0 * self.cpu_cores, round((d_ns / 24_000_000.0 / dt) * 100.0, 1))
            self._prev_front_rusage = (pid, now_mono, tot_ns)

        ti = proc_taskinfo()
        threads = 0
        if self.libc.proc_pidinfo(pid, 4, 0, byref(ti), sizeof(ti)) == sizeof(ti):
            threads = int(ti.pti_threadnum)
        return (cpu_pct, mem_mb, threads, disk_r, disk_w)

    def _scan_process_tree_stats(
        self, apps_map: dict[int, dict[str, Any]], now_mono: float
    ) -> tuple[float, str, int, int, int]:
        gui_cnt = sum(1 for a in apps_map.values() if a.get("policy") == 0)
        term_roots = {
            pid
            for pid, a in apps_map.items()
            if a.get("name") in TERMINAL_APPS or "terminal" in a.get("bundle_id", "").lower() or "iterm" in a.get("bundle_id", "").lower()
        }

        buf_cnt = 4096
        pids_arr = (c_int * buf_cnt)()
        bytes_ret = self.libc.proc_listallpids(pids_arr, sizeof(pids_arr))
        n_pids = max(0, bytes_ret // sizeof(c_int))

        children_map: dict[int, list[tuple[int, str]]] = {}
        docker_vm_on = 0
        bi = proc_bsdinfo()
        bsize = sizeof(bi)

        for i in range(n_pids):
            p = pids_arr[i]
            if p <= 0:
                continue
            if self.libc.proc_pidinfo(p, 3, 0, byref(bi), bsize) == bsize:
                ppid = int(bi.pbi_ppid)
                pname = bi.pbi_name.decode("utf-8", errors="ignore") or bi.pbi_comm.decode(
                    "utf-8", errors="ignore"
                )
                low = pname.lower()
                if low in ("com.docker.backend", "qemu-system-aarch64", "prl_vm_app", "simulator"):
                    docker_vm_on = 1
                children_map.setdefault(ppid, []).append((p, pname))

        # 터미널 하위 트리 BFS 탐색
        visited: set[int] = set()
        queue = list(term_roots)
        fg_proc = "none"
        shells = {"zsh", "-zsh", "bash", "-bash", "fish", "login", "tmux"}

        while queue:
            curr = queue.pop(0)
            for child_pid, cname in children_map.get(curr, []):
                if child_pid not in visited and child_pid != os.getpid():
                    visited.add(child_pid)
                    queue.append(child_pid)
                    if cname.lower() not in shells:
                        fg_proc = cname[:28]

        if term_roots and fg_proc == "none":
            fg_proc = "idle_shell"

        tot_ticks = 0
        ru = rusage_info_v4()
        for tpid in visited:
            if self.libc.proc_pid_rusage(tpid, 4, byref(ru)) == 0:
                tot_ticks += int(ru.ri_user_time + ru.ri_system_time)

        term_cpu_pct = 0.0
        if self._prev_term_rusage is not None:
            dt = max(1e-3, now_mono - self._prev_term_rusage[0])
            d_ticks = max(0, tot_ticks - self._prev_term_rusage[1])
            term_cpu_pct = min(
                100.0 * self.cpu_cores, round((d_ticks / 24_000_000.0 / dt) * 100.0, 1)
            )
        self._prev_term_rusage = (now_mono, tot_ticks)

        return (term_cpu_pct, fg_proc, len(visited), gui_cnt, docker_vm_on)

    def _get_network_stats(
        self, displays: list[dict[str, Any]], is_ac: int
    ) -> tuple[int, int, str, int, str]:
        ifa_head = POINTER(ifaddrs)()
        rx_tot, tx_tot = 0, 0
        active_ifaces: list[str] = []
        is_vpn = 0

        if self.libc.getifaddrs(byref(ifa_head)) == 0 and ifa_head:
            try:
                cur = ifa_head
                while cur:
                    node = cur.contents
                    name = node.ifa_name.decode("utf-8", errors="ignore") if node.ifa_name else ""
                    flags = int(node.ifa_flags)
                    is_up = bool(flags & 0x1) and bool(flags & 0x40)  # IFF_UP | IFF_RUNNING
                    if node.ifa_addr:
                        fam = int(node.ifa_addr.contents.sa_family)
                        if fam == 18 and node.ifa_data and not name.startswith("lo"):  # AF_LINK
                            d = cast(node.ifa_data, POINTER(if_data)).contents
                            rx_tot += int(d.ifi_ibytes)
                            tx_tot += int(d.ifi_obytes)
                        elif fam == 2 and is_up and not name.startswith("lo"):  # AF_INET
                            active_ifaces.append(name)
                            if name.startswith(("utun", "ppp", "ipsec", "tun", "tap")):
                                is_vpn = 1
                    cur = node.ifa_next
            finally:
                self.libc.freeifaddrs(ifa_head)

        if any(i.startswith("bridge") for i in active_ifaces):
            net_mode = "Hotspot"
        elif any(i.startswith("en") and i != "en0" for i in active_ifaces):
            net_mode = "EthernetOrTether"
        elif "en0" in active_ifaces:
            net_mode = "WiFi"
        else:
            net_mode = "Offline"

        # 위치 권한 팝업 없이 환경(집 데스크셋업 vs 외출 노트북)을 구분하는 비식별 환경 해시
        disp_sig = "|".join(f"{d['id']}:{d['w']}x{d['h']}" for d in displays)
        env_raw = f"{disp_sig}|ac={is_ac}|net={net_mode}"
        env_hash = hashlib.sha256(env_raw.encode("utf-8")).hexdigest()[:8]
        return (rx_tot, tx_tot, net_mode, is_vpn, env_hash)

    def _get_audio_states(self) -> tuple[int, str, str, int]:
        audio_on = 0
        route = "Speaker"
        dev_hash = "0000"
        mic_on = 0

        # 기본 출력 장치
        addr_out = AudioObjectPropertyAddress(_fourcc("dOut"), _fourcc("glob"), 0)
        out_id = c_uint32(0)
        sz = c_uint32(4)
        if self.ca.AudioObjectGetPropertyData(1, byref(addr_out), 0, None, byref(sz), byref(out_id)) == 0 and out_id.value:
            dev_hash = hashlib.sha256(str(out_id.value).encode()).hexdigest()[:6]
            addr_run = AudioObjectPropertyAddress(_fourcc("gone"), _fourcc("glob"), 0)
            run_val = c_uint32(0)
            sz_r = c_uint32(4)
            if self.ca.AudioObjectGetPropertyData(out_id.value, byref(addr_run), 0, None, byref(sz_r), byref(run_val)) == 0:
                audio_on = 1 if run_val.value else 0

            addr_tr = AudioObjectPropertyAddress(_fourcc("tran"), _fourcc("glob"), 0)
            tr_val = c_uint32(0)
            sz_t = c_uint32(4)
            if self.ca.AudioObjectGetPropertyData(out_id.value, byref(addr_tr), 0, None, byref(sz_t), byref(tr_val)) == 0:
                if tr_val.value in (_fourcc("bltu"), _fourcc("bler")):
                    route = "Bluetooth_Headphones"
                elif tr_val.value == _fourcc("usb "):
                    route = "USB_Audio"
                elif tr_val.value in (_fourcc("hdmi"), _fourcc("dprt")):
                    route = "Display_Audio"
                else:
                    route = "BuiltIn_Audio"

        # 기본 입력 장치 (오디오 스트림 접근 없이 장치 활성 비트만 확인)
        addr_in = AudioObjectPropertyAddress(_fourcc("dIn "), _fourcc("glob"), 0)
        in_id = c_uint32(0)
        sz_in = c_uint32(4)
        if self.ca.AudioObjectGetPropertyData(1, byref(addr_in), 0, None, byref(sz_in), byref(in_id)) == 0 and in_id.value:
            addr_run = AudioObjectPropertyAddress(_fourcc("gone"), _fourcc("glob"), 0)
            run_in = c_uint32(0)
            sz_ri = c_uint32(4)
            if self.ca.AudioObjectGetPropertyData(in_id.value, byref(addr_run), 0, None, byref(sz_ri), byref(run_in)) == 0:
                mic_on = 1 if run_in.value else 0

        return (audio_on, route, dev_hash, mic_on)

    def _is_screen_locked(self) -> int:
        sess = self.cg.CGSessionCopyCurrentDictionary()
        if not sess:
            return 0
        try:
            ref = self.cf.CFDictionaryGetValue(sess, self._k_locked)
            if ref and self.cf.CFBooleanGetValue(ref):
                return 1
            return 0
        finally:
            self.cf.CFRelease(sess)

    def _safe_mtime(self, path: str) -> float:
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0.0

    def _scan_workspace_mtime(self) -> float:
        latest = 0.0
        for sub in ("src", "docs"):
            target = os.path.join(self.workspace_dir, sub)
            if not os.path.isdir(target):
                continue
            for root, _dirs, files in os.walk(target):
                for fn in files:
                    if fn.endswith((".py", ".md", ".json", ".yaml", ".ts", ".tsx", ".js", ".html")):
                        mt = self._safe_mtime(os.path.join(root, fn))
                        if mt > latest:
                            latest = mt
        return latest

    def _check_fs_events(self) -> str:
        git_mt = self._safe_mtime(os.path.join(self.workspace_dir, ".git", "logs", "HEAD"))
        if git_mt > self._git_head_mtime > 0:
            self._git_head_mtime = git_mt
            return "git_commit"
        self._git_head_mtime = max(self._git_head_mtime, git_mt)

        dl_mt = self._safe_mtime(self.downloads_dir)
        if dl_mt > self._downloads_mtime > 0:
            self._downloads_mtime = dl_mt
            return "file_downloaded"
        self._downloads_mtime = max(self._downloads_mtime, dl_mt)

        ws_mt = self._scan_workspace_mtime()
        if ws_mt > self._workspace_latest_mtime > 0:
            self._workspace_latest_mtime = ws_mt
            return "code_or_doc_saved"
        self._workspace_latest_mtime = max(self._workspace_latest_mtime, ws_mt)

        return "none"

    def _probe_localhost_dev_ports(self) -> str:
        open_ports: list[str] = []
        for port in COMMON_DEV_PORTS:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(0.002)
            try:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    open_ports.append(str(port))
            except Exception:
                pass
            finally:
                s.close()
        return "|".join(open_ports)

    def _detect_continuity_state(self, displays: list[dict[str, Any]]) -> str:
        for d in displays:
            if not d.get("builtin") and (
                (d["w"] in (1336, 1366, 1194, 1180, 1024, 1112))
                or (d["h"] in (933, 1024, 834, 820))
            ):
                return "sidecar_or_tablet_display"
        return "none"

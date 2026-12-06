"""
공부시간 측정 AI 앱 (v2) — 맥·윈도우 100% 공통 99컬럼 로우데이터 스키마 및 배치 스트림 라이터
(4개 CSV 합계: 키보드 12 + 마우스 20 + 창 컨텍스트 30 + 시스템 텔레메트리 37 = 총 99컬럼)
"""

from __future__ import annotations

from collections import deque
import csv
import json
import os
import re
import threading
from typing import Any
import unicodedata

# =====================================================================
# 맥 · 윈도우 100% 공통 4개 시계열 CSV 컬럼 정의 (총 99컬럼) + 0_session_meta.json
# =====================================================================

KEYBOARD_COLUMNS = [
    "timestamp_ns",
    "epoch_ms",
    "event_type",
    "key_token",
    "hand_zone",
    "is_autorepeat",
    "mod_mask",
    "caps_lock_on",
    "ime_language",
    "keyboard_hw_id",
    "is_secure_input",
    "target_pid",
]  # 12 columns

MOUSE_COLUMNS = [
    "timestamp_ns",
    "epoch_ms",
    "event_type",
    "cursor_x",
    "cursor_y",
    "raw_dx",
    "raw_dy",
    "button_number",
    "click_state",
    "event_seq_number",
    "pressure",
    "pointer_subtype",
    "scroll_unit_type",
    "cursor_shape",
    "window_id_under_cursor",
    "mod_mask",
    "scroll_px_dy",
    "scroll_px_dx",
    "scroll_line_dy",
    "scroll_line_dx",
]  # 20 columns

WINDOW_CONTEXT_COLUMNS = [
    "timestamp_ns",
    "epoch_ms",
    "change_trigger",
    "pid",
    "app_id",
    "app_name",
    "active_window_id",
    "win_x",
    "win_y",
    "win_w",
    "win_h",
    "is_fullscreen",
    "is_minimized",
    "has_modal_sheet",
    "is_elevated_window",
    "virtual_desktop_id",
    "is_os_launcher_open",
    "sanitized_title",
    "doc_ext",
    "is_doc_edited",
    "focused_ui_role",
    "focused_ui_subrole",
    "ui_scrollbar_pos_pct",
    "selected_text_char_len",
    "caret_char_offset",
    "url_domain",
    "url_path_depth1",
    "is_incognito",
    "displays_json",
    "onscreen_zstack_json",
]  # 30 columns

SYSTEM_TELEMETRY_COLUMNS = [
    "timestamp_ns",
    "epoch_ms",
    # 전원 · 절전 상태 (3)
    "battery_pct",
    "is_ac_powered",
    "power_sleep_event",
    # CPU · GPU · RAM · 디스크 · 네트워크 동적 부하 (16)
    "sys_cpu_user_pct",
    "sys_cpu_sys_pct",
    "front_app_cpu_pct",
    "front_app_mem_mb",
    "front_app_threads",
    "terminal_tree_cpu_pct",
    "terminal_fg_proc",
    "terminal_child_cnt",
    "gpu_device_util_pct",
    "gpu_video_decoder_active",
    "ram_used_pct",
    "swap_used_mb",
    "disk_read_bytes",
    "disk_write_bytes",
    "net_rx_bytes",
    "net_tx_bytes",
    # 오디오 · 마이크 상태 (4)
    "is_audio_output_active",
    "audio_output_route",
    "audio_device_hash",
    "is_mic_active",
    # 유휴 · 작업 생태계 · 클립보드 · 네트워크 환경 (12)
    "is_screen_locked",
    "is_display_asleep",
    "is_screen_sharing",
    "clipboard_change_seq",
    "is_notif_toast_visible",
    "fs_workspace_event",
    "active_localhost_ports",
    "running_gui_apps_cnt",
    "is_docker_vm_running",
    "location_env_hash",
    "net_mode",
    "is_vpn_on",
]  # 37 columns (합계: 12 + 20 + 30 + 37 = 99 columns)

SESSION_INDEX_COLUMNS = [
    "session_id",
    "날짜",
    "시작_시간",
    "종료_시간",
    "측정_시간(분)",
    "Q1_세션대분류",
    "Q2_주작업종류",
    "Q3_오프라인도구",
    "Q4_시작컨디션",
    "Q5_체감집중도",
    "Q6_구간라벨수",
    "Q7_막힘정도",
    "Q8_종료피로도",
    "선택메모",
    "키보드_행수",
    "마우스_행수",
    "창컨텍스트_행수",
    "시스템텔레메트리_행수",
    "세션_폴더_경로",
]

# =====================================================================
# macOS 가상 키코드 -> 비식별 토큰(key_token) 및 운지 구역(hand_zone) 매핑
# (문자열 원문 복원이 불가능하도록 일반 글자키는 그룹 토큰으로만 분류)
# =====================================================================

SPECIAL_KEY_TOKENS: dict[int, tuple[str, str]] = {
    36: ("Enter", "R_home"),
    76: ("NumpadEnter", "Numpad"),
    48: ("Tab", "L_top"),
    49: ("Space", "Thumb"),
    51: ("Backspace", "R_top"),
    117: ("ForwardDelete", "Nav_Arrow"),
    53: ("Esc", "Func"),
    57: ("CapsLock", "L_home"),
    63: ("Fn", "Mod_Key"),
    104: ("LangSwitch", "Lang_Key"),
    # 방향키 & 탐색키
    123: ("Arrow_Left", "Nav_Arrow"),
    124: ("Arrow_Right", "Nav_Arrow"),
    125: ("Arrow_Down", "Nav_Arrow"),
    126: ("Arrow_Up", "Nav_Arrow"),
    115: ("Home", "Nav_Arrow"),
    119: ("End", "Nav_Arrow"),
    116: ("PageUp", "Nav_Arrow"),
    121: ("PageDown", "Nav_Arrow"),
    # 기능키 F1 ~ F20
    122: ("F1", "Func"),
    120: ("F2", "Func"),
    99: ("F3", "Func"),
    118: ("F4", "Func"),
    96: ("F5", "Func"),
    97: ("F6", "Func"),
    98: ("F7", "Func"),
    100: ("F8", "Func"),
    101: ("F9", "Func"),
    109: ("F10", "Func"),
    103: ("F11", "Func"),
    111: ("F12", "Func"),
    105: ("F13", "Func"),
    107: ("F14", "Func"),
    113: ("F15", "Func"),
    # 조합키 단독 코드 (맥 엄지 Cmd vs 윈도우 새끼손가락 Ctrl 분포 왜곡 방지를 위해 전 보조키를 Mod_Key로 통일)
    54: ("Mod_Primary", "Mod_Key"),    # macOS Right Cmd / Windows Right Ctrl
    55: ("Mod_Primary", "Mod_Key"),    # macOS Left Cmd  / Windows Left Ctrl
    56: ("Mod_Shift", "Mod_Key"),
    60: ("Mod_Shift", "Mod_Key"),
    58: ("Mod_Alt", "Mod_Key"),        # macOS Left Opt  / Windows Left Alt
    61: ("Mod_Alt", "Mod_Key"),        # macOS Right Opt / Windows Right Alt
    59: ("Mod_SubCtrl", "Mod_Key"),    # macOS Left Ctrl / Windows Win Key
    62: ("Mod_SubCtrl", "Mod_Key"),
}

SHORTCUT_KEY_MAP: dict[int, str] = {
    8: "Primary_C",
    7: "Primary_X",
    9: "Primary_V",
    1: "Primary_S",
    6: "Primary_Z",
    3: "Primary_F",
    0: "Primary_A",
    17: "Primary_T",
    13: "Primary_W",
    15: "Primary_R",
    48: "App_Switch",       # macOS Cmd+Tab / Windows Alt+Tab 공통 매핑
    49: "Launcher_Toggle",  # macOS Cmd+Space / Windows Win+S·PowerToys 공통 매핑
    35: "Primary_P",
    5: "Primary_G",
    31: "Primary_O",
    45: "Primary_N",
    12: "Primary_Q",
}

ALPHA_L_TOP = {12, 13, 14, 15, 17}            # Q W E R T
ALPHA_R_TOP = {16, 32, 34, 31, 35}            # Y U I O P
ALPHA_L_HOME = {0, 1, 2, 3, 5}                # A S D F G
ALPHA_R_HOME = {4, 38, 40, 37}                # H J K L
ALPHA_L_BOT = {6, 7, 8, 9, 11}                # Z X C V B
ALPHA_R_BOT = {45, 46}                        # N M

DIGITS_L = {18, 19, 20, 21, 23}               # 1 2 3 4 5
DIGITS_R = {22, 26, 28, 25, 29}               # 6 7 8 9 0
NUMPAD_DIGITS = {82, 83, 84, 85, 86, 87, 88, 89, 91, 92}

CODE_SYMBOLS = {
    24,  # = / +
    27,  # - / _
    30,  # ] / }
    33,  # [ / {
    39,  # ' / "
    41,  # ; / :
    42,  # \ / |
    50,  # ` / ~
    65, 67, 69, 75, 78, 81,  # Numpad operators
}
PUNCT_KEYS = {43, 44, 47}  # , / .


def normalize_mod_mask_macos(cg_flags: int) -> int:
    """
    macOS CGEventFlags 정수를 맥·윈도우 공통 4비트 `mod_mask`로 변환합니다:
      bit 0 (1): Shift
      bit 1 (2): Primary 단축키 보조키 (macOS Cmd / Windows Ctrl)
      bit 2 (4): Alt / Option
      bit 3 (8): Secondary 제어키 (macOS Ctrl / Windows Win)
    """
    mask = 0
    if cg_flags & 0x00020000:
        mask |= 1
    if cg_flags & 0x00100000:
        mask |= 2
    if cg_flags & 0x00080000:
        mask |= 4
    if cg_flags & 0x00040000:
        mask |= 8
    return mask


def classify_keycode(keycode: int, mod_flags: int, is_secure: int) -> tuple[str, str]:
    """가상 키코드를 맥·윈도우 공통 비식별 토큰(key_token)과 운지 구역(hand_zone)으로 변환합니다."""
    if is_secure:
        return ("SECURE_MASKED", "Masked")

    cmd_on = bool(mod_flags & 0x00100000)
    ctrl_on = bool(mod_flags & 0x00040000)
    opt_on = bool(mod_flags & 0x00080000)
    cmd_or_ctrl = cmd_on or ctrl_on
    shift_on = bool(mod_flags & 0x00020000)

    if cmd_or_ctrl and keycode not in (54, 55, 56, 58, 59, 60, 61, 62):
        if keycode == 6 and shift_on:
            return ("Primary_Shift_Z", "L_bot")
        if keycode == 48 and ctrl_on and not cmd_on:
            return ("Tab_Switch", "L_top")
        if cmd_on and opt_on and keycode in (123, 124):
            return ("Tab_Switch", "Nav_Arrow")
        if cmd_on and not shift_on and keycode == 33:
            return ("Nav_Back", "R_top")
        if cmd_on and not shift_on and keycode == 30:
            return ("Nav_Forward", "R_top")
        if cmd_on and not opt_on and keycode in (123, 124):
            return ("Nav_Back" if keycode == 123 else "Nav_Forward", "Nav_Arrow")
        tok = SHORTCUT_KEY_MAP.get(keycode, "Primary_Other")
        _, zone = SPECIAL_KEY_TOKENS.get(keycode, _base_zone_for_key(keycode))
        return (tok, zone)

    if keycode in SPECIAL_KEY_TOKENS:
        return SPECIAL_KEY_TOKENS[keycode]

    return _base_zone_for_key(keycode)


def _base_zone_for_key(keycode: int) -> tuple[str, str]:
    if keycode in ALPHA_L_TOP:
        return ("ALPHA", "L_top")
    if keycode in ALPHA_R_TOP:
        return ("ALPHA", "R_top")
    if keycode in ALPHA_L_HOME:
        return ("ALPHA", "L_home")
    if keycode in ALPHA_R_HOME:
        return ("ALPHA", "R_home")
    if keycode in ALPHA_L_BOT:
        return ("ALPHA", "L_bot")
    if keycode in ALPHA_R_BOT:
        return ("ALPHA", "R_bot")
    if keycode in DIGITS_L:
        return ("DIGIT", "L_top")
    if keycode in DIGITS_R:
        return ("DIGIT", "R_top")
    if keycode in NUMPAD_DIGITS:
        return ("DIGIT", "Numpad")
    if keycode in CODE_SYMBOLS:
        return ("CODE_SYM", "R_top")
    if keycode in PUNCT_KEYS:
        return ("PUNCT", "R_bot")
    return ("OTHER_KEY", "Other")


# =====================================================================
# Windows Virtual-Key (VK_*, A=65, Enter=13) -> 맥·윈도우 100% 동일 토큰/구역 변환기
# =====================================================================

WIN_SPECIAL_VK_TOKENS: dict[int, tuple[str, str]] = {
    0x0D: ("Enter", "R_home"),          # VK_RETURN (13)
    0x09: ("Tab", "L_top"),             # VK_TAB (9)
    0x20: ("Space", "Thumb"),           # VK_SPACE (32)
    0x08: ("Backspace", "R_top"),       # VK_BACK (8)
    0x2E: ("ForwardDelete", "Nav_Arrow"),  # VK_DELETE (46)
    0x1B: ("Esc", "Func"),              # VK_ESCAPE (27)
    0x14: ("CapsLock", "L_home"),       # VK_CAPITAL (20)
    0x15: ("LangSwitch", "Lang_Key"),   # VK_HANGUL / VK_KANA (21)
    0x19: ("LangSwitch", "Lang_Key"),   # VK_HANJA (25)
    # 방향키 & 탐색키
    0x25: ("Arrow_Left", "Nav_Arrow"),
    0x27: ("Arrow_Right", "Nav_Arrow"),
    0x28: ("Arrow_Down", "Nav_Arrow"),
    0x26: ("Arrow_Up", "Nav_Arrow"),
    0x24: ("Home", "Nav_Arrow"),
    0x23: ("End", "Nav_Arrow"),
    0x21: ("PageUp", "Nav_Arrow"),
    0x22: ("PageDown", "Nav_Arrow"),
    # 보조키 단독 (모두 Mod_Key로 통일하여 Ctrl 위치 편향 제거)
    0x11: ("Mod_Primary", "Mod_Key"),   # VK_CONTROL
    0xA2: ("Mod_Primary", "Mod_Key"),   # VK_LCONTROL
    0xA3: ("Mod_Primary", "Mod_Key"),   # VK_RCONTROL
    0x10: ("Mod_Shift", "Mod_Key"),     # VK_SHIFT
    0xA0: ("Mod_Shift", "Mod_Key"),     # VK_LSHIFT
    0xA1: ("Mod_Shift", "Mod_Key"),     # VK_RSHIFT
    0x12: ("Mod_Alt", "Mod_Key"),       # VK_MENU (Alt)
    0xA4: ("Mod_Alt", "Mod_Key"),       # VK_LMENU
    0xA5: ("Mod_Alt", "Mod_Key"),       # VK_RMENU (한국어 키보드 우측 Alt 폴백 전)
    0x5B: ("Mod_SubCtrl", "Mod_Key"),   # VK_LWIN
    0x5C: ("Mod_SubCtrl", "Mod_Key"),   # VK_RWIN
}
for _fn_i in range(1, 16):
    WIN_SPECIAL_VK_TOKENS[0x70 + _fn_i - 1] = (f"F{_fn_i}", "Func")  # VK_F1(0x70)~VK_F15

WIN_SHORTCUT_VK_MAP: dict[int, str] = {
    ord("C"): "Primary_C",
    ord("X"): "Primary_X",
    ord("V"): "Primary_V",
    ord("S"): "Primary_S",
    ord("Z"): "Primary_Z",
    ord("Y"): "Primary_Shift_Z",  # Windows Ctrl+Y (Redo) -> Primary_Shift_Z 동치 통합
    ord("F"): "Primary_F",
    ord("A"): "Primary_A",
    ord("T"): "Primary_T",
    ord("W"): "Primary_W",
    ord("R"): "Primary_R",
    ord("P"): "Primary_P",
    ord("G"): "Primary_G",
    ord("O"): "Primary_O",
    ord("N"): "Primary_N",
    ord("Q"): "Primary_Q",
}

WIN_ALPHA_L_TOP = {ord(c) for c in "QWERT"}
WIN_ALPHA_R_TOP = {ord(c) for c in "YUIOP"}
WIN_ALPHA_L_HOME = {ord(c) for c in "ASDFG"}
WIN_ALPHA_R_HOME = {ord(c) for c in "HJKL"}
WIN_ALPHA_L_BOT = {ord(c) for c in "ZXCVB"}
WIN_ALPHA_R_BOT = {ord(c) for c in "NM"}
WIN_DIGITS_L = {ord(c) for c in "12345"}
WIN_DIGITS_R = {ord(c) for c in "67890"}
WIN_NUMPAD_DIGITS = set(range(0x60, 0x6A))  # VK_NUMPAD0 ~ VK_NUMPAD9
WIN_CODE_SYMBOLS = {
    0xBB, 0xBD, 0xDB, 0xDD, 0xDC, 0xBA, 0xDE, 0xC0,  # OEM +=, -_, [{, ]}, \|, ;:, '", `~
    0x6A, 0x6B, 0x6D, 0x6E, 0x6F,                    # Numpad * + - . /
}
WIN_PUNCT_KEYS = {0xBC, 0xBE, 0xBF}  # , . /


def normalize_mod_mask_windows(
    shift_down: bool, ctrl_down: bool, alt_down: bool, win_down: bool
) -> int:
    """Windows 보조키 상태를 맥과 100% 동일한 4비트 `mod_mask`(1=Shift, 2=Primary[Ctrl], 4=Alt, 8=Secondary[Win])로 변환합니다."""
    return (
        (1 if shift_down else 0)
        | (2 if ctrl_down else 0)
        | (4 if alt_down else 0)
        | (8 if win_down else 0)
    )


def classify_vk_windows(
    vk_code: int,
    mod_mask: int,
    is_secure: int,
    is_kr_right_alt_hangul: bool = False,
    is_numpad_enter: bool = False,
) -> tuple[str, str]:
    """
    Windows Virtual-Key(VK_*, 예: A=65, Enter=13)를 맥 수집기와 100% 동일한
    OS 중립 `(key_token, hand_zone)` 쌍으로 변환합니다.
      - 노트북 우측 Alt(VK_RMENU=0xA5, ScanCode 0x38+E0)가 한/영 전환으로 쓰일 때 `is_kr_right_alt_hangul=True`를 전달하면 `LangSwitch`로 통일합니다.
    """
    if is_secure:
        return ("SECURE_MASKED", "Masked")
    if is_kr_right_alt_hangul and vk_code in (0x12, 0xA5, 0x15):
        return ("LangSwitch", "Lang_Key")
    if is_numpad_enter and vk_code == 0x0D:
        return ("NumpadEnter", "Numpad")

    shift_on = bool(mod_mask & 1)
    ctrl_on = bool(mod_mask & 2)
    alt_on = bool(mod_mask & 4)
    win_on = bool(mod_mask & 8)

    # Windows 앱 전환(Alt+Tab) / 창 닫기·런처 / 브라우저 뒤로·앞으로(Alt+←/→)
    if alt_on and not ctrl_on:
        if vk_code == 0x09:
            return ("App_Switch", "L_top")
        if vk_code == 0x20:
            return ("Launcher_Toggle", "Thumb")
        if vk_code in (0x25, 0x27):
            return ("Nav_Back" if vk_code == 0x25 else "Nav_Forward", "Nav_Arrow")

    if win_on and vk_code in (ord("S"), ord("Q")):
        return ("Launcher_Toggle", "L_home")

    # Windows Primary(Ctrl) 단축키 -> Primary_* / Tab_Switch 통일
    if ctrl_on and vk_code not in (0x10, 0x11, 0x12, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x5C):
        if (vk_code == ord("Z") and shift_on) or (vk_code == ord("Y") and not shift_on):
            return ("Primary_Shift_Z", "L_bot")
        if vk_code == 0x09 or vk_code in (0x21, 0x22):  # Ctrl+Tab / Ctrl+PgUp/PgDn
            return ("Tab_Switch", "L_top")
        tok = WIN_SHORTCUT_VK_MAP.get(vk_code, "Primary_Other")
        _, zone = WIN_SPECIAL_VK_TOKENS.get(vk_code, _base_zone_for_windows_vk(vk_code))
        return (tok, zone)

    if vk_code in WIN_SPECIAL_VK_TOKENS:
        return WIN_SPECIAL_VK_TOKENS[vk_code]

    return _base_zone_for_windows_vk(vk_code)


def _base_zone_for_windows_vk(vk_code: int) -> tuple[str, str]:
    if vk_code in WIN_ALPHA_L_TOP:
        return ("ALPHA", "L_top")
    if vk_code in WIN_ALPHA_R_TOP:
        return ("ALPHA", "R_top")
    if vk_code in WIN_ALPHA_L_HOME:
        return ("ALPHA", "L_home")
    if vk_code in WIN_ALPHA_R_HOME:
        return ("ALPHA", "R_home")
    if vk_code in WIN_ALPHA_L_BOT:
        return ("ALPHA", "L_bot")
    if vk_code in WIN_ALPHA_R_BOT:
        return ("ALPHA", "R_bot")
    if vk_code in WIN_DIGITS_L:
        return ("DIGIT", "L_top")
    if vk_code in WIN_DIGITS_R:
        return ("DIGIT", "R_top")
    if vk_code in WIN_NUMPAD_DIGITS:
        return ("DIGIT", "Numpad")
    if vk_code in WIN_CODE_SYMBOLS:
        return ("CODE_SYM", "R_top")
    if vk_code in WIN_PUNCT_KEYS:
        return ("PUNCT", "R_bot")
    return ("OTHER_KEY", "Other")


# 창 제목 개인정보 최소화: 영어(반각) 40자 / 한글(전각) 20자 분량만 보존 (공백은 카운트 제외)
TITLE_WIDTH_BUDGET = 40


def _char_display_width(ch: str) -> int:
    """한글·한자·일본어 등 전각(Wide/Fullwidth) 문자는 2, 영어·숫자·기호 등 반각 문자는 1로 계산합니다."""
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def truncate_title_for_privacy(title: str, width_budget: int = TITLE_WIDTH_BUDGET) -> str:
    """
    창 제목을 개인정보 보호를 위해 앞부분만 짧게 남깁니다.
      - 영어/숫자/기호만 있으면 최대 40자, 한글만 있으면 최대 20자 (한글 1자 = 영어 2자 폭)
      - 한영 혼합 시 폭 합계 40 이내까지만 보존
      - 공백(스페이스·탭 등)은 글자 수 카운트에서 제외하되 원문 띄어쓰기는 그대로 유지
      - 줄바꿈 제거, NFC 정규화(macOS 자소분리 한글 대응), `[Masked:...]` 마스킹 태그는 그대로 유지
    """
    if not title:
        return ""
    t = unicodedata.normalize("NFC", str(title)).replace("\n", " ").replace("\r", " ").strip()
    if t.startswith("[Masked:"):
        return t
    out: list[str] = []
    used = 0
    for ch in t:
        if ch.isspace():
            out.append(ch)
            continue
        w = _char_display_width(ch)
        if used + w > width_budget:
            break
        out.append(ch)
        used += w
    return "".join(out).rstrip()


def sanitize_folder_tag(tag_str: str, max_chars: int = 32) -> str:
    cleaned = re.sub(r"[^\w가-힣\-·\[\]]", "_", tag_str.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned[:max_chars] if cleaned else "세션"


def build_safe_session_id(stamp: str, topic_label: str, max_nfd_bytes: int = 180) -> str:
    """
    macOS APFS/HFS+ 파일시스템은 한글을 NFD(초·중·종성 자소 분리, 글자당 6~9바이트)로
    정규화하며 파일/폴더명 최대 길이가 255바이트(NAME_MAX)입니다.
    255바이트를 넘으면 Finder/인덱서가 폴더명 뒷부분을 강제 절단해 FileNotFoundError가
    발생하므로, NFD 기준 안전 길이(180바이트 이하)로 폴더명을 자동 절삭합니다.
    (원본 전체 태그와 설명은 0_session_meta.json에 100% 보존됩니다.)
    """
    base = f"raw_{stamp}_{topic_label}"
    base = re.sub(r"_+", "_", base).strip("_")
    while len(unicodedata.normalize("NFD", base).encode("utf-8")) > max_nfd_bytes and len(base) > 25:
        base = base[:-1].rstrip("_")
    return base


class MultiStreamBatchWriter:
    """
    메모리 큐에 원시 이벤트 행(tuple/list)을 적재했다가 주기적으로 한 번에 디스크에 Append합니다.
    1초 주기 플러시로 강제 종료 시에도 데이터 유실을 최소화하면서 CPU 점유율 ~0.1%를 유지합니다.
    """

    def __init__(self, session_dir: str, flush_interval_sec: float = 1.0):
        self.session_dir = session_dir
        self.raw_root = os.path.dirname(os.path.abspath(session_dir))
        base_name = os.path.basename(session_dir)
        parts = base_name.split("_")
        self.stamp_prefix = "_".join(parts[:3]) if len(parts) >= 3 else base_name[:19]
        os.makedirs(self.session_dir, exist_ok=True)
        self.flush_interval = flush_interval_sec

        self._update_paths(self.session_dir)
        self.headers = {
            "keyboard": KEYBOARD_COLUMNS,
            "mouse": MOUSE_COLUMNS,
            "window": WINDOW_CONTEXT_COLUMNS,
            "telemetry": SYSTEM_TELEMETRY_COLUMNS,
        }
        self.queues: dict[str, deque[list[Any]]] = {
            k: deque() for k in self.paths
        }
        self.counts: dict[str, int] = {k: 0 for k in self.paths}
        self._lock = threading.Lock()
        self._running = False
        self._thread: threading.Thread | None = None

        # 시작 즉시 헤더 파일 생성
        for key, path in self.paths.items():
            with open(path, mode="w", newline="", encoding="utf-8-sig") as f:
                csv.writer(f).writerow(self.headers[key])

    def _update_paths(self, target_dir: str) -> None:
        self.session_dir = target_dir
        self.paths = {
            "keyboard": os.path.join(target_dir, "1_keyboard_events.csv"),
            "mouse": os.path.join(target_dir, "2_mouse_events.csv"),
            "window": os.path.join(target_dir, "3_window_context.csv"),
            "telemetry": os.path.join(target_dir, "4_system_telemetry.csv"),
        }

    def _ensure_session_dir(self) -> None:
        if os.path.isdir(self.session_dir):
            return
        # macOS NFD 정규화나 Finder에서 폴더명이 변경/절단된 경우 동일 타임스탬프 폴더 자동 추적
        if os.path.isdir(self.raw_root) and self.stamp_prefix:
            for entry in os.listdir(self.raw_root):
                if entry.startswith(self.stamp_prefix):
                    candidate = os.path.join(self.raw_root, entry)
                    if os.path.isdir(candidate):
                        self._update_paths(candidate)
                        return
        try:
            os.makedirs(self.session_dir, exist_ok=True)
        except OSError:
            # 경로 길이 등 OS 에러 시 짧은 비상 복구 폴더로 즉시 우회하여 메모리 데이터 100% 보존
            fallback_dir = os.path.join(self.raw_root, f"{self.stamp_prefix}_recovered")
            os.makedirs(fallback_dir, exist_ok=True)
            self._update_paths(fallback_dir)

    def push_keyboard(self, row_vals: list[Any]) -> None:
        self.queues["keyboard"].append(row_vals)

    def push_mouse(self, row_vals: list[Any]) -> None:
        self.queues["mouse"].append(row_vals)

    def push_window(self, row_vals: list[Any]) -> None:
        self.queues["window"].append(row_vals)

    def push_telemetry(self, row_vals: list[Any]) -> None:
        self.queues["telemetry"].append(row_vals)

    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._flush_loop, daemon=True)
        self._thread.start()

    def _flush_loop(self) -> None:
        import time

        while self._running:
            time.sleep(self.flush_interval)
            try:
                self.flush_all()
            except Exception as exc:
                print(f"\n⚠️ [BatchWriter] 임시 플러시 재시도 대기 중: {exc}")

    def flush_all(self) -> None:
        with self._lock:
            self._ensure_session_dir()
            for key, q in self.queues.items():
                if not q:
                    continue
                batch = list(q)
                if not batch:
                    continue
                target_path = self.paths[key]
                need_header = not os.path.exists(target_path)
                with open(target_path, mode="a", newline="", encoding="utf-8-sig") as f:
                    w = csv.writer(f)
                    if need_header:
                        w.writerow(self.headers[key])
                    w.writerows(batch)
                    f.flush()
                # 디스크 기록이 100% 성공한 뒤에만 메모리 큐에서 제거 (데이터 증발 방지)
                for _ in range(len(batch)):
                    q.popleft()
                self.counts[key] += len(batch)

    def stop_and_finalize(self) -> dict[str, int]:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self.flush_all()
        for path in self.paths.values():
            _set_file_readonly(path)
        return dict(self.counts)


def _set_file_readonly(path: str) -> None:
    try:
        if os.path.isfile(path):
            os.chmod(path, 0o444)
    except OSError:
        pass


def _set_file_writable(path: str) -> None:
    try:
        if os.path.isfile(path):
            os.chmod(path, 0o644)
    except OSError:
        pass


def atomic_write_json(
    path: str,
    data: dict[str, Any],
    readonly: bool = False,
    fsync: bool = True,
) -> None:
    """갑작스러운 앱 종료·전원 차단 시에도 JSON 깨짐이 없도록 임시 파일 기록 후 원자적 교체합니다."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp_path = os.path.join(parent, f".{os.path.basename(path)}.tmp")
    _set_file_writable(path)
    _set_file_writable(tmp_path)
    with open(tmp_path, mode="w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        if fsync:
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
    os.replace(tmp_path, path)
    if readonly:
        _set_file_readonly(path)


def save_session_meta_and_index(
    session_dir: str,
    meta_dict: dict[str, Any],
    raw_root_dir: str,
) -> tuple[str, str]:
    meta_path = os.path.join(session_dir, "0_session_meta.json")
    atomic_write_json(meta_path, meta_dict, readonly=True, fsync=True)

    index_path = os.path.join(raw_root_dir, "raw_v2_sessions_index.csv")
    exists = os.path.isfile(index_path) and os.path.getsize(index_path) > 0

    rc = meta_dict.get("row_counts", {})
    index_row = {
        "session_id": meta_dict.get("session_id", ""),
        "날짜": meta_dict.get("date_str", ""),
        "시작_시간": meta_dict.get("start_wall_time", ""),
        "종료_시간": meta_dict.get("end_wall_time", ""),
        "측정_시간(분)": round(meta_dict.get("duration_sec", 0.0) / 60.0, 2),
        "Q1_세션대분류": meta_dict.get("pre_q1_session_intent", ""),
        "Q2_주작업종류": " | ".join(meta_dict.get("pre_q2_task_types", [])),
        "Q3_오프라인도구": " | ".join(meta_dict.get("pre_q3_offline_tools", [])),
        "Q4_시작컨디션": meta_dict.get("pre_q4_pre_condition", ""),
        "Q5_체감집중도": meta_dict.get("post_q5_focus_score", ""),
        "Q6_구간라벨수": len(meta_dict.get("post_q6_labeled_gaps", [])),
        "Q7_막힘정도": meta_dict.get("post_q7_stuck_level", ""),
        "Q8_종료피로도": meta_dict.get("post_q8_post_fatigue", ""),
        "선택메모": meta_dict.get("optional_memo", ""),
        "키보드_행수": rc.get("keyboard", 0),
        "마우스_행수": rc.get("mouse", 0),
        "창컨텍스트_행수": rc.get("window", 0),
        "시스템텔레메트리_행수": rc.get("telemetry", 0),
        "세션_폴더_경로": session_dir,
    }

    _set_file_writable(index_path)
    try:
        with open(index_path, mode="a", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=SESSION_INDEX_COLUMNS)
            if not exists:
                writer.writeheader()
            writer.writerow(index_row)
    finally:
        _set_file_readonly(index_path)

    return meta_path, index_path

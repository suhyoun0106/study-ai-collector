#!/usr/bin/env python3
"""
기존 수집된 macOS v2 세션 폴더(128컬럼) → 맥·윈도우 100% 공통 99컬럼 스키마 무손실 변환 스크립트

변환 규격 (총 99컬럼 = 12 + 20 + 30 + 37):
  1) 1_keyboard_events.csv  (12컬럼): `modifier_flags` → 4비트 `mod_mask`, `Cmd_*` → `Primary_*` 등 OS 중립 토큰 치환
  2) 2_mouse_events.csv     (20컬럼): 맥 전용 4컬럼 제거, `is_continuous_device` → `scroll_unit_type`, `mod_mask` 변환
  3) 3_window_context.csv   (30컬럼): `bundle_id` → `app_id`, `is_elevated_window` 추가, `virtual_desktop_id`·`is_os_launcher_open` 통합, 브라우저 탭 수 등 6개 제거
  4) 4_system_telemetry.csv (37컬럼): 맥 전용·고정상수 20개 제거, `ram_used_pct` 및 `is_notif_toast_visible` 표준화

안전 장치:
  - 이미 99컬럼 스키마인 세션 폴더는 멱등성(Idempotent) 있게 자동 패스합니다.
  - iCloud Drive에서 로컬 블록이 비워진(st_blocks == 0) 폴더는 네트워크 멈춤 방지를 위해 기본 스킵합니다 (`--include-icloud` 지정 시 변환).
  - 읽기 전용(0o444) 잠금 파일을 임시 해제 후 원자적 교체(Atomic Replace)하고 다시 0o444로 잠급니다.
"""

from __future__ import annotations

import argparse
import csv
import os
import stat
import sys

COLLECTOR_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(COLLECTOR_DIR, "..", ".."))
if COLLECTOR_DIR not in sys.path:
    sys.path.insert(0, COLLECTOR_DIR)

from schema_v2 import (
    KEYBOARD_COLUMNS,
    MOUSE_COLUMNS,
    SYSTEM_TELEMETRY_COLUMNS,
    WINDOW_CONTEXT_COLUMNS,
    normalize_mod_mask_macos,
)

DEFAULT_RAW_DIR = os.path.join(PROJECT_ROOT, "data", "raw")

LEGACY_KEY_TOKEN_MAP: dict[str, str] = {
    "Cmd_C": "Primary_C",
    "Cmd_X": "Primary_X",
    "Cmd_V": "Primary_V",
    "Cmd_S": "Primary_S",
    "Cmd_Z": "Primary_Z",
    "Cmd_Shift_Z": "Primary_Shift_Z",
    "Cmd_F": "Primary_F",
    "Cmd_A": "Primary_A",
    "Cmd_T": "Primary_T",
    "Cmd_W": "Primary_W",
    "Cmd_R": "Primary_R",
    "Cmd_P": "Primary_P",
    "Cmd_G": "Primary_G",
    "Cmd_O": "Primary_O",
    "Cmd_N": "Primary_N",
    "Cmd_Q": "Primary_Q",
    "Cmd_Other": "Primary_Other",
    "Cmd_NavArrow": "Primary_Other",
    "Cmd_Tab": "App_Switch",
    "Ctrl_Tab": "Tab_Switch",
    "Cmd_Opt_Arrow": "Tab_Switch",
    "Cmd_LBracket": "Nav_Back",
    "Cmd_RBracket": "Nav_Forward",
    "Cmd_Space": "Launcher_Toggle",
    "Mod_Cmd": "Mod_Primary",
    "Mod_Option": "Mod_Alt",
    "Mod_Ctrl": "Mod_SubCtrl",
    "Mod_Flags": "Mod_Change",
}


def _is_icloud_evicted_file(path: str) -> bool:
    if not os.path.exists(path):
        return False
    try:
        st = os.stat(path)
        return st.st_size > 0 and getattr(st, "st_blocks", 1) == 0
    except OSError:
        return True


def _is_session_icloud_evicted(session_dir: str) -> bool:
    for fname in (
        "0_session_meta.json",
        "1_keyboard_events.csv",
        "2_mouse_events.csv",
        "3_window_context.csv",
        "4_system_telemetry.csv",
    ):
        if _is_icloud_evicted_file(os.path.join(session_dir, fname)):
            return True
    return False


def _convert_mod_str(raw_val: str | None, already_mask: bool) -> str:
    if not raw_val:
        return "0"
    try:
        iv = int(float(raw_val))
    except ValueError:
        return "0"
    if already_mask and 0 <= iv <= 15:
        return str(iv)
    return str(normalize_mod_mask_macos(iv))


def _atomic_rewrite_csv(path: str, out_headers: list[str], out_rows: list[list[str]]) -> None:
    orig_mode = stat.S_IMODE(os.stat(path).st_mode)
    if not (orig_mode & stat.S_IWUSR):
        os.chmod(path, 0o644)

    tmp_path = path + ".migrate99.tmp"
    with open(tmp_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(out_headers)
        writer.writerows(out_rows)

    os.replace(tmp_path, path)
    os.chmod(path, 0o444 if not (orig_mode & stat.S_IWUSR) else orig_mode)


def migrate_keyboard_csv(path: str) -> tuple[bool, int]:
    if not os.path.isfile(path):
        return False, 0
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        headers = list(reader.fieldnames or [])
        rows = list(reader)

    already_mask = "mod_mask" in headers
    needs_token_fix = any((r.get("key_token") or "") in LEGACY_KEY_TOKEN_MAP for r in rows)
    if headers == KEYBOARD_COLUMNS and not needs_token_fix:
        return False, len(rows)

    out_rows: list[list[str]] = []
    for r in rows:
        tok = (r.get("key_token") or "").strip()
        tok = LEGACY_KEY_TOKEN_MAP.get(tok, tok)
        zone = (r.get("hand_zone") or "").strip()
        if tok.startswith("Mod_") and zone == "Thumb":
            zone = "Mod_Key"
        raw_mod = r.get("mod_mask") if already_mask else r.get("modifier_flags")
        out_rows.append(
            [
                r.get("timestamp_ns", ""),
                r.get("epoch_ms", ""),
                r.get("event_type", ""),
                tok,
                zone,
                r.get("is_autorepeat", "0"),
                _convert_mod_str(raw_mod, already_mask),
                r.get("caps_lock_on", "0"),
                r.get("ime_language", ""),
                r.get("keyboard_hw_id", "0"),
                r.get("is_secure_input", "0"),
                r.get("target_pid", "0"),
            ]
        )

    _atomic_rewrite_csv(path, KEYBOARD_COLUMNS, out_rows)
    return True, len(out_rows)


def migrate_mouse_csv(path: str) -> tuple[bool, int]:
    if not os.path.isfile(path):
        return False, 0
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        headers = list(reader.fieldnames or [])
        if headers == MOUSE_COLUMNS:
            row_cnt = sum(1 for _ in reader)
            return False, row_cnt
        rows = list(reader)

    already_mask = "mod_mask" in headers
    out_rows: list[list[str]] = []
    for r in rows:
        raw_mod = r.get("mod_mask") if already_mask else r.get("modifier_flags")
        scroll_unit = r.get("scroll_unit_type", r.get("is_continuous_device", "0"))
        out_rows.append(
            [
                r.get("timestamp_ns", ""),
                r.get("epoch_ms", ""),
                r.get("event_type", ""),
                r.get("cursor_x", "0"),
                r.get("cursor_y", "0"),
                r.get("raw_dx", "0"),
                r.get("raw_dy", "0"),
                r.get("button_number", "-1"),
                r.get("click_state", "0"),
                r.get("event_seq_number", "0"),
                r.get("pressure", "0"),
                r.get("pointer_subtype", "0"),
                scroll_unit or "0",
                r.get("cursor_shape", "Arrow"),
                r.get("window_id_under_cursor", "0"),
                _convert_mod_str(raw_mod, already_mask),
                r.get("scroll_px_dy", "0"),
                r.get("scroll_px_dx", "0"),
                r.get("scroll_line_dy", "0"),
                r.get("scroll_line_dx", "0"),
            ]
        )

    _atomic_rewrite_csv(path, MOUSE_COLUMNS, out_rows)
    return True, len(out_rows)


def migrate_window_csv(path: str) -> tuple[bool, int]:
    if not os.path.isfile(path):
        return False, 0
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        headers = list(reader.fieldnames or [])
        if headers == WINDOW_CONTEXT_COLUMNS:
            row_cnt = sum(1 for _ in reader)
            return False, row_cnt
        rows = list(reader)

    out_rows: list[list[str]] = []
    for r in rows:
        app_id = (r.get("app_id") or r.get("bundle_id") or "").strip().lower()
        v_desk = str(r.get("virtual_desktop_id") or r.get("active_space_id") or "0")
        if "is_os_launcher_open" in r and r.get("is_os_launcher_open") is not None:
            launcher = str(r.get("is_os_launcher_open") or "0")
        else:
            mc = str(r.get("is_mission_control_open") or "0").strip() == "1"
            sp = str(r.get("is_spotlight_open") or "0").strip() == "1"
            launcher = "1" if (mc or sp) else "0"

        out_rows.append(
            [
                r.get("timestamp_ns", ""),
                r.get("epoch_ms", ""),
                r.get("change_trigger", ""),
                r.get("pid", "0"),
                app_id,
                r.get("app_name", ""),
                r.get("active_window_id", "0"),
                r.get("win_x", "0"),
                r.get("win_y", "0"),
                r.get("win_w", "0"),
                r.get("win_h", "0"),
                r.get("is_fullscreen", "0"),
                r.get("is_minimized", "0"),
                r.get("has_modal_sheet", "0"),
                r.get("is_elevated_window", "0"),
                v_desk,
                launcher,
                r.get("sanitized_title", ""),
                r.get("doc_ext", ""),
                r.get("is_doc_edited", "0"),
                r.get("focused_ui_role", ""),
                r.get("focused_ui_subrole", ""),
                r.get("ui_scrollbar_pos_pct", "-1"),
                r.get("selected_text_char_len", "-1"),
                r.get("caret_char_offset", "-1"),
                r.get("url_domain", ""),
                r.get("url_path_depth1", ""),
                r.get("is_incognito", "0"),
                r.get("displays_json", "[]"),
                r.get("onscreen_zstack_json", "[]"),
            ]
        )

    _atomic_rewrite_csv(path, WINDOW_CONTEXT_COLUMNS, out_rows)
    return True, len(out_rows)


def migrate_telemetry_csv(path: str) -> tuple[bool, int]:
    if not os.path.isfile(path):
        return False, 0
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        headers = list(reader.fieldnames or [])
        if headers == SYSTEM_TELEMETRY_COLUMNS:
            row_cnt = sum(1 for _ in reader)
            return False, row_cnt
        rows = list(reader)

    has_ram_pct = "ram_used_pct" in headers
    has_toast = "is_notif_toast_visible" in headers
    out_rows: list[list[str]] = []
    for r in rows:
        if has_ram_pct:
            ram_pct_str = r.get("ram_used_pct", "0.0")
        else:
            lvl_raw = str(r.get("ram_pressure_level") or "0").strip()
            ram_pct_str = "92.0" if lvl_raw == "2" else ("75.0" if lvl_raw == "1" else "55.0")

        if has_toast:
            toast_str = str(r.get("is_notif_toast_visible") or "0")
        else:
            banner = str(r.get("os_notif_banner_app") or "").strip()
            toast_str = "1" if banner and banner not in ("0", "none") else "0"

        out_rows.append(
            [
                r.get("timestamp_ns", ""),
                r.get("epoch_ms", ""),
                r.get("battery_pct", "-1"),
                r.get("is_ac_powered", "1"),
                r.get("power_sleep_event", "active"),
                r.get("sys_cpu_user_pct", "0.0"),
                r.get("sys_cpu_sys_pct", "0.0"),
                r.get("front_app_cpu_pct", "0.0"),
                r.get("front_app_mem_mb", "0.0"),
                r.get("front_app_threads", "0"),
                r.get("terminal_tree_cpu_pct", "0.0"),
                r.get("terminal_fg_proc", "idle"),
                r.get("terminal_child_cnt", "0"),
                r.get("gpu_device_util_pct", "0"),
                r.get("gpu_video_decoder_active", "0"),
                ram_pct_str,
                r.get("swap_used_mb", "0.0"),
                r.get("disk_read_bytes", "0"),
                r.get("disk_write_bytes", "0"),
                r.get("net_rx_bytes", "0"),
                r.get("net_tx_bytes", "0"),
                r.get("is_audio_output_active", "0"),
                r.get("audio_output_route", "Speaker"),
                r.get("audio_device_hash", ""),
                r.get("is_mic_active", "0"),
                r.get("is_screen_locked", "0"),
                r.get("is_display_asleep", "0"),
                r.get("is_screen_sharing", "0"),
                r.get("clipboard_change_seq", "0"),
                toast_str,
                r.get("fs_workspace_event", "none"),
                r.get("active_localhost_ports", ""),
                r.get("running_gui_apps_cnt", "0"),
                r.get("is_docker_vm_running", "0"),
                r.get("location_env_hash", ""),
                r.get("net_mode", "WiFi"),
                r.get("is_vpn_on", "0"),
            ]
        )

    _atomic_rewrite_csv(path, SYSTEM_TELEMETRY_COLUMNS, out_rows)
    return True, len(out_rows)


def migrate_session_dir(session_dir: str) -> tuple[bool, dict[str, int]]:
    c1, n1 = migrate_keyboard_csv(os.path.join(session_dir, "1_keyboard_events.csv"))
    c2, n2 = migrate_mouse_csv(os.path.join(session_dir, "2_mouse_events.csv"))
    c3, n3 = migrate_window_csv(os.path.join(session_dir, "3_window_context.csv"))
    c4, n4 = migrate_telemetry_csv(os.path.join(session_dir, "4_system_telemetry.csv"))
    changed = c1 or c2 or c3 or c4
    return changed, {"kb": n1, "ms": n2, "win": n3, "tel": n4}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="기존 v2 로우데이터(128컬럼)를 맥·윈도우 공통 99컬럼(12+20+30+37) 규격으로 무손실 변환"
    )
    parser.add_argument(
        "--raw-dir",
        default=DEFAULT_RAW_DIR,
        help=f"세션 폴더 루트 경로 (기본값: {DEFAULT_RAW_DIR})",
    )
    parser.add_argument(
        "--include-icloud",
        action="store_true",
        help="iCloud에 비워진(Evicted) 폴더도 강제로 다운로드하여 변환",
    )
    args = parser.parse_args()

    if not os.path.isdir(args.raw_dir):
        print(f"⚠️ 경로를 찾을 수 없습니다: {args.raw_dir}")
        return

    migrated_cnt = 0
    already_cnt = 0
    skipped_icloud = 0

    print("=" * 76)
    print("🔄 [v2 로우데이터 128컬럼 → 맥·윈도우 공통 99컬럼(12+20+30+37) 무손실 변환기]")
    print("=" * 76)

    for name in sorted(os.listdir(args.raw_dir)):
        sdir = os.path.join(args.raw_dir, name)
        if not os.path.isdir(sdir) or not os.path.exists(os.path.join(sdir, "0_session_meta.json")):
            continue
        if not args.include_icloud and _is_session_icloud_evicted(sdir):
            skipped_icloud += 1
            print(f"  ☁️ [iCloud 대기 스킵] {name} (전처리기는 구 128컬럼도 자동 호환 처리함)")
            continue

        changed, counts = migrate_session_dir(sdir)
        if changed:
            migrated_cnt += 1
            print(
                f"  ✅ [99컬럼 변환 완료] {name} "
                f"(KB {counts['kb']:,} · MS {counts['ms']:,} · WIN {counts['win']:,} · TEL {counts['tel']:,})"
            )
        else:
            already_cnt += 1
            print(f"  ⏭️ [이미 99컬럼 규격] {name}")

    print("-" * 76)
    print(
        f"🎉 완료: 신규 변환 {migrated_cnt}개 | 기존 99컬럼 유지 {already_cnt}개 | "
        f"iCloud 미다운로드 스킵 {skipped_icloud}개"
    )


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
공부시간 측정 AI 데이터 수집기 (Study AI Data Collector App v2.1)
macOS (.app / .dmg) & Windows (.exe) 겸용 데스크톱 앱 엔트리포인트

핵심 기능:
  1) 첫 실행 시 동작 방식 안내 · 절대 미수집 항목(안심 고지) · 주의사항(금융 이용 금지, 검색/방문 도메인 안내) ·
     동의 체크박스를 거쳐야만 백그라운드 수집이 시작됩니다.
  2) 실행 중에는 30분 단위 롤링 청크로 백그라운드 상시 수집을 수행하며,
     [🎯 활동 시작 설문] 버튼을 누르면 행동 전 설문이 뜨고 목표 시간 종료 시 행동 후 설문이 자동 팝업됩니다.
  3) [⏸️ 30분 일시정지] 버튼으로 금융 업무나 사생활 작업 시 언제든 기록을 완전 차단할 수 있습니다.
  4) 완료된 청크는 공개키(RSA-OAEP + AES-256-GCM)로 암호화되어 일회성 서명 URL을 통해 구글 클라우드로 전송된 뒤
     로컬 PC에서 자동 삭제됩니다 (앱 내 구글 클라우드 보안키 노출 0%).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any
import uuid

# 로컬 및 PyInstaller 번들(_MEIPASS) 경로 보정
if getattr(sys, "frozen", False):
    BUNDLE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
else:
    BUNDLE_DIR = os.path.dirname(os.path.abspath(__file__))

COLLECTOR_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (COLLECTOR_DIR, BUNDLE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from background_chunk_manager import (
    BackgroundChunkManager,
    IS_MAC,
    check_macos_permissions,
    get_default_app_storage_dir,
    open_macos_permission_settings,
)
from cloud_uploader import EncryptedCloudUploader
from session_survey_ui import (
    open_post_survey_modal,
    open_pre_survey_modal,
    play_completion_alarm,
)


def _font_family() -> str:
    if sys.platform == "win32":
        return "Malgun Gothic"
    if sys.platform == "darwin":
        return "Apple SD Gothic Neo"
    return "Sans"


def _load_bundled_config() -> dict[str, Any]:
    candidates = [
        os.path.join(BUNDLE_DIR, "collector_config.json"),
        os.path.join(COLLECTOR_DIR, "collector_config.json"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
    return {
        "app_version": "2.1.0",
        "broker_upload_url": "",
        "default_participant_code": "coffee12",
        "chunk_minutes": 30,
        "upload_interval_minutes": 30,
        "public_key_der_b64": "",
    }


class StudyCollectorDesktopApp:
    """온보딩 동의 화면 + 상시 백그라운드 대시보드 + 설문 스탬프 + 시스템 트레이 통합 앱."""

    def __init__(self, storage_dir: str | None = None):
        self.storage_dir = storage_dir or get_default_app_storage_dir()
        os.makedirs(self.storage_dir, exist_ok=True)
        self.settings_path = os.path.join(self.storage_dir, "user_settings.json")

        self.app_cfg = _load_bundled_config()
        self.user_cfg = self._load_user_settings()

        self.root = tk.Tk()
        self.root.title("📡 공부시간 측정 AI — 연구 데이터 수집 도우미")
        self.root.resizable(False, False)

        self.font_name = _font_family()
        self._survey_dialog_busy = False
        self._pending_auto_post_survey = False
        self._tray_icon: Any = None
        self._quitting = False
        self._setup_test_finishing = False
        self._setup_upload_status_text = ""
        self._setup_check_vars: dict[str, tk.BooleanVar] = {}

        # 암호화 클라우드 업로더 초기화
        self.uploader = EncryptedCloudUploader(
            storage_dir=self.storage_dir,
            public_key_der_b64=str(self.app_cfg.get("public_key_der_b64") or ""),
            broker_upload_url=str(
                self.user_cfg.get("broker_upload_url")
                or self.app_cfg.get("broker_upload_url")
                or ""
            ),
            participant_code=str(
                self.user_cfg.get("participant_code")
                or self.app_cfg.get("default_participant_code")
                or "coffee12"
            ),
            subject_nickname=str(self.user_cfg.get("subject_nickname") or "참여자"),
            device_id=str(self.user_cfg.get("device_id") or "dev"),
            upload_interval_sec=float(self.app_cfg.get("upload_interval_minutes", 30)) * 60.0,
        )

        # 백그라운드 30분 청크 수집기 초기화
        self.manager = BackgroundChunkManager(
            storage_dir=self.storage_dir,
            subject_nickname=str(self.user_cfg.get("subject_nickname") or "참여자"),
            participant_code=str(
                self.user_cfg.get("participant_code")
                or self.app_cfg.get("default_participant_code")
                or "coffee12"
            ),
            chunk_seconds=float(self.app_cfg.get("chunk_minutes", 30)) * 60.0,
            on_chunk_ready_cb=self._on_chunk_completed,
            on_survey_timer_due_cb=self._on_survey_timer_due_from_bg,
        )
        self.manager.total_collected_sec = float(self.user_cfg.get("accumulated_sec", 0.0))
        self.manager.total_labeled_survey_sec = float(self.user_cfg.get("labeled_survey_sec", 0.0))

        self.container = ttk.Frame(self.root, padding=16)
        self.container.pack(fill="both", expand=True)

        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close_btn)
        self._init_optional_system_tray()

        stage = str(self.user_cfg.get("app_stage") or "onboarding")
        if not self.user_cfg.get("consent_agreed", False):
            self.user_cfg["app_stage"] = "onboarding"
            self._build_onboarding_view(first_run=True)
        elif stage == "collecting":
            self._build_dashboard_view()
            self._start_engines(chunk_tag_prefix="bg", count_toward_total=True)
        elif stage == "waiting_approval":
            self.uploader.start()
            self._build_waiting_approval_view()
        else:
            # 동의 후 연결 테스트 미완료 상태 -> 대기/테스트 안내 화면
            self.user_cfg["app_stage"] = "waiting_approval" if self.user_cfg.get("setup_test_completed") else "onboarding"
            if self.user_cfg["app_stage"] == "waiting_approval":
                self.uploader.start()
                self._build_waiting_approval_view()
            else:
                self._build_onboarding_view(first_run=True)

        self._center_window()
        self.root.after(300, self._mac_main_thread_tick)
        self.root.after(1000, self._ui_tick)

    # -----------------------------------------------------------------
    # 로컬 설정 로드 · 저장
    # -----------------------------------------------------------------

    def _load_user_settings(self) -> dict[str, Any]:
        default_data = {
            "consent_agreed": False,
            "app_stage": "onboarding",  # onboarding -> setup_testing -> waiting_approval -> collecting
            "setup_test_completed": False,
            "setup_test_uploaded": False,
            "subject_nickname": "",
            "participant_code": str(self.app_cfg.get("default_participant_code") or "coffee12"),
            "broker_upload_url": str(self.app_cfg.get("broker_upload_url") or ""),
            "device_id": uuid.uuid4().hex[:8],
            "accumulated_sec": 0.0,
            "labeled_survey_sec": 0.0,
        }
        if os.path.isfile(self.settings_path):
            try:
                with open(self.settings_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                default_data.update(saved)
                # 구버전 설정 파일 호환: 이미 수집 이력이 있으면 collecting 유지
                if "app_stage" not in saved and saved.get("consent_agreed"):
                    if float(saved.get("accumulated_sec") or 0.0) > 0:
                        default_data["app_stage"] = "collecting"
                        default_data["setup_test_completed"] = True
            except Exception:
                pass
        return default_data

    def _save_user_settings(self) -> None:
        self.user_cfg["accumulated_sec"] = round(self.manager.total_collected_sec, 1)
        self.user_cfg["labeled_survey_sec"] = round(self.manager.total_labeled_survey_sec, 1)
        try:
            with open(self.settings_path, "w", encoding="utf-8") as f:
                json.dump(self.user_cfg, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _center_window(self) -> None:
        self.root.update_idletasks()
        w = self.root.winfo_reqwidth()
        h = self.root.winfo_reqheight()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(20, (sw - w) // 2)
        y = max(30, (sh - h) // 4)
        self.root.geometry(f"+{x}+{y}")

    def _clear_container(self) -> None:
        for child in self.container.winfo_children():
            child.destroy()

    # -----------------------------------------------------------------
    # 1) 첫 화면: 동작 안내 · 수집/미수집 투명 공개 · 주의사항 · 동의
    # -----------------------------------------------------------------

    def _build_onboarding_view(self, first_run: bool = True) -> None:
        self._clear_container()
        self.manager.set_survey_ui_open(True)

        ttk.Label(
            self.container,
            text="👋 공부시간 측정 AI 데이터 수집 도우미 안내",
            font=(self.font_name, 16, "bold"),
        ).pack(anchor="w", pady=(0, 4))

        ttk.Label(
            self.container,
            text="키보드·마우스 리듬만으로 집중도를 판별하는 AI 연구용 데이터 수집 앱입니다. 시작 전 아래 내용을 꼭 확인해 주세요.",
            font=(self.font_name, 10),
        ).pack(anchor="w", pady=(0, 10))

        # [A] 앱 동작 방법 카드
        f_how = ttk.LabelFrame(self.container, text="📌 어떻게 사용하면 되나요? (아주 간단해요!)", padding=10)
        f_how.pack(fill="x", pady=4)
        how_lines = (
            "1. [동의 및 5분 연결 테스트 시작]을 누르면 간단한 설문 후 5분간 연결 확인 테스트가 진행됩니다.\n"
            "   (유튜브 보기 → 뉴스 기사 글 복사 → 메모 앱 붙여넣기 3가지를 체크하고 완료!)\n"
            "2. 테스트 완료 즉시 설문지와 5분 테스트 데이터가 암호화되어 연구자 구글 드라이브로 전송되며,\n"
            "   전송 후에는 자동으로 대기 상태(수집 꺼짐)가 됩니다.\n"
            "3. 연구자가 정상 수신을 확인한 뒤 카톡으로 '이제 데이터 수집하시면 됩니다'라고 안내해 드리면,\n"
            "   앱에서 [본 데이터 수집 시작] 버튼을 눌러 평소처럼 공부하며 참여해 주시면 됩니다!"
        )
        ttk.Label(f_how, text=how_lines, justify="left", font=(self.font_name, 10)).pack(anchor="w")

        # [B] 안심 안내 (절대 미수집 항목)
        f_safe = tk.Frame(self.container, bg="#ECFDF5", bd=1, relief="solid", padx=12, pady=10)
        f_safe.pack(fill="x", pady=5)
        tk.Label(
            f_safe,
            text="🔒 안심하세요! 아래 정보는 절대 수집·저장되지 않습니다",
            bg="#ECFDF5",
            fg="#065F46",
            font=(self.font_name, 11, "bold"),
        ).pack(anchor="w")
        safe_txt = (
            "• ❌ 입력한 글자 원문 미수집: 카톡 대화 내용, 문서 본문, 아이디·비밀번호는 저장되지 않고\n"
            "     오직 '키보드 구역(왼손/오른손)과 타건 속도'로만 변환되어 기록됩니다.\n"
            "• ❌ 과거 브라우저 방문기록(History) · 북마크 · 쿠키 · 저장된 비밀번호는 아예 수집하지 않습니다.\n"
            "• ❌ 화면 캡처(스크린샷) · 웹캠 영상 · 마이크 음성 녹음 없음 (소리 재생 ON/OFF만 확인)\n"
            "• ❌ 시크릿창(Incognito/InPrivate) 및 카카오톡·메시지·메일·1Password 창 제목 자동 [Masked] 가림"
        )
        tk.Label(
            f_safe, text=safe_txt, bg="#ECFDF5", fg="#064E3B", justify="left", font=(self.font_name, 10)
        ).pack(anchor="w", pady=(4, 0))

        # [C] 주의사항 (수집 항목 투명 고지 + 금융 주의)
        f_warn = tk.Frame(self.container, bg="#FFFBEB", bd=1, relief="solid", padx=12, pady=10)
        f_warn.pack(fill="x", pady=5)
        tk.Label(
            f_warn,
            text="⚠️ 꼭 확인해 주세요! (전송되는 항목 및 주의사항)",
            bg="#FFFBEB",
            fg="#92400E",
            font=(self.font_name, 11, "bold"),
        ).pack(anchor="w")
        warn_txt = (
            "• 📡 전송되는 데이터: 앱이 켜져 있는 동안의 키보드·마우스 리듬, CPU/메모리 사용률,\n"
            "     현재 활성 프로그램명, 일반 창·브라우저 탭 제목(포털 검색 시 탭 제목에 검색어가 표시될 수 있음)이 전송됩니다.\n"
            "• 🏦 금융 서비스 이용 금지: 인터넷 뱅킹·증권·카드 결제·정부 민원 이용 시에는 반드시 앱의\n"
            "     [⏸️ 수집 일시정지] 버튼을 누르거나 앱을 종료한 뒤 이용해 주세요."
        )
        tk.Label(
            f_warn, text=warn_txt, bg="#FFFBEB", fg="#78350F", justify="left", font=(self.font_name, 10)
        ).pack(anchor="w", pady=(4, 0))

        # [D] macOS 권한 원클릭 안내 (Mac에서만 표시)
        if IS_MAC:
            perms = check_macos_permissions()
            f_perm = ttk.LabelFrame(self.container, text="🍏 macOS 필수 권한 확인 (최초 1회 허용)", padding=8)
            f_perm.pack(fill="x", pady=4)
            p_row = ttk.Frame(f_perm)
            p_row.pack(fill="x")
            im_txt = "🟢 입력 모니터링: 허용됨" if perms["input_monitoring"] else "🟠 입력 모니터링: 허용 필요"
            ax_txt = "🟢 손쉬운 사용: 허용됨" if perms["accessibility"] else "🟠 손쉬운 사용: 허용 필요"
            self._perm_lbl = ttk.Label(p_row, text=f"{im_txt}   |   {ax_txt}", font=(self.font_name, 10, "bold"))
            self._perm_lbl.pack(side="left")
            ttk.Button(
                p_row, text="손쉬운 사용 열기", command=lambda: open_macos_permission_settings("ax")
            ).pack(side="right", padx=3)
            ttk.Button(
                p_row, text="입력 모니터링 열기", command=lambda: open_macos_permission_settings("input")
            ).pack(side="right", padx=3)

        # [E] 참여자 별명 입력 (첫 실행 시 — 참여코드는 내부 기본값 자동 적용)
        if first_run:
            f_prof = ttk.LabelFrame(self.container, text="👤 참여자 구분 정보 입력", padding=10)
            f_prof.pack(fill="x", pady=4)
            row_p = ttk.Frame(f_prof)
            row_p.pack(fill="x")

            ttk.Label(row_p, text="내 이름/별명:").pack(side="left")
            nick_var = tk.StringVar(value=str(self.user_cfg.get("subject_nickname") or ""))
            ttk.Entry(row_p, textvariable=nick_var, width=22).pack(side="left", padx=(8, 0))

            agree_var = tk.BooleanVar(value=False)

            def _refresh_start_btn(*_a: Any) -> None:
                ok = agree_var.get() and bool(nick_var.get().strip())
                btn_go.configure(state="normal" if ok else "disabled")

            nick_var.trace_add("write", _refresh_start_btn)

            chk = ttk.Checkbutton(
                self.container,
                text="위 수집 데이터 항목과 주의사항(금융 서비스 이용 금지 등)을 확인했으며 동의합니다.",
                variable=agree_var,
                command=_refresh_start_btn,
            )
            chk.pack(anchor="w", pady=(8, 8))

            def _on_agree_start() -> None:
                nick = nick_var.get().strip()
                pcode = str(self.app_cfg.get("default_participant_code") or "coffee12")
                self.user_cfg["consent_agreed"] = True
                self.user_cfg["subject_nickname"] = nick
                self.user_cfg["participant_code"] = pcode
                self._save_user_settings()

                self.manager.update_profile(nick, pcode)
                self.uploader.update_endpoints(participant_code=pcode, subject_nickname=nick)
                self._start_setup_connection_test()

            btn_row = ttk.Frame(self.container)
            btn_row.pack(fill="x")
            ttk.Button(btn_row, text="종료", command=self._quit_app_completely).pack(side="right", padx=6)
            btn_go = ttk.Button(
                btn_row,
                text="🧪 동의하고 설문 + 5분 연결 테스트 시작하기",
                command=_on_agree_start,
                state="disabled",
            )
            btn_go.pack(side="right")
        else:
            btn_back = ttk.Button(
                self.container,
                text="⬅️ 이전 화면으로 돌아가기",
                command=self._return_to_dashboard,
            )
            btn_back.pack(anchor="e", pady=(8, 0))

        self._center_window()

    def _return_to_dashboard(self) -> None:
        self.manager.set_survey_ui_open(False)
        stage = str(self.user_cfg.get("app_stage") or "collecting")
        if stage == "waiting_approval":
            self._build_waiting_approval_view()
        elif stage == "setup_testing":
            self._build_setup_test_view()
        else:
            self._build_dashboard_view()
        self._center_window()

    # -----------------------------------------------------------------
    # 1-B) 5분 연결 설정 테스트 화면 & 카톡 승인 대기 화면
    # -----------------------------------------------------------------

    def _start_setup_connection_test(self) -> None:
        """설문조사(5분 기본값) -> 5분 연결 설정 테스트 수집 시작."""
        if self._survey_dialog_busy:
            return
        self._survey_dialog_busy = True
        self.manager.set_survey_ui_open(True)
        try:
            self._restore_from_background()
            pre_ans = open_pre_survey_modal(parent=self.root, default_minutes=5.0)
            if pre_ans.get("cancelled"):
                if self.user_cfg.get("app_stage") == "waiting_approval":
                    self._build_waiting_approval_view()
                else:
                    self._build_onboarding_view(first_run=True)
                return
            # 5분 연결 테스트는 최대 5분으로 고정(사용자가 짧게 잡았으면 그 시간 존중, 무제한이면 5분)
            mins = float(pre_ans.get("minutes") or 5.0)
            if mins <= 0 or mins > 5.0:
                pre_ans["minutes"] = 5.0
        finally:
            self.manager.set_survey_ui_open(False)
            self._survey_dialog_busy = False

        self._setup_test_finishing = False
        self.user_cfg["app_stage"] = "setup_testing"
        self._save_user_settings()

        # 기존 수집이 켜져 있었다면 안전 종료 후 테스트 전용 모드로 시작
        if self.manager.is_running:
            self.manager.stop(ended_by="restart_setup_test", auto_enqueue=False)

        self._start_engines(chunk_tag_prefix="setup_test", count_toward_total=False)
        self.manager.start_survey_hint(pre_ans)
        self._build_setup_test_view()
        self._center_window()

    def _build_setup_test_view(self) -> None:
        self._clear_container()

        # 상단 배너
        banner = tk.Frame(self.container, bg="#EFF6FF", bd=1, relief="solid", padx=14, pady=10)
        banner.pack(fill="x", pady=(0, 10))
        self._lbl_setup_title = tk.Label(
            banner,
            text="🧪 5분 연결 설정 테스트 진행 중 (남은 시간 05:00)",
            bg="#EFF6FF",
            fg="#1E40AF",
            font=(self.font_name, 13, "bold"),
        )
        self._lbl_setup_title.pack(anchor="w")
        tk.Label(
            banner,
            text="아래 3가지를 순서대로 해보고 체크표시를 넣은 뒤 완료 버튼을 누르면 설문지 + 테스트 데이터가 바로 구글 드라이브로 전송됩니다.",
            bg="#EFF6FF",
            fg="#1D4ED8",
            font=(self.font_name, 10),
        ).pack(anchor="w", pady=(2, 0))

        # 실시간 센서 연결 확인 카드
        f_live = ttk.LabelFrame(self.container, text="📡 실시간 데이터 수신 확인 (숫자가 올라가면 연결 정상!)", padding=10)
        f_live.pack(fill="x", pady=4)
        self._lbl_setup_live = ttk.Label(
            f_live,
            text="키보드: 0건  |  마우스: 0건  |  창 전환: 0건  |  현재 앱: 감지 중...",
            font=(self.font_name, 10, "bold"),
            foreground="#065F46",
        )
        self._lbl_setup_live.pack(anchor="w")

        # 연결 설정 3단계 체크표시 카드
        f_chk = ttk.LabelFrame(self.container, text="✅ 연결 설정 체크표시 (3가지 모두 수행 후 체크해 주세요)", padding=12)
        f_chk.pack(fill="x", pady=6)

        checklist_items = [
            ("step1_youtube", "1. 브라우저에서 유튜브 영상 1개 잠깐 재생해보기 (소리 켜고 10초+)"),
            ("step2_news_copy", "2. 뉴스 기사 스크롤해서 읽다가 문장 하나 드래그해 복사하기 (Cmd+C / Ctrl+C)"),
            ("step3_memo_paste", "3. 메모 앱에 기사 붙여넣고 영어, 한글 번갈아 한두 줄 적어보기 (Cmd+V / Ctrl+V)"),
        ]
        self._setup_check_vars = {}

        def _refresh_finish_btn() -> None:
            all_checked = all(v.get() for v in self._setup_check_vars.values())
            self.manager.set_setup_checklist({k: v.get() for k, v in self._setup_check_vars.items()})
            if hasattr(self, "_btn_setup_complete"):
                self._btn_setup_complete.configure(state="normal" if all_checked else "disabled")

        for key, label_txt in checklist_items:
            var = tk.BooleanVar(value=False)
            self._setup_check_vars[key] = var
            ttk.Checkbutton(
                f_chk,
                text=label_txt,
                variable=var,
                command=_refresh_finish_btn,
            ).pack(anchor="w", pady=4)

        ttk.Label(
            f_chk,
            text="💡 3가지를 모두 체크하면 5분이 끝나기 전에도 바로 완료 & 전송할 수 있습니다. (5분 경과 시 자동 완료)",
            foreground="#555555",
            font=(self.font_name, 9),
        ).pack(anchor="w", pady=(6, 0))

        # 하단 버튼 바
        btn_row = ttk.Frame(self.container)
        btn_row.pack(fill="x", pady=(10, 0))

        ttk.Button(
            btn_row,
            text="⚙️ 연결 설정",
            command=self._open_endpoint_settings_dialog,
        ).pack(side="left")

        self._btn_setup_complete = ttk.Button(
            btn_row,
            text="✅ 연결 설정 완료 & 설문/데이터 바로 전송하기",
            command=lambda: self._finish_setup_connection_test(by_timer=False),
            state="disabled",
        )
        self._btn_setup_complete.pack(side="right")

    def _finish_setup_connection_test(self, by_timer: bool = False) -> None:
        """5분 연결 테스트 마감 -> 종료 설문 -> 수집 즉시 정지 -> 구글 드라이브 즉시 전송 -> 승인 대기 화면."""
        if self._setup_test_finishing or self._survey_dialog_busy:
            return
        self._setup_test_finishing = True

        # 체크표시 상태 확정 저장
        checklist_state = {k: v.get() for k, v in self._setup_check_vars.items()}
        self.manager.set_setup_checklist(checklist_state)

        # 종료 설문 팝업 오픈 (5분 연결 테스트 중 설문 양식 + 데이터 묶기)
        if self.manager.has_active_survey_hint():
            payload = self.manager.prepare_post_survey_payload()
            if payload is not None:
                self._survey_dialog_busy = True
                self.manager.set_survey_ui_open(True)
                try:
                    play_completion_alarm(
                        topic="5분 연결 설정 테스트",
                        elapsed_min=float(payload.get("elapsed_min", 0.0)),
                        by_timer=by_timer,
                    )
                    self._restore_from_background()
                    post_ans = open_post_survey_modal(parent=self.root, summary_payload=payload)
                    if post_ans is not None:
                        self.manager.commit_post_survey(
                            post_ans=post_ans,
                            end_mono_ns=int(payload.get("end_mono_ns") or 0),
                            end_epoch_ms=int(payload.get("end_epoch_ms") or 0),
                        )
                    else:
                        self.manager.cancel_active_survey_hint()
                finally:
                    self.manager.set_survey_ui_open(False)
                    self._survey_dialog_busy = False

        # 중요: 테스트 종료 즉시 백그라운드 수집을 완전히 중지 (카톡 안내 전까지 수집 0%)
        finished_dir = self.manager.stop(ended_by="setup_test_complete", auto_enqueue=False)

        self.user_cfg["setup_test_completed"] = True
        self.user_cfg["setup_test_uploaded"] = False
        self.user_cfg["app_stage"] = "waiting_approval"
        self._save_user_settings()

        self._setup_upload_status_text = "🔒 설문지 + 5분 테스트 데이터를 암호화하여 구글 드라이브로 전송 중..."
        self._build_waiting_approval_view()
        self._center_window()

        def _upload_worker() -> None:
            if finished_dir:
                ok, msg = self.uploader.seal_and_upload_immediately(finished_dir)
            else:
                sent = self.uploader.upload_all_pending()
                ok = sent > 0
                msg = self.uploader.last_status_msg

            def _apply_result() -> None:
                self._setup_test_finishing = False
                self.user_cfg["setup_test_uploaded"] = bool(ok)
                self._save_user_settings()
                if ok:
                    self._setup_upload_status_text = f"✅ 전송 완료! ({msg})"
                else:
                    self._setup_upload_status_text = f"⚠️ 전송 대기 중: {msg} (아래 [다시 전송하기]를 눌러주세요)"
                self._refresh_waiting_approval_widgets()

            self.root.after(0, _apply_result)

        threading.Thread(target=_upload_worker, daemon=True).start()

    def _build_waiting_approval_view(self) -> None:
        self._clear_container()

        # 상단 대기 배너 (현재 수집 완전 꺼짐 강조)
        banner = tk.Frame(self.container, bg="#FEF3C7", bd=1, relief="solid", padx=14, pady=12)
        banner.pack(fill="x", pady=(0, 10))
        tk.Label(
            banner,
            text="⏸️ 연결 테스트 완료 — 연구자 카톡 안내 대기 중 (현재 수집 꺼짐)",
            bg="#FEF3C7",
            fg="#92400E",
            font=(self.font_name, 13, "bold"),
        ).pack(anchor="w")
        tk.Label(
            banner,
            text="지금은 데이터 수집이 완전히 중지된 상태입니다. 연구자가 구글 드라이브에서 정상 수신을 확인한 뒤\n카톡으로 '이제 데이터 수집하시면 됩니다'라고 안내해 드릴 때까지 잠시 기다려 주세요!",
            bg="#FEF3C7",
            fg="#78350F",
            justify="left",
            font=(self.font_name, 10),
        ).pack(anchor="w", pady=(4, 0))

        # 전송 상태 카드
        f_up = ttk.LabelFrame(self.container, text="☁️ 5분 연결 테스트 & 설문지 구글 드라이브 전송 상태", padding=10)
        f_up.pack(fill="x", pady=4)
        init_txt = self._setup_upload_status_text or (
            "✅ 설문지 + 5분 연결 테스트 데이터가 구글 드라이브로 전송되었습니다!"
            if self.user_cfg.get("setup_test_uploaded")
            else f"☁️ 전송 상태: {self.uploader.last_status_msg}"
        )
        self._lbl_wait_upload = ttk.Label(f_up, text=init_txt, font=(self.font_name, 10, "bold"))
        self._lbl_wait_upload.pack(anchor="w", pady=(0, 6))

        up_row = ttk.Frame(f_up)
        up_row.pack(fill="x")
        ttk.Button(
            up_row,
            text="☁️ 다시 전송하기",
            command=self._retry_waiting_upload,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            up_row,
            text="🔄 5분 연결 테스트 다시 하기",
            command=self._start_setup_connection_test,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            up_row,
            text="⚙️ 연결 설정",
            command=self._open_endpoint_settings_dialog,
        ).pack(side="left")

        # 카톡 안내 확인 후 본 수집 시작 카드
        f_go = ttk.LabelFrame(self.container, text="📩 카톡 안내를 받으셨나요? (확인 후 본 데이터 수집 시작)", padding=12)
        f_go.pack(fill="x", pady=8)

        approve_var = tk.BooleanVar(value=False)

        def _toggle_main_btn() -> None:
            btn_start_main.configure(state="normal" if approve_var.get() else "disabled")

        ttk.Checkbutton(
            f_go,
            text='연구자에게 카톡으로 "이제 데이터 수집하시면 됩니다" 안내를 받았습니다.',
            variable=approve_var,
            command=_toggle_main_btn,
        ).pack(anchor="w", pady=(0, 10))

        btn_start_main = ttk.Button(
            f_go,
            text="🚀 본 데이터 수집 시작하기 (30분 단위 자동 수집 가동)",
            command=self._on_approve_and_start_main_collection,
            state="disabled",
        )
        btn_start_main.pack(anchor="w")

        # 하단 바
        bot_row = ttk.Frame(self.container)
        bot_row.pack(fill="x", pady=(8, 0))
        ttk.Button(
            bot_row,
            text="📖 수집 항목 & 주의사항 다시 보기",
            command=lambda: self._build_onboarding_view(first_run=False),
        ).pack(side="left")
        ttk.Button(
            bot_row,
            text="🚪 앱 종료 (나중에 다시 켜서 시작 가능)",
            command=self._quit_app_completely,
        ).pack(side="right")

        self._refresh_waiting_approval_widgets()

    def _retry_waiting_upload(self) -> None:
        self._setup_upload_status_text = "☁️ 대기 파일 구글 드라이브 재전송 시도 중..."
        self._refresh_waiting_approval_widgets()

        def _worker() -> None:
            sent = self.uploader.upload_all_pending()
            pend = self.uploader.pending_files_count()

            def _done() -> None:
                if sent > 0 or pend == 0:
                    self.user_cfg["setup_test_uploaded"] = True
                    self._save_user_settings()
                    self._setup_upload_status_text = f"✅ 전송 완료! ({self.uploader.last_status_msg})"
                else:
                    self._setup_upload_status_text = f"⚠️ 아직 대기 파일 {pend}개 남음: {self.uploader.last_status_msg}"
                self._refresh_waiting_approval_widgets()

            self.root.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_waiting_approval_widgets(self) -> None:
        if hasattr(self, "_lbl_wait_upload") and self._lbl_wait_upload.winfo_exists():
            pend = self.uploader.pending_files_count()
            if self._setup_upload_status_text:
                txt = self._setup_upload_status_text
            elif pend == 0 and self.user_cfg.get("setup_test_uploaded"):
                txt = "✅ 설문지 + 5분 연결 테스트 데이터가 구글 드라이브로 정상 전송되었습니다!"
            else:
                txt = f"☁️ 암호화 대기 {pend}개 · 전송 완료 {self.uploader.uploaded_count}개 | {self.uploader.last_status_msg}"
            self._lbl_wait_upload.configure(text=txt)

    def _on_approve_and_start_main_collection(self) -> None:
        self.user_cfg["app_stage"] = "collecting"
        self._save_user_settings()
        self._build_dashboard_view()
        self._center_window()
        self._start_engines(chunk_tag_prefix="bg", count_toward_total=True)

    # -----------------------------------------------------------------
    # 2) 메인 대시보드 화면 (백그라운드 수집 상태 · 설문 스탬프 · 일시정지)
    # -----------------------------------------------------------------

    def _build_dashboard_view(self) -> None:
        self._clear_container()

        # 상단 상태 배너
        self._banner_frame = tk.Frame(self.container, bg="#ECFDF5", bd=1, relief="solid", padx=14, pady=10)
        self._banner_frame.pack(fill="x", pady=(0, 10))

        self._lbl_status_title = tk.Label(
            self._banner_frame,
            text="🟢 백그라운드 데이터 수집 가동 중",
            bg="#ECFDF5",
            fg="#065F46",
            font=(self.font_name, 13, "bold"),
        )
        self._lbl_status_title.pack(anchor="w")

        self._lbl_status_sub = tk.Label(
            self._banner_frame,
            text="창을 최소화해 두셔도 백그라운드에서 계속 안전하게 기록됩니다.",
            bg="#ECFDF5",
            fg="#047857",
            font=(self.font_name, 10),
        )
        self._lbl_status_sub.pack(anchor="w", pady=(2, 0))

        # 내 데이터 수집 시간 (설문 라벨링 인정) 10시간 달성률 카드
        f_prog = ttk.LabelFrame(
            self.container,
            text=f"📊 [{self.user_cfg.get('subject_nickname', '참여자')}]님의 데이터 수집 시간 (목표: 10시간)",
            padding=10,
        )
        f_prog.pack(fill="x", pady=4)
        self._lbl_hours = ttk.Label(
            f_prog, text="데이터 수집 시간: 0.00시간 / 10.0시간 (0.0%)", font=(self.font_name, 11, "bold")
        )
        self._lbl_hours.pack(anchor="w")
        ttk.Label(
            f_prog,
            text="※ 데이터 수집 시작 → 지금 활동 종료(설문)까지 마친 시간만 누적됩니다.",
            foreground="#666666",
            font=(self.font_name, 9),
        ).pack(anchor="w", pady=(2, 0))
        self._prog_bar = ttk.Progressbar(f_prog, orient="horizontal", length=520, mode="determinate", maximum=100.0)
        self._prog_bar.pack(fill="x", pady=(6, 4))
        self._lbl_live_app = ttk.Label(
            f_prog, text="현재 활성 창: 대기 중  |  완료된 설문 힌트: 0회", foreground="#555555"
        )
        self._lbl_live_app.pack(anchor="w")

        # 핵심 액션: 설문 힌트 스탬프 카드
        f_survey = ttk.LabelFrame(
            self.container,
            text="🎯 활동 설문 힌트 찍기 (행동 전 설문 ➔ 타이머 종료 시 행동 후 설문 자동 팝업)",
            padding=12,
        )
        f_survey.pack(fill="x", pady=6)

        self._lbl_survey_state = ttk.Label(
            f_survey,
            text="현재 진행 중인 설문 타이머가 없습니다. 새 활동(공부·과제·인강·딴짓) 시작 시 아래 버튼을 눌러주세요!",
            font=(self.font_name, 10),
        )
        self._lbl_survey_state.pack(anchor="w", pady=(0, 8))

        s_btn_row = ttk.Frame(f_survey)
        s_btn_row.pack(fill="x")

        self._btn_start_survey = ttk.Button(
            s_btn_row,
            text="🎯 데이터 수집 시작",
            command=self._on_click_start_survey,
        )
        self._btn_start_survey.pack(side="left", padx=(0, 8))

        self._btn_finish_survey = ttk.Button(
            s_btn_row,
            text="⏹️ 지금 활동 종료",
            command=self._on_click_finish_survey_early,
            state="disabled",
        )
        self._btn_finish_survey.pack(side="left")

        # 사생활 보호(일시정지) 및 암호화 클라우드 전송 카드
        f_ctrl = ttk.LabelFrame(self.container, text="🛡️ 사생활 일시정지 & 암호화 클라우드 자동 전송", padding=10)
        f_ctrl.pack(fill="x", pady=4)

        c_row1 = ttk.Frame(f_ctrl)
        c_row1.pack(fill="x", pady=(0, 6))
        self._btn_pause = ttk.Button(
            c_row1,
            text="⏸️ 데이터 수집 일시정지",
            command=self._on_toggle_pause,
        )
        self._btn_pause.pack(side="left", padx=(0, 8))

        ttk.Button(
            c_row1,
            text="⚙️ 연결 설정",
            command=self._open_endpoint_settings_dialog,
        ).pack(side="left")

        self._lbl_upload_state = ttk.Label(
            f_ctrl,
            text="클라우드 상태: 암호화 대기 0개 · 전송 완료 0개",
            foreground="#444444",
            font=(self.font_name, 9),
        )
        self._lbl_upload_state.pack(anchor="w")

        # 하단 보조 버튼 바
        bot_row = ttk.Frame(self.container)
        bot_row.pack(fill="x", pady=(10, 0))

        ttk.Button(
            bot_row,
            text="📖 수집 항목 & 주의사항 다시 보기",
            command=lambda: self._build_onboarding_view(first_run=False),
        ).pack(side="left")

        ttk.Button(
            bot_row,
            text="🚪 수집 마치고 앱 완전 종료",
            command=self._confirm_and_quit,
        ).pack(side="right")

        self._refresh_dashboard_widgets()

    # -----------------------------------------------------------------
    # 엔진 구동 · 설문 팝업 · 일시정지 이벤트 처리
    # -----------------------------------------------------------------

    def _start_engines(self, chunk_tag_prefix: str = "bg", count_toward_total: bool = True) -> None:
        self.uploader.start()
        if not self.manager.is_running:
            self.manager.start(
                chunk_tag_prefix=chunk_tag_prefix,
                count_toward_total=count_toward_total,
            )

    def _on_chunk_completed(self, chunk_dir: str) -> None:
        self._save_user_settings()
        self.uploader.seal_and_enqueue_chunk(chunk_dir)

    def _on_survey_timer_due_from_bg(self, _hint: dict[str, Any]) -> None:
        # 백그라운드 스레드 -> 메인 Tkinter 스레드로 안전 전달
        self._pending_auto_post_survey = True

    def _on_click_start_survey(self) -> None:
        if self.user_cfg.get("app_stage") != "collecting":
            self._restore_from_background()
            return
        if self._survey_dialog_busy:
            return
        self._survey_dialog_busy = True
        self.manager.set_survey_ui_open(True)
        try:
            self._restore_from_background()
            pre_ans = open_pre_survey_modal(parent=self.root, default_minutes=30.0)
            if not pre_ans.get("cancelled"):
                self.manager.start_survey_hint(pre_ans)
        finally:
            self.manager.set_survey_ui_open(False)
            self._survey_dialog_busy = False
            self._refresh_dashboard_widgets()

    def _on_click_finish_survey_early(self) -> None:
        self._trigger_post_survey_popup(by_timer=False)

    def _on_click_cancel_survey(self) -> None:
        if messagebox.askyesno("설문 타이머 취소", "현재 진행 중인 활동 설문 타이머를 취소할까요?\n(백그라운드 데이터 수집은 계속 유지됩니다.)"):
            self.manager.cancel_active_survey_hint()
            self._refresh_dashboard_widgets()

    def _trigger_post_survey_popup(self, by_timer: bool = True) -> None:
        if self._survey_dialog_busy or not self.manager.has_active_survey_hint():
            return
        payload = self.manager.prepare_post_survey_payload()
        if payload is None:
            return

        self._survey_dialog_busy = True
        self.manager.set_survey_ui_open(True)
        try:
            play_completion_alarm(
                topic=str(payload.get("topic_label", "활동")),
                elapsed_min=float(payload.get("elapsed_min", 0.0)),
                by_timer=by_timer,
            )
            self._restore_from_background()
            post_ans = open_post_survey_modal(parent=self.root, summary_payload=payload)
            if post_ans is not None:
                self.manager.commit_post_survey(
                    post_ans=post_ans,
                    end_mono_ns=int(payload.get("end_mono_ns") or 0),
                    end_epoch_ms=int(payload.get("end_epoch_ms") or 0),
                )
                self._save_user_settings()
            else:
                # 창을 그냥 닫은 경우에도 Pin 잠금이 영구 잔류하지 않도록 안전 해제
                self.manager.cancel_active_survey_hint()
        finally:
            self.manager.set_survey_ui_open(False)
            self._survey_dialog_busy = False
            self._refresh_dashboard_widgets()

    def _on_toggle_pause(self) -> None:
        if self.user_cfg.get("app_stage") != "collecting":
            self._restore_from_background()
            return
        if self.manager.is_paused:
            self.manager.resume()
        else:
            self.manager.pause(minutes=30.0)
        self._refresh_dashboard_widgets()

    def _open_endpoint_settings_dialog(self) -> None:
        dlg = tk.Toplevel(self.root)
        dlg.title("⚙️ 참여자 및 클라우드 전송 설정")
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(False, False)

        frm = ttk.Frame(dlg, padding=16)
        frm.pack(fill="both", expand=True)

        ttk.Label(frm, text="참여자 이름/별명:").grid(row=0, column=0, sticky="w", pady=4)
        v_nick = tk.StringVar(value=str(self.user_cfg.get("subject_nickname") or ""))
        ttk.Entry(frm, textvariable=v_nick, width=38).grid(row=0, column=1, sticky="ew", padx=6, pady=4)

        ttk.Label(frm, text="참여코드:").grid(row=1, column=0, sticky="w", pady=4)
        v_code = tk.StringVar(value=str(self.user_cfg.get("participant_code") or "STUDY2026"))
        ttk.Entry(frm, textvariable=v_code, width=38).grid(row=1, column=1, sticky="ew", padx=6, pady=4)

        ttk.Label(frm, text="구글 드라이브(Apps Script) / 클라우드 URL:").grid(row=2, column=0, sticky="w", pady=4)
        v_url = tk.StringVar(
            value=str(self.user_cfg.get("broker_upload_url") or self.app_cfg.get("broker_upload_url") or "")
        )
        ttk.Entry(frm, textvariable=v_url, width=38).grid(row=2, column=1, sticky="ew", padx=6, pady=4)

        def _save_cfg() -> None:
            nick = v_nick.get().strip() or "참여자"
            code = v_code.get().strip() or "STUDY2026"
            b_url = v_url.get().strip()
            self.user_cfg["subject_nickname"] = nick
            self.user_cfg["participant_code"] = code
            self.user_cfg["broker_upload_url"] = b_url
            self._save_user_settings()
            self.manager.update_profile(nick, code)
            self.uploader.update_endpoints(
                broker_upload_url=b_url, participant_code=code, subject_nickname=nick
            )
            dlg.destroy()

        b_row = ttk.Frame(frm)
        b_row.grid(row=3, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(b_row, text="취소", command=dlg.destroy).pack(side="right", padx=4)
        ttk.Button(b_row, text="저장", command=_save_cfg).pack(side="right")

    # -----------------------------------------------------------------
    # 주기적 대시보드 갱신 (1초 간격)
    # -----------------------------------------------------------------

    def _mac_main_thread_tick(self) -> None:
        if self._quitting:
            return
        if IS_MAC and self.manager.is_running and not self.manager.is_paused:
            self.manager.refresh_ui_on_main_thread()
        self.root.after(300, self._mac_main_thread_tick)

    def _ui_tick(self) -> None:
        if self._quitting:
            return
        stage = str(self.user_cfg.get("app_stage") or "onboarding")

        if self._pending_auto_post_survey and not self._survey_dialog_busy:
            self._pending_auto_post_survey = False
            if stage == "setup_testing":
                self._finish_setup_connection_test(by_timer=True)
            else:
                self._trigger_post_survey_popup(by_timer=True)

        if stage == "setup_testing":
            self._refresh_setup_test_widgets()
        elif stage == "waiting_approval":
            self._refresh_waiting_approval_widgets()
        elif stage == "collecting" and self.user_cfg.get("consent_agreed", False) and hasattr(self, "_lbl_hours"):
            self._refresh_dashboard_widgets()

        if stage == "collecting" and int(self.manager.total_collected_sec) % 30 == 0:
            self._save_user_settings()

        self.root.after(1000, self._ui_tick)

    def _refresh_setup_test_widgets(self) -> None:
        if hasattr(self, "_lbl_setup_title") and self._lbl_setup_title.winfo_exists():
            h_stat = self.manager.get_active_hint_status()
            if h_stat is not None and h_stat.get("remaining_sec") is not None:
                rm_m, rm_s = divmod(int(h_stat["remaining_sec"]), 60)
                self._lbl_setup_title.configure(
                    text=f"🧪 5분 연결 설정 테스트 진행 중 (남은 시간 {rm_m:02d}:{rm_s:02d})"
                )
        if hasattr(self, "_lbl_setup_live") and self._lbl_setup_live.winfo_exists():
            cnts = self.manager.get_live_row_counts()
            self._lbl_setup_live.configure(
                text=(
                    f"키보드: {cnts['keyboard']:,}건  |  마우스: {cnts['mouse']:,}건  |  "
                    f"창 전환: {cnts['window']:,}건  |  현재 앱: {self.manager.current_front_app}"
                )
            )

    def _refresh_dashboard_widgets(self) -> None:
        if not hasattr(self, "_lbl_hours"):
            return

        # 1) 상단 수집/일시정지 상태 배너
        if self.manager.is_paused:
            rem_s = int(self.manager.pause_remaining_sec())
            mm, ss = divmod(rem_s, 60)
            self._banner_frame.configure(bg="#FEF3C7")
            self._lbl_status_title.configure(
                text=f"⏸️ 수집 일시정지 중 (자동 재개까지 {mm:02d}:{ss:02d})",
                bg="#FEF3C7",
                fg="#92400E",
            )
            self._lbl_status_sub.configure(
                text="모든 키보드·마우스·창 기록이 완전히 중단되었습니다. 금융 업무를 안심하고 이용하세요.",
                bg="#FEF3C7",
                fg="#78350F",
            )
            self._btn_pause.configure(text="▶️ 지금 바로 수집 재개하기")
        else:
            self._banner_frame.configure(bg="#ECFDF5")
            self._lbl_status_title.configure(
                text="🟢 백그라운드 데이터 수집 가동 중",
                bg="#ECFDF5",
                fg="#065F46",
            )
            self._lbl_status_sub.configure(
                text="창을 최소화해 두셔도 백그라운드에서 안전하게 동작하며, 전송 완료된 원본은 자동 삭제됩니다.",
                bg="#ECFDF5",
                fg="#047857",
            )
            self._btn_pause.configure(text="⏸️ 데이터 수집 일시정지")

        # 2) 데이터 수집 시간 (설문 라벨링 인정) 10시간 달성률
        hrs = self.manager.total_labeled_survey_sec / 3600.0
        pct = min(100.0, (hrs / 10.0) * 100.0)
        self._lbl_hours.configure(text=f"데이터 수집 시간: {hrs:.2f}시간 / 10.0시간 ({pct:.1f}%)")
        self._prog_bar["value"] = pct
        self._lbl_live_app.configure(
            text=f"현재 감지 앱: {self.manager.current_front_app}   |   완료된 설문 스탬프: {self.manager.completed_surveys_count}회"
        )

        # 3) 설문 스탬프 타이머 상태
        h_stat = self.manager.get_active_hint_status()
        if h_stat is None:
            self._lbl_survey_state.configure(
                text="현재 진행 중인 활동이 없습니다. 공부·과제·딴짓 시작 시 [🎯 데이터 수집 시작] 버튼을 눌러주세요!"
            )
            self._btn_start_survey.configure(state="normal")
            self._btn_finish_survey.configure(state="disabled")
        else:
            el_m, el_s = divmod(int(h_stat["elapsed_sec"]), 60)
            if h_stat["remaining_sec"] is not None:
                rm_m, rm_s = divmod(int(h_stat["remaining_sec"]), 60)
                t_txt = f"남은 시간 {rm_m:02d}:{rm_s:02d} (경과 {el_m:02d}:{el_s:02d})"
            else:
                t_txt = f"경과 시간 {el_m:02d}:{el_s:02d}"
            self._lbl_survey_state.configure(
                text=f"⏱️ 기록 중인 활동: [{h_stat['topic_label']}] — {t_txt}"
            )
            self._btn_start_survey.configure(state="disabled")
            self._btn_finish_survey.configure(state="normal")

        # 4) 클라우드 업로더 상태
        pend_n = self.uploader.pending_files_count()
        self._lbl_upload_state.configure(
            text=(
                f"☁️ 클라우드 전송: 암호화 대기 {pend_n}개 · 전송 완료 {self.uploader.uploaded_count}개 "
                f"| {self.uploader.last_status_msg}"
            )
        )

    # -----------------------------------------------------------------
    # 시스템 트레이(선택적 pystray) · 백그라운드 숨기기 · 안전 종료
    # -----------------------------------------------------------------

    def _init_optional_system_tray(self) -> None:
        """Windows 환경에 pystray + Pillow가 설치되어 있으면 시스템 트레이 아이콘을 자동 활성화합니다."""
        # macOS에서는 Tkinter가 메인 스레드 AppKit 루프를 점유하므로,
        # pystray를 백그라운드 스레드에서 호출하면 NSStatusItem 메인 스레드 제약으로 크래시(SIGTRAP)가 발생합니다.
        if IS_MAC:
            self._tray_icon = None
            return
        try:
            import pystray  # type: ignore
            from PIL import Image, ImageDraw  # type: ignore

            img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.ellipse((8, 8, 56, 56), fill=(16, 185, 129, 255))
            d.ellipse((22, 22, 42, 42), fill=(255, 255, 255, 255))

            menu = pystray.Menu(
                pystray.MenuItem("📡 대시보드 열기", lambda _i, _m: self.root.after(0, self._restore_from_background), default=True),
                pystray.MenuItem("🎯 데이터 수집 시작", lambda _i, _m: self.root.after(0, self._on_click_start_survey)),
                pystray.MenuItem("⏸️ 데이터 수집 일시정지 / 재개", lambda _i, _m: self.root.after(0, self._on_toggle_pause)),
                pystray.MenuItem("🚪 수집 마치고 종료", lambda _i, _m: self.root.after(0, self._confirm_and_quit)),
            )
            self._tray_icon = pystray.Icon("StudyAILogger", img, "공부시간 AI 수집기", menu)
            threading.Thread(target=self._tray_icon.run, daemon=True).start()
        except Exception:
            self._tray_icon = None

    def _hide_to_background(self) -> None:
        if self._tray_icon is not None:
            self.root.withdraw()
        else:
            self.root.iconify()

    def _restore_from_background(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _on_window_close_btn(self) -> None:
        stage = str(self.user_cfg.get("app_stage") or "onboarding")
        if not self.user_cfg.get("consent_agreed", False) or stage in ("onboarding", "waiting_approval"):
            self._quit_app_completely()
            return
        # 수집/테스트 도중 실수로 X 버튼을 눌러 기록이 끊기는 것을 막기 위해 백그라운드 숨김 처리
        self._hide_to_background()

    def _confirm_and_quit(self) -> None:
        self._restore_from_background()
        if messagebox.askyesno(
            "수집 종료 확인",
            "데이터 수집을 마치고 앱을 완전히 종료할까요?\n(현재까지 기록된 데이터는 암호화 저장 후 안전하게 전송됩니다.)",
        ):
            self._quit_app_completely()

    def _quit_app_completely(self) -> None:
        self._quitting = True
        self._save_user_settings()
        try:
            self.manager.stop()
        except Exception:
            pass
        try:
            self.uploader.stop(flush_upload=True)
        except Exception:
            pass
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    parser = argparse.ArgumentParser(description="공부시간 측정 AI — 크로스플랫폼 데스크톱 데이터 수집 앱")
    parser.add_argument(
        "--storage-dir",
        type=str,
        default=None,
        help="데이터 임시 청크 및 설정 저장 폴더 (생략 시 OS 표준 AppData 경로)",
    )
    args = parser.parse_args()
    app = StudyCollectorDesktopApp(storage_dir=args.storage_dir)
    app.run()


if __name__ == "__main__":
    main()

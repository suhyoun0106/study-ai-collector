#!/usr/bin/env python3
"""
공부시간 측정 AI 데이터 수집기 (Study AI Data Collector App v2.2)
macOS (.app / .dmg) & Windows (.exe) 겸용 데스크톱 앱 엔트리포인트

핵심 동작 (개편 완료):
  1) 상시 백그라운드 수집 및 클라우드 자동 전송을 완전히 제거했습니다.
  2) 데이터 수집은 오직 사용자가 [🎯 데이터 수집 시작]을 눌러 행동 전 설문을 마친 직후부터
     [⏹️ 지금 활동 종료]를 눌러 행동 완료 설문을 저장할 때까지만 동작합니다 (대기 중 수집 0%).
  3) 수집 중 20분마다 과거 20분간의 집중도를 묻는 1클릭 미니 팝업이 뜨며,
     종료 시 행동 완료 설문지에 내가 20분마다 선택했던 내역이 쭉 표시되어 자유롭게 수정 후 저장할 수 있습니다.
  4) 모든 데이터는 참여자 PC의 안전한 OS 표준 로컬 데이터 경로(`sessions/`)에 1초 주기로 즉시 저장되며,
     실수로 앱을 강제 종료하거나 배터리가 방전되어도 유실 없이 다음 실행 시 자동 복구됩니다.
  5) [📂 데이터 관련] 섹션의 [🔍 수집된 데이터 확인하기]에서 원본 CSV 확인 및 세션/시간대별 삭제가 가능하고,
     [☁️ 지금까지 모은 데이터 클라우드로 전송하기]를 직접 눌렀을 때만 암호화 전송됩니다 (전송 후에도 로컬 원본 보존).
"""

from __future__ import annotations

import argparse
from collections import deque
import json
import os
import subprocess
import sys
import threading
import time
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
    open_20m_focus_checkin_modal,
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


def _hand_cursor() -> str:
    return "pointinghand" if sys.platform == "darwin" else "hand2"


def _open_folder_in_os(folder_path: str) -> None:
    os.makedirs(folder_path, exist_ok=True)
    if IS_MAC:
        subprocess.Popen(["/usr/bin/open", folder_path])
    elif sys.platform == "win32":
        os.startfile(folder_path)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", folder_path])


Q1_ROLE_SHORT_TAGS: dict[str, str] = {
    "컴퓨터 · SW · AI · 데이터 계열": "컴퓨터·SW·AI",
    "공학 · 자연과학": "공학·자연과학",
    "상경 · 경영 · 경제 · 금융 계열": "상경·경영·금융",
    "인문 · 사회 · 어문 · 법학 계열": "인문·사회·법학",
    "디자인 · 영상 · 예체능 계열": "디자인·영상·예체능",
    "수험 · 고시 · 자격증 준비": "수험·고시·자격증",
    "일반 사무 · 기획 · 마케팅 · 운영": "일반사무·기획",
}


def _format_role_tag(q1_role: str) -> str:
    txt = str(q1_role or "").strip()
    if not txt:
        return ""
    if txt in Q1_ROLE_SHORT_TAGS:
        return Q1_ROLE_SHORT_TAGS[txt]
    if txt.startswith("직접입력:"):
        txt = txt[len("직접입력:") :].strip()
    txt = txt.replace(" · ", "·").replace("· ", "·").replace(" ·", "·")
    txt = txt.replace(" 계열", "").strip()
    return txt


def _extract_raw_name(nick: str) -> str:
    txt = str(nick or "").strip()
    if not txt:
        return ""
    if "_[" in txt and txt.endswith("]"):
        inner = txt.rsplit("_[", 1)[1][:-1].strip()
        if inner:
            return inner
    if txt.startswith("[") and txt.endswith("]"):
        inner = txt[1:-1].strip()
        if inner:
            return inner
    return txt


def _compose_subject_nickname(raw_name: str, q1_role: str) -> str:
    clean_name = _extract_raw_name(raw_name)
    role_tag = _format_role_tag(q1_role)
    if role_tag and clean_name:
        return f"{role_tag}_[{clean_name}]"
    return clean_name or str(raw_name or "").strip()


INITIAL_PROFILE_10_QUESTIONS: list[dict[str, Any]] = [
    {
        "key": "q1_role",
        "title": "1. 현재 주로 해당하는 직업 · 전공 계열은?",
        "multi": False,
        "options": [
            "컴퓨터 · SW · AI · 데이터 계열",
            "공학 · 자연과학",
            "상경 · 경영 · 경제 · 금융 계열",
            "인문 · 사회 · 어문 · 법학 계열",
            "디자인 · 영상 · 예체능 계열",
            "수험 · 고시 · 자격증 준비",
            "일반 사무 · 기획 · 마케팅 · 운영",
        ],
        "placeholder": "직접 입력 (예: 의약학, 법학전문대학원 등)",
    },
    {
        "key": "q2_main_tasks",
        "title": "2. 노트북/PC로 주로 하는 공부 · 작업은 무엇인가요?",
        "multi": True,
        "options": [
            "레포트 · 기획서 · 블로그 등 긴 글 초고 작성 (C1)",
            "논문 · 수식 · 논리 다듬기 및 퇴고 (C2)",
            "PPT · 키노트 · 캔바 등 발표/시각자료 제작 (C3)",
            "ChatGPT · Claude · Cursor 등 AI와 협업 · 질문 (C4)",
            "구글링 · 논문/PDF/기술문서 탐색 및 정독 (C6)",
            "온라인 강의 · 유튜브 강의 시청 (C7)",
            "IDE에서 코드 직접 타이핑 작성 (X1)",
            "기존 코드 수정 · 복붙 · 여러 파일 오가며 조립 (X2)",
            "코드 실행 · 에러 디버깅 · 테스트 검증 (X3)",
            "남의 코드나 PR · 긴 소스코드 읽기/리뷰 (X4)",
            "노션 · 캘린더 · 폴더 정리 및 AI/빌드 대기 (R1·R2)",
            "엑셀 · 통계 · 데이터 분석 작업",
            "디자인(Figma/포토샵) · 영상 편집 작업",
        ],
        "placeholder": "직접 입력 (예: CAD 설계, 번역, 음악 작업 등)",
    },
    {
        "key": "q3_main_apps",
        "title": "3. 공부 · 작업할 때 가장 자주 켜두는 프로그램은?",
        "multi": True,
        "options": [
            "VSCode / Cursor / Antigravity / PyCharm 등 개발 툴",
            "Notion / Obsidian / Tot 등 메모 · 노트 앱",
            "Word / 한글(HWP) / Google Docs",
            "PowerPoint / Keynote / Canva / Figma",
            "Excel / SPSS / R / Jupyter 등 데이터 · 수치 툴",
            "PDF 뷰어 / Zotero / 굿노트 등 문서 읽기 앱",
            "Chrome / Safari 등 웹 브라우저 (자료검색 · 인강 · 웹AI)",
            "Slack / Teams / Discord / 카카오톡 (팀플 · 업무 소통용)",
        ],
        "placeholder": "직접 입력 (자주 쓰는 전공 · 업무 프로그램)",
    },
    {
        "key": "q4_stuck_style",
        "title": "4. 글쓰기 · 코딩하다가 막히거나 깊이 고민될 때, 평소 어떤 행동을 하나요?",
        "multi": True,
        "options": [
            "키보드에서 손을 떼고 화면만 보며 잠깐 생각하다 바로 다시 친다",
            "생각하면서 마우스를 이리저리 움직이거나 빈 여백을 클릭 · 드래그한다",
            "종이 노트나 아이패드에 잠깐 손으로 적고 다시 PC로 돌아온다",
            "오래 고민하기보다 바로 검색하거나 AI에게 물어보며 풀어간다",
            "머리가 안 돌아가면 잠깐 스마트폰을 보거나 멍때리다 돌아온다",
        ],
        "placeholder": "직접 입력 (막혔을 때 나만의 습관)",
    },
    {
        "key": "q5_reading_style",
        "title": "5. PDF · 전공서 · 긴 웹 글을 집중해서 읽을 때, 평소 마우스 · 스크롤 습관은?",
        "multi": True,
        "options": [
            "읽는 줄을 마우스로 따라가거나 글자를 드래그(블록 지정)하며 읽는다",
            "마우스는 거의 안 움직이고 스크롤만 천천히 위아래로 오르내리며 읽는다",
            "스크롤을 빠르게 쭉쭉 내리며 필요한 핵심 부분만 훑어본다",
            "읽으면서 옆 창(노션 · 메모장 등)에 바로 요약하거나 복붙하며 읽는다",
        ],
        "placeholder": "직접 입력 (긴 글을 읽을 때 나만의 습관)",
    },
    {
        "key": "q6_prep_habits",
        "title": "6. 본격적인 공부 · 작업 전이나 중간에 자주 하는 정리 · 환경 세팅은?",
        "multi": True,
        "options": [
            "노션 페이지 구조 정리 · 아이콘/커버 꾸미기 · 표 만들기",
            "캘린더 · 투두리스트(할 일 목록) 일정 정리",
            "바탕화면 · 다운로드 폴더 · 파일 이름 정리",
            "창 배치 맞추기 · 필요한 탭/프로그램 띄우기 · 환경 설정",
            "특별한 준비 · 정리 없이 바로 본 작업부터 시작하는 편이다",
        ],
        "placeholder": "직접 입력 (자주 하는 정리 · 세팅 습관)",
    },
    {
        "key": "q7_distractions",
        "title": "7. PC 앞에서 집중이 풀렸을 때 주로 하는 딴짓은?",
        "multi": True,
        "options": [
            "공부 창 켜두고 스마트폰 보기 · 그냥 멍때리기",
            "유튜브 일반 영상 · 넷플릭스 · OTT 시청",
            "유튜브 쇼츠 · 인스타 릴스 · 틱톡",
            "카카오톡 · 디스코드 등 메신저 수다",
            "커뮤니티 · 뉴스 · 나무위키 · 쇼핑몰 구경",
            "인스타그램 · X(트위터) · 스레드 피드 보기",
            "웹툰 보기",
            "(보조 체크) 단, 카카오톡/디스코드를 팀플 · 업무 연락용으로도 자주 쓴다",
        ],
        "placeholder": "직접 입력 (그 외 자주 하는 딴짓)",
    },
    {
        "key": "q8_audio",
        "title": "8. 공부 · 작업할 때 오디오나 배경음악(노동요) 습관은?",
        "multi": False,
        "options": [
            "대부분 무음(소리 끄고)으로 작업한다",
            "음악 전용 앱(스포티파이 · 애플뮤직 · 멜론 등)으로 BGM을 켠다",
            "일반 유튜브 플레이리스트 · 노동요 영상을 백그라운드에 켜두고 작업한다",
            "인강 · 강의 영상 소리를 틀어두는 시간이 가장 많다",
        ],
        "placeholder": "직접 입력 (평소 오디오 · 소리 습관)",
    },
    {
        "key": "q9_input_devices",
        "title": "9. 주로 사용하는 키보드와 마우스(포인터) 장비는?",
        "multi": True,
        "options": [
            "[키보드] 노트북 내장 키보드",
            "[키보드] 외장 기계식 · 무접점 키보드",
            "[키보드] 외장 일반 키보드 (매직키보드 · 펜타그래프 · 멤브레인)",
            "[마우스] 노트북 트랙패드 위주",
            "[마우스] 외장 휠 마우스 위주",
            "[마우스] 펜 · 태블릿(와콤/아이패드) 병행",
        ],
        "placeholder": "직접 입력 (예: 트랙볼, 버티컬 마우스 등)",
    },
    {
        "key": "q10_monitor_notes",
        "title": "10. 평소 화면(모니터) 구성과 종이 · 태블릿 필기 병행 정도는?",
        "multi": True,
        "options": [
            "[화면] 노트북 / 단일 모니터 1대만 사용",
            "[화면] 듀얼 모니터 이상 사용",
            "[화면] 아이패드 · 태블릿을 보조 모니터(Sidecar 등)로 연결",
            "[필기] 거의 100% PC 안에서만 해결 (종이 · 패드 필기 안 함)",
            "[필기] 종이 노트나 아이패드에 짧은 수식 · 메모를 가끔 병행",
            "[필기] 종이 전공서 · 프린트를 옆에 펴두고 PC와 번갈아 작업",
        ],
        "placeholder": "직접 입력 (예: 트리플 모니터, 전자잉크 태블릿 병행 등)",
    },
]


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
        "app_version": "2.2.0",
        "broker_upload_url": "",
        "default_participant_code": "coffee12",
        "public_key_der_b64": "",
    }


class StudyCollectorDesktopApp:
    """온보딩 동의 화면 + 온디맨드 세션 수집 대시보드 + 20분 집중도 팝업 + 로컬 데이터 관리/수동 전송 앱."""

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
        self._manual_upload_busy = False
        self._pending_auto_post_survey = False
        self._pending_20m_slots: deque[dict[str, Any]] = deque()
        self._tray_icon: Any = None
        self._quitting = False
        self._setup_test_finishing = False
        self._setup_test_start_mono: float | None = None
        self._setup_test_duration_sec = 300.0
        self._setup_upload_status_text = ""
        self._setup_check_vars: dict[str, tk.BooleanVar] = {}
        self._last_setup_test_dir: str | None = None

        # 수동 전용 암호화 클라우드 업로더 초기화 (백그라운드 자동 전송 스레드 없음)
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
        )

        # 온디맨드 세션 수집 매니저 초기화 (대기 상태에서는 수집 완전 OFF)
        self.manager = BackgroundChunkManager(
            storage_dir=self.storage_dir,
            subject_nickname=str(self.user_cfg.get("subject_nickname") or "참여자"),
            participant_code=str(
                self.user_cfg.get("participant_code")
                or self.app_cfg.get("default_participant_code")
                or "coffee12"
            ),
            on_survey_timer_due_cb=self._on_survey_timer_due_from_bg,
            on_focus_checkin_20m_due_cb=self._on_20m_checkin_due_from_bg,
        )
        self.manager.total_collected_sec = float(self.user_cfg.get("accumulated_sec", 0.0))
        self.manager.total_labeled_survey_sec = float(self.user_cfg.get("labeled_survey_sec", 0.0))
        self.manager.set_initial_profile_10q(dict(self.user_cfg.get("initial_profile_10q") or {}))

        self.container = ttk.Frame(self.root, padding=16)
        self.container.pack(fill="both", expand=True)

        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close_btn)
        self._init_optional_system_tray()

        stage = str(self.user_cfg.get("app_stage") or "onboarding")
        if not self.user_cfg.get("consent_agreed", False):
            self.user_cfg["app_stage"] = "onboarding"
            self._build_onboarding_view(first_run=True)
        elif stage == "collecting":
            # 중요: 앱을 켜도 백그라운드 자동 수집을 시작하지 않음 ([데이터 수집 시작] 클릭 시에만 가동)
            self._build_dashboard_view()
        elif stage == "waiting_approval":
            self._build_waiting_approval_view()
        elif stage == "profile_10q":
            self._build_initial_10q_view()
        else:
            if self.user_cfg.get("setup_test_completed"):
                self.user_cfg["app_stage"] = "waiting_approval"
                self._build_waiting_approval_view()
            elif not self.user_cfg.get("initial_profile_10q"):
                self.user_cfg["app_stage"] = "profile_10q"
                self._build_initial_10q_view()
            else:
                self._build_onboarding_view(first_run=True)

        self._center_window()
        self.root.after(300, self._mac_main_thread_tick)
        self.root.after(1000, self._ui_tick)

        if self.manager.recovered_count_on_boot > 0:
            self.root.after(
                400,
                lambda: messagebox.showinfo(
                    "이전 수집 데이터 자동 복구 완료",
                    f"이전에 앱이 비정상 종료되기 직전까지 기록된 수집 세션 {self.manager.recovered_count_on_boot}건이\n"
                    "유실 없이 안전하게 자동 복구되었습니다.\n\n"
                    "[🔍 수집된 데이터 확인하기]에서 바로 확인하실 수 있습니다.",
                    parent=self.root,
                ),
            )

    # -----------------------------------------------------------------
    # 로컬 설정 로드 · 저장
    # -----------------------------------------------------------------

    def _load_user_settings(self) -> dict[str, Any]:
        default_data = {
            "consent_agreed": False,
            "app_stage": "onboarding",
            "initial_profile_10q": {},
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
        try:
            self.root.unbind_all("<MouseWheel>")
            self.root.unbind_all("<Button-4>")
            self.root.unbind_all("<Button-5>")
        except Exception:
            pass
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
        f_how = ttk.LabelFrame(self.container, text="📌 어떻게 동작하나요?", padding=10)
        f_how.pack(fill="x", pady=4)
        how_lines = (
            "1. 평소 대기 상태에서는 어떤 데이터도 수집되지 않습니다 (상시 백그라운드 수집 없음).\n"
            "2. [🎯 데이터 수집 시작]을 눌러 시작 설문을 마친 직후부터 [⏹️ 지금 활동 종료]까지만 기록되며,\n"
            "   진행 중 20분마다 지난 20분의 집중도를 묻는 팝업이 뜨고 종료 설문에서 한꺼번에 확인·수정할 수 있습니다.\n"
            "3. 기록된 데이터는 내 컴퓨터의 안전한 폴더에 실시간 저장되며, [🔍 수집된 데이터 확인하기]에서\n"
            "   직접 확인·부분 삭제한 뒤 [☁️ 지금까지 모은 데이터 클라우드로 전송하기]를 눌렀을 때만 전송됩니다."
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

        # [C] 주의사항
        f_warn = tk.Frame(self.container, bg="#FFFBEB", bd=1, relief="solid", padx=12, pady=10)
        f_warn.pack(fill="x", pady=5)
        tk.Label(
            f_warn,
            text="⚠️ 꼭 확인해 주세요! (수집 항목 및 금융 이용 안내)",
            bg="#FFFBEB",
            fg="#92400E",
            font=(self.font_name, 11, "bold"),
        ).pack(anchor="w")
        warn_txt = (
            "• 📡 수집 항목: [데이터 수집 시작 ~ 활동 종료] 구간 동안의 키보드·마우스 리듬, CPU/메모리 사용률,\n"
            "     현재 활성 프로그램명, 일반 창·브라우저 탭 제목이 로컬에 먼저 저장됩니다.\n"
            "• 🏦 민감 작업 보호: 인터넷 뱅킹·결제 등 민감 작업 시에는 [⏸️ 수집 일시정지]를 누르거나,\n"
            "     종료 후 [🔍 수집된 데이터 확인하기]에서 해당 시간대를 직접 삭제한 뒤 전송해 주세요."
        )
        tk.Label(
            f_warn, text=warn_txt, bg="#FFFBEB", fg="#78350F", justify="left", font=(self.font_name, 10)
        ).pack(anchor="w", pady=(4, 0))

        # [D] macOS 권한 원클릭 안내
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

        # [E] 참여자 별명 입력
        if first_run:
            f_prof = ttk.LabelFrame(self.container, text="👤 참여자 구분 정보 입력", padding=10)
            f_prof.pack(fill="x", pady=4)
            row_p = ttk.Frame(f_prof)
            row_p.pack(fill="x")

            ttk.Label(row_p, text="내 아이디/이름:").pack(side="left")
            nick_var = tk.StringVar(value=str(self.user_cfg.get("subject_nickname") or ""))
            ttk.Entry(row_p, textvariable=nick_var, width=30).pack(side="left", padx=(8, 0))
            ttk.Label(
                f_prof,
                text="※ 질문 1의 답변_[이름] 형식으로 자동 저장됩니다. 이름만 입력해도 됩니다. (예: 컴퓨터·SW·AI_[한수현])",
                font=(self.font_name, 9),
                foreground="#475569",
            ).pack(anchor="w", pady=(6, 0))

            agree_var = tk.BooleanVar(value=False)

            def _refresh_start_btn(*_a: Any) -> None:
                ok = agree_var.get() and bool(nick_var.get().strip())
                btn_go.configure(state="normal" if ok else "disabled")

            nick_var.trace_add("write", _refresh_start_btn)

            chk = ttk.Checkbutton(
                self.container,
                text="위 수집 데이터 항목과 주의사항을 확인했으며 동의합니다.",
                variable=agree_var,
                command=_refresh_start_btn,
            )
            chk.pack(anchor="w", pady=(8, 8))

            def _on_agree_start() -> None:
                raw_input = nick_var.get().strip()
                raw_name = _extract_raw_name(raw_input)
                prev_q1 = str((self.user_cfg.get("initial_profile_10q") or {}).get("q1_role") or "")
                nick = _compose_subject_nickname(raw_name, prev_q1) if prev_q1 else raw_input
                pcode = str(self.app_cfg.get("default_participant_code") or "coffee12")
                self.user_cfg["consent_agreed"] = True
                self.user_cfg["subject_raw_name"] = raw_name
                self.user_cfg["subject_nickname"] = nick
                self.user_cfg["participant_code"] = pcode
                self.user_cfg["app_stage"] = "profile_10q"
                self._save_user_settings()

                self.manager.update_profile(nick, pcode)
                self.uploader.update_endpoints(participant_code=pcode, subject_nickname=nick)
                self._build_initial_10q_view()

            btn_row = ttk.Frame(self.container)
            btn_row.pack(fill="x")
            ttk.Button(btn_row, text="종료", command=self._quit_app_completely).pack(side="right", padx=6)
            btn_go = ttk.Button(
                btn_row,
                text="📋 동의하고 최초 10문항 설문 시작하기",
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
    # 1-A) 최초 10문항 객관식 설문 화면
    # -----------------------------------------------------------------

    def _build_initial_10q_view(self, return_to: str = "setup_test") -> None:
        self._clear_container()
        self.manager.set_survey_ui_open(True)

        hand_cursor = _hand_cursor()

        ttk.Label(
            self.container,
            text="📋 최초 10문항 내 입력·작업 스타일 설문 (약 1~2분 소요)",
            font=(self.font_name, 15, "bold"),
        ).pack(anchor="w", pady=(0, 4))

        sub_txt = (
            "AI 라벨링 및 22개 활동 판별 정확도를 높이기 위한 기초 프로필입니다. "
            "각 문항의 마지막 [직접 입력] 칸에 입력하면 위 선택 버튼은 자동으로 해제됩니다."
        )
        ttk.Label(
            self.container,
            text=sub_txt,
            font=(self.font_name, 10),
            wraplength=760,
        ).pack(anchor="w", pady=(0, 8))

        scroll_outer = tk.Frame(self.container, bg="#F1F5F9", bd=1, relief="solid")
        scroll_outer.pack(fill="both", expand=True, pady=(0, 8))

        canvas = tk.Canvas(
            scroll_outer,
            bg="#F1F5F9",
            highlightthickness=0,
            width=760,
            height=500,
            yscrollincrement=2,
        )
        vsb = ttk.Scrollbar(scroll_outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)

        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        inner_frame = tk.Frame(canvas, bg="#F1F5F9", padx=12, pady=10)
        inner_win = canvas.create_window((0, 0), window=inner_frame, anchor="nw")

        def _on_inner_configure(_e: Any = None) -> None:
            canvas.configure(scrollregion=canvas.bbox("all"))

        def _on_canvas_configure(e: Any) -> None:
            canvas.itemconfigure(inner_win, width=e.width)

        inner_frame.bind("<Configure>", _on_inner_configure)
        canvas.bind("<Configure>", _on_canvas_configure)

        scroll_state: dict[str, Any] = {
            "pending": 0.0,
            "scheduled": False,
            "busy_until": 0.0,
        }

        def _flush_scroll() -> None:
            scroll_state["scheduled"] = False
            if not canvas.winfo_exists():
                scroll_state["pending"] = 0.0
                return
            amt = scroll_state["pending"]
            scroll_state["pending"] = 0.0
            steps = int(round(amt))
            if steps != 0:
                canvas.yview_scroll(steps, "units")

        def _queue_scroll(units: float) -> None:
            if not canvas.winfo_exists():
                return
            scroll_state["busy_until"] = time.monotonic() + 0.08
            scroll_state["pending"] = max(-80.0, min(80.0, scroll_state["pending"] + units))
            if not scroll_state["scheduled"]:
                scroll_state["scheduled"] = True
                canvas.after(16, _flush_scroll)

        def _on_mousewheel(e: Any) -> None:
            d = int(getattr(e, "delta", 0))
            if d == 0:
                return
            if IS_MAC:
                units = -d * 3.0 if abs(d) <= 4 else -d * 1.4
                if -1.0 < units < 0.0:
                    units = -1.0
                elif 0.0 < units < 1.0:
                    units = 1.0
                _queue_scroll(units)
            else:
                units = -(d / 120.0) * 18.0
                _queue_scroll(units)

        canvas.bind_all("<MouseWheel>", _on_mousewheel)
        canvas.bind_all("<Button-4>", lambda _e: _queue_scroll(-12.0))
        canvas.bind_all("<Button-5>", lambda _e: _queue_scroll(12.0))

        saved_10q: dict[str, Any] = dict(self.user_cfg.get("initial_profile_10q") or {})
        q_states: dict[str, dict[str, Any]] = {}

        footer_frame = ttk.Frame(self.container)
        footer_frame.pack(fill="x", pady=(4, 0))

        lbl_progress = ttk.Label(
            footer_frame,
            text="응답 완료: 0 / 10 문항",
            font=(self.font_name, 10, "bold"),
            foreground="#B45309",
        )
        lbl_progress.pack(side="left")

        def _is_question_answered(q_key: str) -> bool:
            st = q_states[q_key]
            if st["custom_var"].get().strip():
                return True
            return len(st["selected"]) > 0

        def _refresh_all_status() -> None:
            done_cnt = sum(1 for q in INITIAL_PROFILE_10_QUESTIONS if _is_question_answered(q["key"]))
            all_ok = done_cnt == len(INITIAL_PROFILE_10_QUESTIONS)
            if all_ok:
                lbl_progress.configure(
                    text=f"✅ 응답 완료: {done_cnt} / 10 문항 — 우측 완료 버튼을 눌러주세요!",
                    foreground="#059669",
                )
                btn_next.configure(state="normal")
            else:
                lbl_progress.configure(
                    text=f"👉 응답 완료: {done_cnt} / 10 문항 (모든 문항에 최소 1개 선택 또는 직접 입력)",
                    foreground="#B45309",
                )
                btn_next.configure(state="disabled")

        for q in INITIAL_PROFILE_10_QUESTIONS:
            q_key = q["key"]
            is_multi = bool(q["multi"])
            opts: list[str] = list(q["options"])
            placeholder = str(q.get("placeholder") or "직접 입력")

            prev_val = saved_10q.get(q_key)
            init_selected: set[str] = set()
            init_custom = ""
            if isinstance(prev_val, list):
                for item in prev_val:
                    s_item = str(item)
                    if s_item.startswith("직접입력:"):
                        init_custom = s_item.split("직접입력:", 1)[-1].strip()
                    elif s_item in opts:
                        init_selected.add(s_item)
            elif isinstance(prev_val, str) and prev_val.strip():
                if prev_val.startswith("직접입력:"):
                    init_custom = prev_val.split("직접입력:", 1)[-1].strip()
                elif prev_val in opts:
                    init_selected.add(prev_val)

            if init_custom:
                init_selected.clear()

            card = tk.Frame(
                inner_frame,
                bg="#FFFFFF",
                highlightbackground="#CBD5E1",
                highlightthickness=1,
                padx=14,
                pady=12,
            )
            card.pack(fill="x", pady=6)

            hdr_row = tk.Frame(card, bg="#FFFFFF")
            hdr_row.pack(fill="x", pady=(0, 8))
            tk.Label(
                hdr_row,
                text=q["title"],
                bg="#FFFFFF",
                fg="#0F172A",
                font=(self.font_name, 11, "bold"),
                anchor="w",
            ).pack(side="left")

            badge_txt = "복수 선택 가능" if is_multi else "1개만 선택"
            badge_bg = "#DBEAFE" if is_multi else "#F1F5F9"
            badge_fg = "#1D4ED8" if is_multi else "#475569"
            tk.Label(
                hdr_row,
                text=badge_txt,
                bg=badge_bg,
                fg=badge_fg,
                font=(self.font_name, 9, "bold"),
                padx=7,
                pady=2,
            ).pack(side="right")

            custom_var = tk.StringVar(value=init_custom)
            option_widgets: list[dict[str, Any]] = []
            custom_row_holder: dict[str, Any] = {}

            st_dict: dict[str, Any] = {
                "multi": is_multi,
                "selected": init_selected,
                "custom_var": custom_var,
                "option_widgets": option_widgets,
                "custom_holder": custom_row_holder,
                "syncing": False,
            }
            q_states[q_key] = st_dict

            def _make_painters(state_ref: dict[str, Any]):
                def _paint_option(w_info: dict[str, Any]) -> None:
                    val = w_info["value"]
                    is_sel = val in state_ref["selected"]
                    hovered = w_info["hovered"]
                    is_m = state_ref["multi"]

                    if is_sel:
                        bg_c = "#EFF6FF"
                        bd_c = "#2563EB"
                        fg_c = "#1E3A8A"
                        mark = "☑" if is_m else "◉"
                        f_wt = "bold"
                    elif hovered:
                        bg_c = "#F1F5F9"
                        bd_c = "#94A3B8"
                        fg_c = "#0F172A"
                        mark = "☐" if is_m else "○"
                        f_wt = "normal"
                    else:
                        bg_c = "#F8FAFC"
                        bd_c = "#CBD5E1"
                        fg_c = "#334155"
                        mark = "☐" if is_m else "○"
                        f_wt = "normal"

                    w_info["row"].configure(bg=bg_c, highlightbackground=bd_c)
                    w_info["lbl"].configure(
                        text=f" {mark}  {val}",
                        bg=bg_c,
                        fg=fg_c,
                        font=(self.font_name, 10, f_wt),
                    )

                def _paint_custom() -> None:
                    ch = state_ref["custom_holder"]
                    if not ch:
                        return
                    has_txt = bool(state_ref["custom_var"].get().strip())
                    hovered = ch.get("hovered", False)
                    if has_txt:
                        bg_c = "#EFF6FF"
                        bd_c = "#2563EB"
                        fg_c = "#1E3A8A"
                        mark = "◉"
                    elif hovered:
                        bg_c = "#F1F5F9"
                        bd_c = "#94A3B8"
                        fg_c = "#334155"
                        mark = "○"
                    else:
                        bg_c = "#F8FAFC"
                        bd_c = "#CBD5E1"
                        fg_c = "#475569"
                        mark = "○"
                    ch["row"].configure(bg=bg_c, highlightbackground=bd_c)
                    ch["lbl"].configure(text=f" {mark}  ✏️ 직접 입력:", bg=bg_c, fg=fg_c)

                def _paint_all_in_question() -> None:
                    for wi in state_ref["option_widgets"]:
                        _paint_option(wi)
                    _paint_custom()

                def _on_toggle_option(val: str) -> None:
                    if state_ref["syncing"]:
                        return
                    state_ref["syncing"] = True
                    try:
                        if state_ref["custom_var"].get() != "":
                            state_ref["custom_var"].set("")
                        if state_ref["multi"]:
                            if val in state_ref["selected"]:
                                state_ref["selected"].remove(val)
                            else:
                                state_ref["selected"].add(val)
                        else:
                            state_ref["selected"].clear()
                            state_ref["selected"].add(val)
                    finally:
                        state_ref["syncing"] = False
                    _paint_all_in_question()
                    _refresh_all_status()

                def _on_custom_changed(*_args: Any) -> None:
                    if state_ref["syncing"]:
                        return
                    txt = state_ref["custom_var"].get().strip()
                    state_ref["syncing"] = True
                    try:
                        if txt and state_ref["selected"]:
                            state_ref["selected"].clear()
                    finally:
                        state_ref["syncing"] = False
                    _paint_all_in_question()
                    _refresh_all_status()

                return _paint_option, _paint_custom, _on_toggle_option, _on_custom_changed

            paint_opt, paint_custom, toggle_opt, on_custom_chg = _make_painters(st_dict)

            for opt_text in opts:
                opt_row = tk.Frame(
                    card,
                    bg="#F8FAFC",
                    highlightbackground="#CBD5E1",
                    highlightthickness=1,
                    padx=8,
                    pady=6,
                    cursor=hand_cursor,
                )
                opt_row.pack(fill="x", pady=2)

                opt_lbl = tk.Label(
                    opt_row,
                    text=opt_text,
                    bg="#F8FAFC",
                    fg="#334155",
                    font=(self.font_name, 10),
                    anchor="w",
                    justify="left",
                    cursor=hand_cursor,
                )
                opt_lbl.pack(fill="x", expand=True)

                w_info = {"value": opt_text, "row": opt_row, "lbl": opt_lbl, "hovered": False}
                option_widgets.append(w_info)

                def _bind_opt(wi: dict[str, Any] = w_info, _po: Any = paint_opt, _to: Any = toggle_opt) -> None:
                    def _enter(_e: Any) -> None:
                        if time.monotonic() < scroll_state["busy_until"]:
                            return
                        if not wi["hovered"]:
                            wi["hovered"] = True
                            _po(wi)

                    def _leave(_e: Any) -> None:
                        if wi["hovered"]:
                            wi["hovered"] = False
                            _po(wi)

                    def _click(_e: Any) -> None:
                        _to(wi["value"])

                    for widget in (wi["row"], wi["lbl"]):
                        widget.bind("<Enter>", _enter)
                        widget.bind("<Leave>", _leave)
                        widget.bind("<Button-1>", _click)

                _bind_opt()
                paint_opt(w_info)

            custom_row = tk.Frame(
                card,
                bg="#F8FAFC",
                highlightbackground="#CBD5E1",
                highlightthickness=1,
                padx=8,
                pady=6,
                cursor=hand_cursor,
            )
            custom_row.pack(fill="x", pady=(4, 0))

            custom_lbl = tk.Label(
                custom_row,
                text=" ○  ✏️ 직접 입력:",
                bg="#F8FAFC",
                fg="#475569",
                font=(self.font_name, 10),
                cursor=hand_cursor,
            )
            custom_lbl.pack(side="left", padx=(0, 8))

            custom_entry = tk.Entry(
                custom_row,
                textvariable=custom_var,
                bg="#FFFFFF",
                fg="#0F172A",
                insertbackground="#0F172A",
                relief="solid",
                bd=1,
                font=(self.font_name, 10),
            )
            custom_entry.pack(side="left", fill="x", expand=True, ipady=2)

            hint_lbl = tk.Label(
                card,
                text=f"※ {placeholder} (여기에 입력하면 위 선택 버튼은 자동으로 해제됩니다)",
                bg="#FFFFFF",
                fg="#64748B",
                font=(self.font_name, 8),
                anchor="w",
            )
            hint_lbl.pack(fill="x", pady=(2, 0))

            custom_row_holder["row"] = custom_row
            custom_row_holder["lbl"] = custom_lbl
            custom_row_holder["entry"] = custom_entry
            custom_row_holder["hovered"] = False

            def _bind_custom(
                _ch: dict[str, Any] = custom_row_holder,
                _pc: Any = paint_custom,
                _ent: tk.Entry = custom_entry,
            ) -> None:
                def _enter(_e: Any) -> None:
                    _ch["hovered"] = True
                    _pc()

                def _leave(_e: Any) -> None:
                    _ch["hovered"] = False
                    _pc()

                def _focus_entry(_e: Any) -> None:
                    _ent.focus_set()

                for widget in (_ch["row"], _ch["lbl"]):
                    widget.bind("<Enter>", _enter)
                    widget.bind("<Leave>", _leave)
                    widget.bind("<Button-1>", _focus_entry)

            _bind_custom()
            custom_var.trace_add("write", on_custom_chg)
            paint_custom()

        def _on_submit_10q() -> None:
            answers: dict[str, Any] = {}
            for q in INITIAL_PROFILE_10_QUESTIONS:
                qk = q["key"]
                st = q_states[qk]
                custom_txt = st["custom_var"].get().strip()
                if custom_txt:
                    answers[qk] = [f"직접입력: {custom_txt}"] if st["multi"] else f"직접입력: {custom_txt}"
                elif st["multi"]:
                    ordered = [opt for opt in q["options"] if opt in st["selected"]]
                    answers[qk] = ordered
                else:
                    answers[qk] = next(iter(st["selected"]), "")

            self.user_cfg["initial_profile_10q"] = answers
            # 질문 1(직군) 답변 + [이름] 형식으로 참여자 아이디 자동 조합 (예: 컴퓨터·SW·AI_[한수현])
            raw_name = _extract_raw_name(
                str(self.user_cfg.get("subject_raw_name") or self.user_cfg.get("subject_nickname") or "참여자")
            )
            q1_val = str(answers.get("q1_role") or "")
            composed_nick = _compose_subject_nickname(raw_name, q1_val)
            self.user_cfg["subject_raw_name"] = raw_name
            self.user_cfg["subject_nickname"] = composed_nick
            pcode = str(self.user_cfg.get("participant_code") or self.app_cfg.get("default_participant_code") or "coffee12")
            self._save_user_settings()
            self.manager.update_profile(composed_nick, pcode)
            self.uploader.update_endpoints(participant_code=pcode, subject_nickname=composed_nick)
            self.manager.set_initial_profile_10q(answers)
            self.manager.set_survey_ui_open(False)

            if return_to == "dashboard":
                self._build_dashboard_view()
                self._center_window()
            elif return_to == "waiting_approval":
                self._build_waiting_approval_view()
                self._center_window()
            else:
                self._start_setup_connection_test()

        if return_to in ("dashboard", "waiting_approval"):
            def _cancel_back() -> None:
                self.manager.set_survey_ui_open(False)
                if return_to == "dashboard":
                    self._build_dashboard_view()
                else:
                    self._build_waiting_approval_view()
                self._center_window()

            ttk.Button(footer_frame, text="취소", command=_cancel_back).pack(side="right", padx=(6, 0))
            next_btn_text = "💾 프로필 저장하고 돌아가기"
        else:
            ttk.Button(footer_frame, text="종료", command=self._quit_app_completely).pack(side="right", padx=(6, 0))
            next_btn_text = "🧪 10문항 완료 & 5분 연결 테스트 시작하기"

        btn_next = ttk.Button(
            footer_frame,
            text=next_btn_text,
            command=_on_submit_10q,
            state="disabled",
        )
        btn_next.pack(side="right")

        _refresh_all_status()
        self._center_window()

    # -----------------------------------------------------------------
    # 1-B) 5분 연결 설정 테스트 화면 & 카톡 승인 대기 화면
    # -----------------------------------------------------------------

    def _start_setup_connection_test(self) -> None:
        self._setup_test_finishing = False
        self._setup_test_start_mono = time.monotonic()
        self.user_cfg["app_stage"] = "setup_testing"
        self._save_user_settings()

        if self.manager.is_running:
            self.manager.stop_active_session_immediately(ended_by="restart_setup_test")

        self.manager.set_initial_profile_10q(dict(self.user_cfg.get("initial_profile_10q") or {}))
        self.manager.set_survey_ui_open(False)
        self.manager.start(chunk_tag_prefix="setup_test", count_toward_total=False)
        self._build_setup_test_view()
        self._center_window()

    def _build_setup_test_view(self) -> None:
        self._clear_container()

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
            text="아래 3단계를 순서대로 수행하고 체크한 뒤 완료 버튼을 누르면 테스트 수집이 멈추고 클라우드 전송 여부를 확인합니다.",
            bg="#EFF6FF",
            fg="#1D4ED8",
            font=(self.font_name, 10),
        ).pack(anchor="w", pady=(2, 0))

        f_live = ttk.LabelFrame(self.container, text="📡 실시간 데이터 수신 확인 (숫자가 올라가면 연결 정상!)", padding=10)
        f_live.pack(fill="x", pady=4)
        self._lbl_setup_live = ttk.Label(
            f_live,
            text="키보드: 0건  |  마우스: 0건  |  창 전환: 0건  |  현재 앱: 감지 중...",
            font=(self.font_name, 10, "bold"),
            foreground="#065F46",
        )
        self._lbl_setup_live.pack(anchor="w")

        f_chk = ttk.LabelFrame(self.container, text="✅ 연결 설정 체크표시 (3가지 모두 수행 후 체크해 주세요)", padding=12)
        f_chk.pack(fill="x", pady=6)

        checklist_items = [
            (
                "step1_youtube",
                "1단계. 유튜브 영상을 소리 켜고 손 떼고 12초 시청 → 일시정지(3초)·다시재생 → 전체화면(F) 5초 후 복귀",
            ),
            (
                "step2_news_ai_summary",
                "2단계. 영상 끄지 말고 새 탭에서 구글 검색 → 뉴스 링크 클릭·아래로 3~5회 스크롤 → 문장 드래그 복사 → AI 요약 → 쇼츠 10초",
            ),
            (
                "step3_memo_kor_eng",
                '3단계. 메모장에 붙여넣고 "안녕하세요 테스트 중입니다" / "Hello world test" 타이핑 → Backspace 3번 → Cmd/Ctrl+Z → Cmd/Ctrl+S',
            ),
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
            text="💡 3가지를 모두 체크하면 5분이 끝나기 전에도 바로 테스트를 마칠 수 있습니다.",
            foreground="#555555",
            font=(self.font_name, 9),
        ).pack(anchor="w", pady=(6, 0))

        btn_row = ttk.Frame(self.container)
        btn_row.pack(fill="x", pady=(10, 0))

        ttk.Button(
            btn_row,
            text="⚙️ 연결 설정",
            command=self._open_endpoint_settings_dialog,
        ).pack(side="left")

        self._btn_setup_complete = ttk.Button(
            btn_row,
            text="✅ 연결 테스트 완료 & 로컬 안전 저장하기",
            command=lambda: self._finish_setup_connection_test(by_timer=False),
            state="disabled",
        )
        self._btn_setup_complete.pack(side="right")

    def _finish_setup_connection_test(self, by_timer: bool = False) -> None:
        """5분 연결 테스트 종료 -> 즉시 센서 중지 및 로컬 저장 (자동 전송 없음, 대기 화면에서 직접 전송 선택)."""
        if self._setup_test_finishing:
            return
        self._setup_test_finishing = True
        self._setup_test_start_mono = None

        checklist_state = {k: v.get() for k, v in self._setup_check_vars.items()}
        self.manager.set_setup_checklist(checklist_state)
        self.manager.set_initial_profile_10q(dict(self.user_cfg.get("initial_profile_10q") or {}))

        finished_dir = self.manager.stop_active_session_immediately(ended_by="setup_test_complete")
        self._last_setup_test_dir = finished_dir

        self.user_cfg["setup_test_completed"] = True
        self.user_cfg["app_stage"] = "waiting_approval"
        self._save_user_settings()

        self._setup_upload_status_text = (
            "💾 5분 테스트 데이터가 내 PC에 안전하게 저장되었습니다. 아래 [☁️ 테스트 데이터 전송하기]를 눌러 전송해 주세요."
        )
        self._setup_test_finishing = False
        self._build_waiting_approval_view()
        self._center_window()

    def _build_waiting_approval_view(self) -> None:
        self._clear_container()

        banner = tk.Frame(self.container, bg="#FEF3C7", bd=1, relief="solid", padx=14, pady=12)
        banner.pack(fill="x", pady=(0, 10))
        tk.Label(
            banner,
            text="⏸️ 연결 테스트 완료 — 연구자 확인 대기 중 (현재 수집 꺼짐)",
            bg="#FEF3C7",
            fg="#92400E",
            font=(self.font_name, 13, "bold"),
        ).pack(anchor="w")
        tk.Label(
            banner,
            text="지금은 데이터 수집이 완전히 꺼진 상태입니다.\n테스트 데이터를 클라우드로 전송한 뒤 연구자 안내에 따라 본 수집 화면으로 이동해 주세요.",
            bg="#FEF3C7",
            fg="#78350F",
            justify="left",
            font=(self.font_name, 10),
        ).pack(anchor="w", pady=(4, 0))

        f_up = ttk.LabelFrame(self.container, text="☁️ 5분 연결 테스트 수동 전송 및 확인", padding=10)
        f_up.pack(fill="x", pady=4)
        init_txt = self._setup_upload_status_text or (
            "✅ 테스트 데이터가 클라우드로 전송 완료되었습니다!"
            if self.user_cfg.get("setup_test_uploaded")
            else "💾 테스트 데이터가 로컬에 보관 중입니다. 아래 버튼으로 전송할 수 있습니다."
        )
        self._lbl_wait_upload = ttk.Label(f_up, text=init_txt, font=(self.font_name, 10, "bold"))
        self._lbl_wait_upload.pack(anchor="w", pady=(0, 6))

        up_row = ttk.Frame(f_up)
        up_row.pack(fill="x")
        ttk.Button(
            up_row,
            text="☁️ 테스트 데이터 클라우드로 전송하기",
            command=self._send_setup_test_manual,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            up_row,
            text="🔍 수집된 데이터 확인하기",
            command=lambda: self._open_collected_data_viewer(include_setup_test=True),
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

        f_go = ttk.LabelFrame(self.container, text="📩 본 데이터 수집 대시보드로 이동", padding=12)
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
            text="🚀 본 데이터 수집 화면으로 이동하기 (버튼을 누를 때만 수집 가동)",
            command=self._on_approve_and_enter_dashboard,
            state="disabled",
        )
        btn_start_main.pack(anchor="w")

        bot_row = ttk.Frame(self.container)
        bot_row.pack(fill="x", pady=(8, 0))
        ttk.Button(
            bot_row,
            text="📖 수집 항목 & 주의사항 다시 보기",
            command=lambda: self._build_onboarding_view(first_run=False),
        ).pack(side="left")
        ttk.Button(
            bot_row,
            text="👤 내 프로필(10문항) 수정",
            command=lambda: self._build_initial_10q_view(return_to="waiting_approval"),
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            bot_row,
            text="🚪 앱 종료",
            command=self._quit_app_completely,
        ).pack(side="right")

    def _send_setup_test_manual(self) -> None:
        setup_dirs = self.manager.get_unuploaded_completed_session_dirs(include_setup_test=True)
        if not setup_dirs and self._last_setup_test_dir and os.path.isdir(self._last_setup_test_dir):
            setup_dirs = [self._last_setup_test_dir]
        if not setup_dirs:
            messagebox.showinfo("안내", "전송할 새 테스트 데이터가 없습니다.", parent=self.root)
            return

        self._setup_upload_status_text = "☁️ 테스트 데이터를 암호화하여 클라우드로 전송 중..."
        if hasattr(self, "_lbl_wait_upload") and self._lbl_wait_upload.winfo_exists():
            self._lbl_wait_upload.configure(text=self._setup_upload_status_text)

        def _worker() -> None:
            res = self.uploader.upload_session_dirs_manual(setup_dirs)

            def _done() -> None:
                if res["sent"] > 0 and res["failed"] == 0:
                    self.user_cfg["setup_test_uploaded"] = True
                    self._save_user_settings()
                    self._setup_upload_status_text = f"✅ 전송 완료! ({res['message']})"
                else:
                    self._setup_upload_status_text = f"⚠️ 전송 실패: {res['message']}"
                if hasattr(self, "_lbl_wait_upload") and self._lbl_wait_upload.winfo_exists():
                    self._lbl_wait_upload.configure(text=self._setup_upload_status_text)

            self.root.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_approve_and_enter_dashboard(self) -> None:
        self.user_cfg["app_stage"] = "collecting"
        self._save_user_settings()
        self._build_dashboard_view()
        self._center_window()

    # -----------------------------------------------------------------
    # 2) 메인 대시보드 화면 (온디맨드 수집 제어 + 데이터 관련 섹션)
    # -----------------------------------------------------------------

    def _build_dashboard_view(self) -> None:
        self._clear_container()

        # ① 상단 수집 상태 배너 (대기 중: 회색 / 수집 중: 초록색 / 일시정지: 노란색)
        self._banner_frame = tk.Frame(self.container, bg="#F1F5F9", bd=1, relief="solid", padx=14, pady=10)
        self._banner_frame.pack(fill="x", pady=(0, 10))

        self._lbl_status_title = tk.Label(
            self._banner_frame,
            text="⚪ 현재 대기 중 (데이터 수집 꺼짐)",
            bg="#F1F5F9",
            fg="#334155",
            font=(self.font_name, 13, "bold"),
        )
        self._lbl_status_title.pack(anchor="w")

        self._lbl_status_sub = tk.Label(
            self._banner_frame,
            text="[🎯 데이터 수집 시작] 버튼을 누른 직후부터 [⏹️ 지금 활동 종료]까지만 데이터가 수집·저장됩니다.",
            bg="#F1F5F9",
            fg="#475569",
            font=(self.font_name, 10),
        )
        self._lbl_status_sub.pack(anchor="w", pady=(2, 0))

        # ② 내 누적 데이터 수집 시간 카드
        f_prog = ttk.LabelFrame(
            self.container,
            text=f"📊 [{self.user_cfg.get('subject_nickname', '참여자')}]님의 누적 데이터 수집 현황 (목표: 5.0시간)",
            padding=10,
        )
        f_prog.pack(fill="x", pady=4)
        self._lbl_hours = ttk.Label(
            f_prog, text="완료된 데이터 수집 시간: 0.00시간 / 5.0시간 (0.0%)", font=(self.font_name, 11, "bold")
        )
        self._lbl_hours.pack(anchor="w")
        ttk.Label(
            f_prog,
            text="※ [데이터 수집 시작] ➔ 20분 주기 집중도 체크 ➔ [지금 활동 종료] 설문까지 완료한 시간이 누적됩니다.",
            foreground="#666666",
            font=(self.font_name, 9),
        ).pack(anchor="w", pady=(2, 0))
        self._prog_bar = ttk.Progressbar(f_prog, orient="horizontal", length=560, mode="determinate", maximum=100.0)
        self._prog_bar.pack(fill="x", pady=(6, 4))
        self._lbl_live_app = ttk.Label(
            f_prog, text="현재 상태: 대기 중 (수집 안 함)  |  완료된 세션: 0회", foreground="#555555"
        )
        self._lbl_live_app.pack(anchor="w")

        # ③ 핵심 액션: 데이터 수집 시작 ~ 지금 활동 종료 카드
        f_survey = ttk.LabelFrame(
            self.container,
            text="🎯 데이터 수집 제어 (시작 설문 ➔ 20분마다 집중도 팝업 ➔ 종료 시 확인·수정)",
            padding=12,
        )
        f_survey.pack(fill="x", pady=6)

        self._lbl_survey_state = ttk.Label(
            f_survey,
            text="현재 수집이 꺼져 있습니다. 공부·작업·딴짓을 시작할 때 [🎯 데이터 수집 시작]을 눌러주세요!",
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
        self._btn_finish_survey.pack(side="left", padx=(0, 8))

        self._btn_pause = ttk.Button(
            s_btn_row,
            text="⏸️ 수집 일시정지 (금융·사생활)",
            command=self._on_toggle_pause,
            state="disabled",
        )
        self._btn_pause.pack(side="left")

        # ④ [신설] 데이터 관련 섹션 ("수집된 데이터 확인하기" & "지금까지 모은 데이터 클라우드로 전송하기")
        f_data = ttk.LabelFrame(
            self.container,
            text="📂 데이터 관련 (내 PC 안전 보관 · 확인/삭제 · 수동 클라우드 전송)",
            padding=12,
        )
        f_data.pack(fill="x", pady=6)

        d_btn_row = ttk.Frame(f_data)
        d_btn_row.pack(fill="x", pady=(0, 8))

        ttk.Button(
            d_btn_row,
            text="🔍 수집된 데이터 확인하기",
            command=lambda: self._open_collected_data_viewer(include_setup_test=False),
        ).pack(side="left", padx=(0, 8))

        self._btn_upload_all_now = ttk.Button(
            d_btn_row,
            text="☁️ 지금까지 모은 데이터 클라우드로 전송하기",
            command=self._on_click_upload_all_now,
        )
        self._btn_upload_all_now.pack(side="left", padx=(0, 8))

        ttk.Button(
            d_btn_row,
            text="⚙️ 연결 설정",
            command=self._open_endpoint_settings_dialog,
        ).pack(side="right")

        self._lbl_storage_info = ttk.Label(
            f_data,
            text=f"💾 로컬 안전 저장 위치: {self.manager.sessions_root}",
            foreground="#475569",
            font=(self.font_name, 9),
        )
        self._lbl_storage_info.pack(anchor="w")

        self._lbl_upload_state = ttk.Label(
            f_data,
            text="📦 로컬 보관 세션: 0건 (미전송 0건 · 클라우드 전송 완료 0건)",
            font=(self.font_name, 9, "bold"),
            foreground="#1E3A8A",
        )
        self._lbl_upload_state.pack(anchor="w", pady=(2, 0))

        # ⑤ 하단 보조 버튼 바
        bot_row = ttk.Frame(self.container)
        bot_row.pack(fill="x", pady=(10, 0))

        ttk.Button(
            bot_row,
            text="📖 수집 항목 & 주의사항 다시 보기",
            command=lambda: self._build_onboarding_view(first_run=False),
        ).pack(side="left")

        ttk.Button(
            bot_row,
            text="👤 내 프로필(10문항) 수정",
            command=lambda: self._build_initial_10q_view(return_to="dashboard"),
        ).pack(side="left", padx=(6, 0))

        ttk.Button(
            bot_row,
            text="🚪 앱 완전 종료",
            command=self._confirm_and_quit,
        ).pack(side="right")

        self._refresh_dashboard_widgets()

    # -----------------------------------------------------------------
    # 3) 수집 시작 · 20분 집중도 팝업 · 완료 설문(확인/수정) 이벤트 처리
    # -----------------------------------------------------------------

    def _on_survey_timer_due_from_bg(self, _hint: dict[str, Any]) -> None:
        self._pending_auto_post_survey = True

    def _on_20m_checkin_due_from_bg(self, slot_info: dict[str, Any]) -> None:
        self._pending_20m_slots.append(dict(slot_info))

    def _on_click_start_survey(self) -> None:
        if self.user_cfg.get("app_stage") != "collecting":
            self._restore_from_background()
            return
        if self._survey_dialog_busy or self.manager.is_running:
            return

        self._survey_dialog_busy = True
        self.manager.set_survey_ui_open(True)
        try:
            self._restore_from_background()
            pre_ans = open_pre_survey_modal(parent=self.root, default_minutes=40.0)
            if not pre_ans.get("cancelled"):
                self._pending_20m_slots.clear()
                self._pending_auto_post_survey = False
                self.manager.start_active_session(pre_ans)
                self._save_user_settings()
        finally:
            self.manager.set_survey_ui_open(False)
            self._survey_dialog_busy = False
            self._refresh_dashboard_widgets()

    def _on_click_finish_survey_early(self) -> None:
        self._trigger_post_survey_popup(by_timer=False)

    def _handle_next_20m_checkin_popup(self) -> None:
        if self._survey_dialog_busy or not self._pending_20m_slots or not self.manager.has_active_survey_hint():
            return
        slot_info = self._pending_20m_slots.popleft()

        self._survey_dialog_busy = True
        self.manager.set_survey_ui_open(True)
        try:
            picked_short = open_20m_focus_checkin_modal(
                parent=self.root,
                slot_info=slot_info,
                auto_close_sec=120,
            )
            self.manager.record_20m_focus_checkin(slot_info=slot_info, selected_short=picked_short)
            self._save_user_settings()
        finally:
            self.manager.set_survey_ui_open(False)
            self._survey_dialog_busy = False
            self._refresh_dashboard_widgets()

    def _trigger_post_survey_popup(self, by_timer: bool = True) -> None:
        if self._survey_dialog_busy or not self.manager.has_active_survey_hint():
            return
        payload = self.manager.prepare_post_survey_payload(allow_resume=True)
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

            if post_ans is not None and post_ans.get("resume_collecting"):
                # 사용자가 [↩️ 아직 안 끝났어요 (수집 계속하기)]를 선택한 경우 수집 계속 유지
                return

            if post_ans is not None:
                self._pending_20m_slots.clear()
                self.manager.commit_post_survey(
                    post_ans=post_ans,
                    end_mono_ns=int(payload.get("end_mono_ns") or 0),
                    end_epoch_ms=int(payload.get("end_epoch_ms") or 0),
                )
                self._save_user_settings()
            else:
                # 창을 강제로 닫은 경우에도 그때까지 쌓인 데이터를 즉시 안전 마감 저장
                self._pending_20m_slots.clear()
                self.manager.stop_active_session_immediately(ended_by="post_survey_closed_saved")
                self._save_user_settings()
        finally:
            self.manager.set_survey_ui_open(False)
            self._survey_dialog_busy = False
            self._refresh_dashboard_widgets()

    # -----------------------------------------------------------------
    # 4) [신설] 데이터 관련 섹션 기능: 수집된 데이터 확인하기 & 수동 클라우드 전송
    # -----------------------------------------------------------------

    def _open_collected_data_viewer(self, include_setup_test: bool = False) -> None:
        """로컬 안전 경로에 쌓인 수집 세션 목록을 눈으로 확인하고 원본 열람·부분 시간 삭제·세션 삭제를 수행합니다."""
        dlg = tk.Toplevel(self.root)
        dlg.title("🔍 수집된 데이터 확인 및 관리")
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.geometry("920x520")

        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)

        top_bar = ttk.Frame(frm)
        top_bar.pack(fill="x", pady=(0, 8))
        ttk.Label(
            top_bar,
            text="📂 내 컴퓨터에 안전하게 저장된 수집 기록 목록",
            font=(self.font_name, 13, "bold"),
        ).pack(side="left")

        ttk.Button(
            top_bar,
            text="📂 전체 저장 폴더 열기 (Finder/탐색기)",
            command=lambda: _open_folder_in_os(self.manager.sessions_root),
        ).pack(side="right")

        ttk.Label(
            frm,
            text=(
                f"저장 경로: {self.manager.sessions_root}\n"
                "※ 모든 파일은 글자 원문 없이 비식별 리듬으로만 저장되어 있습니다. "
                "원치 않는 세션이나 민감했던 특정 시간대(분)를 직접 삭제한 뒤 클라우드로 전송할 수 있습니다."
            ),
            foreground="#475569",
            font=(self.font_name, 9),
            justify="left",
        ).pack(anchor="w", pady=(0, 8))

        cols = ("datetime", "tasks", "duration", "focus", "rows", "status")
        tree_frame = ttk.Frame(frm)
        tree_frame.pack(fill="both", expand=True)

        tree = ttk.Treeview(tree_frame, columns=cols, show="headings", selectmode="browse", height=12)
        tree.heading("datetime", text="날짜 · 시간")
        tree.heading("tasks", text="수행 활동")
        tree.heading("duration", text="수집 시간")
        tree.heading("focus", text="시간대별 집중도 추이")
        tree.heading("rows", text="키보드 / 마우스 / 창 행수")
        tree.heading("status", text="보관 · 전송 상태")

        tree.column("datetime", width=155, anchor="center")
        tree.column("tasks", width=155, anchor="w")
        tree.column("duration", width=80, anchor="center")
        tree.column("focus", width=220, anchor="w")
        tree.column("rows", width=150, anchor="center")
        tree.column("status", width=120, anchor="center")

        vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)

        row_map: dict[str, dict[str, Any]] = {}

        def _populate_table() -> None:
            for iid in tree.get_children():
                tree.delete(iid)
            row_map.clear()

            sessions = self.manager.list_stored_sessions(include_setup_test=include_setup_test)
            for idx, item in enumerate(sessions):
                iid = f"s_{idx}"
                row_map[iid] = item
                dt_txt = f"{item['date_str']} {item['start_wall_time'][:5]}~{item['end_wall_time'][:5]}"
                dur_m = item["duration_sec"] / 60.0
                dur_txt = f"{dur_m:.1f}분"
                rc = item["row_counts"]
                rows_txt = f"{rc.get('keyboard', 0):,} / {rc.get('mouse', 0):,} / {rc.get('window', 0):,}"

                if item["is_recording_now"]:
                    st_txt = "🟢 현재 수집 중"
                elif item["cloud_uploaded"]:
                    st_txt = "☁️ 전송 완료(보존)"
                elif item["session_status"] == "recovered":
                    st_txt = "🛠️ 자동복구(미전송)"
                else:
                    st_txt = "💾 로컬 보관(미전송)"

                tree.insert(
                    "",
                    "end",
                    iid=iid,
                    values=(dt_txt, item["tasks_label"], dur_txt, item["focus_label"], rows_txt, st_txt),
                )

        def _get_selected_item() -> dict[str, Any] | None:
            sel = tree.selection()
            if not sel:
                messagebox.showinfo("선택 안내", "목록에서 세션을 먼저 클릭해 선택해 주세요.", parent=dlg)
                return None
            return row_map.get(sel[0])

        def _open_selected_dir() -> None:
            it = _get_selected_item()
            if it:
                _open_folder_in_os(it["session_dir"])

        def _delete_selected_session() -> None:
            it = _get_selected_item()
            if not it:
                return
            if it["is_recording_now"]:
                messagebox.showwarning(
                    "삭제 불가",
                    "현재 실시간 수집 중인 세션은 먼저 [⏹️ 지금 활동 종료]를 누른 뒤 삭제할 수 있습니다.",
                    parent=dlg,
                )
                return
            if not messagebox.askyesno(
                "세션 영구 삭제 확인",
                f"선택한 수집 세션을 내 컴퓨터에서 완전히 삭제할까요?\n\n"
                f"• 일시: {it['date_str']} {it['start_wall_time']}~{it['end_wall_time']}\n"
                f"• 활동: {it['tasks_label']}",
                parent=dlg,
            ):
                return
            try:
                self.manager.delete_session_dir(it["session_dir"])
                _populate_table()
                self._refresh_dashboard_widgets()
            except Exception as exc:
                messagebox.showerror("삭제 오류", str(exc), parent=dlg)

        def _redact_time_range_dialog() -> None:
            it = _get_selected_item()
            if not it:
                return
            if it["is_recording_now"]:
                messagebox.showwarning(
                    "부분 삭제 안내",
                    "현재 수집 중인 세션은 먼저 [⏹️ 지금 활동 종료]로 마감한 뒤 부분 삭제해 주세요.",
                    parent=dlg,
                )
                return

            total_m = max(0.5, round(it["duration_sec"] / 60.0, 1))
            sub = tk.Toplevel(dlg)
            sub.title("✂️ 세션 내 민감 시간대(분) 구간 삭제")
            sub.transient(dlg)
            sub.grab_set()
            sub.resizable(False, False)

            sf = ttk.Frame(sub, padding=16)
            sf.pack(fill="both", expand=True)
            ttk.Label(
                sf,
                text=f"선택 세션: [{it['tasks_label']}] (총 {total_m:.1f}분, 시작 {it['start_wall_time']})",
                font=(self.font_name, 11, "bold"),
            ).pack(anchor="w", pady=(0, 6))
            ttk.Label(
                sf,
                text="세션 시작 시점(0분)을 기준으로 삭제할 시작 분과 종료 분을 입력해 주세요.\n해당 시간 구간의 키보드·마우스·창·시스템 로그 행만 깔끔하게 제거됩니다.",
                foreground="#475569",
                justify="left",
            ).pack(anchor="w", pady=(0, 10))

            r_in = ttk.Frame(sf)
            r_in.pack(fill="x", pady=4)
            v_s = tk.StringVar(value="0")
            v_e = tk.StringVar(value=str(min(5.0, total_m)))
            ttk.Label(r_in, text="삭제 구간: 시작 후").pack(side="left")
            ttk.Entry(r_in, textvariable=v_s, width=7, justify="center").pack(side="left", padx=4)
            ttk.Label(r_in, text="분  ~ ").pack(side="left")
            ttk.Entry(r_in, textvariable=v_e, width=7, justify="center").pack(side="left", padx=4)
            ttk.Label(r_in, text=f"분 (최대 {total_m:.1f}분)").pack(side="left")

            def _do_redact() -> None:
                try:
                    sm = float(v_s.get().strip())
                    em = float(v_e.get().strip())
                    if sm < 0 or em <= sm:
                        raise ValueError("종료 분은 시작 분보다 커야 합니다.")
                except ValueError as ve:
                    messagebox.showwarning("입력 확인", f"올바른 숫자를 입력해 주세요.\n({ve})", parent=sub)
                    return

                try:
                    removed = self.manager.redact_time_range_in_session(it["session_dir"], sm, em)
                    tot_rem = sum(removed.values())
                    sub.destroy()
                    _populate_table()
                    self._refresh_dashboard_widgets()
                    messagebox.showinfo(
                        "구간 삭제 완료",
                        f"{sm:.1f}분 ~ {em:.1f}분 구간의 기록 총 {tot_rem:,}행이 영구 삭제되었습니다.\n"
                        f"(키보드 {removed['keyboard']:,} · 마우스 {removed['mouse']:,} · 창 {removed['window']:,})",
                        parent=dlg,
                    )
                except Exception as exc:
                    messagebox.showerror("구간 삭제 오류", str(exc), parent=sub)

            b_sub = ttk.Frame(sf)
            b_sub.pack(fill="x", pady=(12, 0))
            ttk.Button(b_sub, text="취소", command=sub.destroy).pack(side="right", padx=(6, 0))
            ttk.Button(b_sub, text="✂️ 해당 시간대 삭제 실행", command=_do_redact).pack(side="right")

        btn_bar = ttk.Frame(frm)
        btn_bar.pack(fill="x", pady=(10, 0))
        ttk.Button(
            btn_bar,
            text="📄 선택 세션 폴더 열기 (원본 CSV 확인)",
            command=_open_selected_dir,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            btn_bar,
            text="✂️ 선택 세션 특정 시간대(분) 삭제",
            command=_redact_time_range_dialog,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            btn_bar,
            text="🗑️ 선택 세션 통째로 삭제",
            command=_delete_selected_session,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(btn_bar, text="🔄 새로고침", command=_populate_table).pack(side="left")
        ttk.Button(btn_bar, text="닫기", command=dlg.destroy).pack(side="right")

        _populate_table()

    def _on_click_upload_all_now(self) -> None:
        """사용자가 [☁️ 지금까지 모은 데이터 클라우드로 전송하기]를 직접 클릭했을 때만 암호화 전송합니다."""
        if self._manual_upload_busy:
            return

        if self.manager.is_running:
            proceed_prev_only = messagebox.askyesno(
                "현재 데이터 수집 진행 중",
                "현재 진행 중인 수집 세션이 있습니다.\n"
                "방금 수집 중인 활동까지 포함해 전송하려면 먼저 [⏹️ 지금 활동 종료]를 눌러 설문을 완료해 주세요.\n\n"
                "현재 수집은 그대로 두고, 이전에 완료되어 쌓여 있는 미전송 데이터만 지금 전송할까요?",
                parent=self.root,
            )
            if not proceed_prev_only:
                return

        target_dirs = self.manager.get_unuploaded_completed_session_dirs(include_setup_test=False)
        legacy_cnt = self.uploader.pending_legacy_enc_count()
        if not target_dirs and legacy_cnt == 0:
            messagebox.showinfo(
                "전송할 새 데이터 없음",
                "아직 전송하지 않은 완료된 수집 데이터가 없습니다.\n"
                "(이미 모두 전송되었거나, 아직 완료된 수집 세션이 없습니다.)",
                parent=self.root,
            )
            return

        if not messagebox.askyesno(
            "클라우드 수동 전송 확인",
            f"미전송 수집 세션 {len(target_dirs) + legacy_cnt}건을 암호화하여 클라우드로 전송할까요?\n\n"
            "※ 전송 후에도 내 컴퓨터의 원본 파일은 삭제되지 않고 안전하게 유지됩니다.",
            parent=self.root,
        ):
            return

        self._manual_upload_busy = True
        if hasattr(self, "_btn_upload_all_now") and self._btn_upload_all_now.winfo_exists():
            self._btn_upload_all_now.configure(state="disabled", text="☁️ 암호화 및 클라우드 전송 중...")

        def _worker() -> None:
            res = self.uploader.upload_session_dirs_manual(target_dirs)

            def _on_done() -> None:
                self._manual_upload_busy = False
                if hasattr(self, "_btn_upload_all_now") and self._btn_upload_all_now.winfo_exists():
                    self._btn_upload_all_now.configure(
                        state="normal",
                        text="☁️ 지금까지 모은 데이터 클라우드로 전송하기",
                    )
                self._refresh_dashboard_widgets()
                if self._quitting:
                    return
                if res["failed"] > 0:
                    messagebox.showwarning(
                        "일부 데이터 전송 실패",
                        f"전송 성공: {res['sent']}건 · 미전송 잔여: {res['failed']}건\n"
                        f"상태: {res['message']}\n\n"
                        "네트워크 또는 [⚙️ 연결 설정]을 확인한 뒤 다시 시도해 주세요.\n"
                        "(데이터는 내 PC에 그대로 안전하게 보관되어 있습니다.)",
                        parent=self.root,
                    )
                else:
                    messagebox.showinfo(
                        "클라우드 전송 완료",
                        f"총 {res['sent']}건의 수집 데이터를 안전하게 암호화하여 클라우드로 전송 완료했습니다!\n"
                        "(내 PC의 로컬 데이터도 그대로 보존되어 있습니다.)",
                        parent=self.root,
                    )

            self.root.after(0, _on_done)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_toggle_pause(self) -> None:
        if not self.manager.is_running:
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

        ttk.Label(frm, text="참여자 아이디 (질문1_[이름]):").grid(row=0, column=0, sticky="w", pady=4)
        v_nick = tk.StringVar(value=str(self.user_cfg.get("subject_nickname") or ""))
        ttk.Entry(frm, textvariable=v_nick, width=38).grid(row=0, column=1, sticky="ew", padx=6, pady=4)
        ttk.Label(
            frm,
            text="예: 컴퓨터·SW·AI_[한수현]",
            font=(self.font_name, 8),
            foreground="#64748B",
        ).grid(row=0, column=2, sticky="w", padx=(2, 0))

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
            self.user_cfg["subject_raw_name"] = _extract_raw_name(nick)
            self.user_cfg["subject_nickname"] = nick
            self.user_cfg["participant_code"] = code
            self.user_cfg["broker_upload_url"] = b_url
            self._save_user_settings()
            self.manager.update_profile(nick, code)
            self.uploader.update_endpoints(
                broker_upload_url=b_url, participant_code=code, subject_nickname=nick
            )
            self._refresh_dashboard_widgets()
            dlg.destroy()

        b_row = ttk.Frame(frm)
        b_row.grid(row=3, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(b_row, text="취소", command=dlg.destroy).pack(side="right", padx=4)
        ttk.Button(b_row, text="저장", command=_save_cfg).pack(side="right")

    # -----------------------------------------------------------------
    # 5) 주기적 UI 타이머 갱신 (1초 간격)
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

        # 1) 목표 타이머 완료 팝업 우선 처리
        if self._pending_auto_post_survey and not self._survey_dialog_busy:
            self._pending_auto_post_survey = False
            if stage == "setup_testing":
                self._finish_setup_connection_test(by_timer=True)
            else:
                self._trigger_post_survey_popup(by_timer=True)
        # 2) 20분 주기 집중도 미니 팝업 처리
        elif self._pending_20m_slots and not self._survey_dialog_busy and stage == "collecting":
            self._handle_next_20m_checkin_popup()

        if stage == "setup_testing":
            self._refresh_setup_test_widgets()
        elif stage == "collecting" and self.user_cfg.get("consent_agreed", False) and hasattr(self, "_lbl_hours"):
            self._refresh_dashboard_widgets()

        if self.manager.is_running and int(self.manager.total_collected_sec) % 15 == 0:
            self._save_user_settings()

        self.root.after(1000, self._ui_tick)

    def _refresh_setup_test_widgets(self) -> None:
        if self._setup_test_start_mono is not None and not self._setup_test_finishing:
            elapsed = time.monotonic() - self._setup_test_start_mono
            rem_sec = max(0.0, self._setup_test_duration_sec - elapsed)
            if hasattr(self, "_lbl_setup_title") and self._lbl_setup_title.winfo_exists():
                rm_m, rm_s = divmod(int(rem_sec), 60)
                self._lbl_setup_title.configure(
                    text=f"🧪 5분 연결 설정 테스트 진행 중 (남은 시간 {rm_m:02d}:{rm_s:02d})"
                )
            if rem_sec <= 0.0:
                self._finish_setup_connection_test(by_timer=True)
                return
        if hasattr(self, "_lbl_setup_live") and self._lbl_setup_live.winfo_exists():
            cnts = self.manager.get_live_row_counts()
            self._lbl_setup_live.configure(
                text=(
                    f"키보드: {cnts['keyboard']:,}건  |  마우스: {cnts['mouse']:,}건  |  "
                    f"창 전환: {cnts['window']:,}건  |  현재 앱: {self.manager.current_front_app}"
                )
            )

    def _refresh_dashboard_widgets(self) -> None:
        if not hasattr(self, "_lbl_hours") or not self._lbl_hours.winfo_exists():
            return

        h_stat = self.manager.get_active_hint_status()

        # 1) 상단 상태 배너
        if not self.manager.is_running or h_stat is None:
            self._banner_frame.configure(bg="#F1F5F9")
            self._lbl_status_title.configure(
                text="⚪ 현재 대기 중 (데이터 수집 꺼짐)",
                bg="#F1F5F9",
                fg="#334155",
            )
            self._lbl_status_sub.configure(
                text="[🎯 데이터 수집 시작]을 누른 직후부터 [⏹️ 지금 활동 종료]까지만 안전하게 수집됩니다.",
                bg="#F1F5F9",
                fg="#475569",
            )
            self._btn_pause.configure(text="⏸️ 수집 일시정지", state="disabled")
        elif self.manager.is_paused:
            rem_s = int(self.manager.pause_remaining_sec())
            mm, ss = divmod(rem_s, 60)
            self._banner_frame.configure(bg="#FEF3C7")
            self._lbl_status_title.configure(
                text=f"⏸️ 데이터 수집 일시정지 중 (자동 재개까지 {mm:02d}:{ss:02d})",
                bg="#FEF3C7",
                fg="#92400E",
            )
            self._lbl_status_sub.configure(
                text="모든 키보드·마우스·창 기록이 일시 중단되었습니다. 금융·민감 업무 후 재개해 주세요.",
                bg="#FEF3C7",
                fg="#78350F",
            )
            self._btn_pause.configure(text="▶️ 지금 바로 수집 재개", state="normal")
        else:
            self._banner_frame.configure(bg="#ECFDF5")
            self._lbl_status_title.configure(
                text=f"🟢 데이터 수집 가동 중 — [{h_stat['topic_label']}]",
                bg="#ECFDF5",
                fg="#065F46",
            )
            self._lbl_status_sub.configure(
                text="내 컴퓨터 안전 폴더에 1초 주기로 실시간 저장 중입니다. 창을 최소화해도 계속 기록됩니다.",
                bg="#ECFDF5",
                fg="#047857",
            )
            self._btn_pause.configure(text="⏸️ 수집 일시정지 (금융·사생활)", state="normal")

        # 2) 누적 수집 시간 (5시간 기준 프로그레스)
        hrs = self.manager.total_labeled_survey_sec / 3600.0
        pct = min(100.0, (hrs / 5.0) * 100.0)
        self._lbl_hours.configure(text=f"완료된 데이터 수집 시간: {hrs:.2f}시간 / 5.0시간 ({pct:.1f}%)")
        self._prog_bar["value"] = pct

        stored = self.manager.list_stored_sessions(include_setup_test=False)
        done_sessions = [s for s in stored if not s["is_recording_now"]]
        unup_cnt = sum(1 for s in done_sessions if not s["cloud_uploaded"])
        up_cnt = sum(1 for s in done_sessions if s["cloud_uploaded"])

        if h_stat is None:
            self._lbl_live_app.configure(
                text=f"현재 상태: 대기 중 (수집 OFF)   |   로컬 보관 세션: 총 {len(done_sessions)}회"
            )
            self._lbl_survey_state.configure(
                text="현재 진행 중인 수집이 없습니다. 공부·작업·딴짓 시작 시 [🎯 데이터 수집 시작]을 눌러주세요!"
            )
            self._btn_start_survey.configure(state="normal")
            self._btn_finish_survey.configure(state="disabled")
        else:
            cnts = self.manager.get_live_row_counts()
            self._lbl_live_app.configure(
                text=(
                    f"감지 앱: {self.manager.current_front_app}  |  "
                    f"실시간 저장: 키보드 {cnts['keyboard']:,} · 마우스 {cnts['mouse']:,}건"
                )
            )
            el_m, el_s = divmod(int(h_stat["elapsed_sec"]), 60)
            nxt_m, nxt_s = divmod(int(h_stat["until_next_20m_sec"]), 60)
            if h_stat["remaining_sec"] is not None:
                rm_m, rm_s = divmod(int(h_stat["remaining_sec"]), 60)
                t_txt = f"경과 {el_m:02d}:{el_s:02d} / 남은 목표 {rm_m:02d}:{rm_s:02d}"
            else:
                t_txt = f"경과 {el_m:02d}:{el_s:02d}"
            self._lbl_survey_state.configure(
                text=(
                    f"⏱️ 수집 중: [{h_stat['topic_label']}] — {t_txt}  |  "
                    f"다음 20분 집중도 체크까지 {nxt_m:02d}:{nxt_s:02d} (완료 {h_stat['checkins_done_cnt']}회)"
                )
            )
            self._btn_start_survey.configure(state="disabled")
            self._btn_finish_survey.configure(state="normal")

        # 3) 데이터 관련 섹션 상태 갱신
        self._lbl_upload_state.configure(
            text=(
                f"📦 로컬 보관 세션: 총 {len(done_sessions)}건 "
                f"(미전송 {unup_cnt}건 · ☁️ 전송 완료 {up_cnt}건)  |  {self.uploader.last_status_msg}"
            )
        )

    # -----------------------------------------------------------------
    # 시스템 트레이 · 창 닫기 보호 · 안전 종료
    # -----------------------------------------------------------------

    def _init_optional_system_tray(self) -> None:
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
                pystray.MenuItem("⏹️ 지금 활동 종료", lambda _i, _m: self.root.after(0, self._on_click_finish_survey_early)),
                pystray.MenuItem("🚪 앱 완전 종료", lambda _i, _m: self.root.after(0, self._confirm_and_quit)),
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
        # 수집 진행 중 실수로 창 X 버튼을 눌렀을 때는 기록이 끊기지 않도록 최소화 숨김 처리
        if self.manager.is_running:
            self._hide_to_background()
            return
        self._confirm_and_quit()

    def _confirm_and_quit(self) -> None:
        self._restore_from_background()

        if self.manager.is_running:
            ans = messagebox.askyesnocancel(
                "현재 데이터 수집 진행 중",
                "현재 데이터 수집이 진행 중입니다!\n\n"
                "• [예(Yes)]: 지금 활동 완료 설문을 작성·저장하고 안전하게 종료하기 (권장)\n"
                "• [아니오(No)]: 설문 없이 현재까지 기록만 즉시 로컬에 저장하고 바로 종료하기\n"
                "• [취소(Cancel)]: 종료하지 않고 돌아가기",
                parent=self.root,
            )
            if ans is None:
                return
            if ans is True:
                self._trigger_post_survey_popup(by_timer=False)
                if self.manager.is_running:
                    # 완료 설문에서 [아직 안 끝났어요]를 누른 경우 종료 취소
                    return
            else:
                self.manager.stop_active_session_immediately(ended_by="user_quit_without_post_survey")

        unup_dirs = self.manager.get_unuploaded_completed_session_dirs(include_setup_test=False)
        if unup_dirs:
            quit_anyway = messagebox.askyesno(
                "미전송 로컬 데이터 안내",
                f"내 PC에 안전하게 저장되어 있으나 아직 클라우드로 전송하지 않은 세션이 {len(unup_dirs)}건 있습니다.\n\n"
                "• 내 개인 노트북이라면 지금 종료해도 데이터가 그대로 보존되어 다음에 전송할 수 있습니다.\n"
                "• ⚠️ 단, PC방 등 공용 PC라면 재부팅 시 로컬 파일이 초기화될 수 있으니 종료 전 클라우드 전송을 권장합니다.\n\n"
                "전송하지 않고 그대로 앱을 종료할까요?",
                parent=self.root,
            )
            if not quit_anyway:
                return
        else:
            if not messagebox.askyesno("앱 종료 확인", "데이터 수집기 앱을 종료할까요?", parent=self.root):
                return

        self._quit_app_completely()

    def _quit_app_completely(self) -> None:
        self._quitting = True
        try:
            if self.manager.is_running:
                self.manager.stop_active_session_immediately(ended_by="app_quit_saved")
        except Exception:
            pass
        self._save_user_settings()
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
        help="데이터 로컬 저장 및 설정 폴더 (생략 시 OS 표준 Application Support / LocalAppData 경로)",
    )
    args = parser.parse_args()
    app = StudyCollectorDesktopApp(storage_dir=args.storage_dir)
    app.run()


if __name__ == "__main__":
    main()

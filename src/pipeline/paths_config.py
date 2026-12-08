"""
공부시간 측정 AI 앱 (v2) — 4단 데이터 폴더 경로 및 참여자 식별 규칙 (paths_config.py)

표준 폴더 구조:
  data/
  ├── 1_압축파일/        (구글 드라이브 다운로드 투입구)
  ├── 2_raw_데이터/      (<참여자별명_기기ID>/<세션폴더>/ 또는 _연결테스트/)
  ├── 3_전처리_완료/     (<참여자별명_기기ID>/<세션폴더>/ 전처리 + 1차 규칙라벨 + AI 프롬프트)
  └── 4_ai_라벨링_완료/  (00_전체_AI라벨링_통합리포트.xlsx + <참여자별명_기기ID>/00_<별명>_데이터분석_리포트.xlsx)
"""

from __future__ import annotations

import os
import re
from typing import Any

PIPELINE_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.abspath(os.path.join(PIPELINE_DIR, ".."))
PROJECT_ROOT = os.path.abspath(os.path.join(SRC_DIR, ".."))

DATA_ROOT = os.path.join(PROJECT_ROOT, "data")
INBOX_ARCHIVES_DIR = os.path.join(DATA_ROOT, "1_압축파일")
RAW_DATA_DIR = os.path.join(DATA_ROOT, "2_raw_데이터")
PREPROCESSED_DIR = os.path.join(DATA_ROOT, "3_전처리_완료")
AI_LABELED_DIR = os.path.join(DATA_ROOT, "4_ai_라벨링_완료")

FAILED_ARCHIVES_DIR = os.path.join(INBOX_ARCHIVES_DIR, "_실패_보관함")
SETUP_TEST_SUBDIR = "_연결테스트"
SESSION_DETAIL_SUBDIR = "_세션별_원본_및_웹뷰"
MASTER_TRAINING_CSV_SUBDIR = "_학습용_통합_CSV"

GLOBAL_MASTER_XLSX_NAME = "00_전체_AI라벨링_통합리포트.xlsx"
DEFAULT_PRIVATE_PEM = os.path.join(PROJECT_ROOT, "models", "collector_master_private.pem")

_UNSAFE_PATH_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_DEVICE_ID_SUFFIX_RE = re.compile(r"^(?P<nick>.+)_(?P<dev>[0-9a-fA-F]{6,12})$")


def sanitize_name_token(raw: str, fallback: str = "익명참여자") -> str:
    cleaned = _UNSAFE_PATH_CHARS.sub("_", (raw or "").strip())
    cleaned = re.sub(r"\s+", "_", cleaned).strip("._ ")
    return cleaned[:48] if cleaned else fallback


def resolve_participant_folder_name(meta: dict[str, Any], fallback_folder_name: str = "") -> str:
    """
    동명이인 데이터 혼선 방지를 위해 `subject_nickname` + `device_id`(8자리 고유 해시)로
    표준 참여자 폴더명(예: `교통대Suhyoun_5a86e75b`)을 결정합니다.
    """
    nick = sanitize_name_token(str(meta.get("subject_nickname") or ""), fallback="")
    dev = sanitize_name_token(str(meta.get("device_id") or ""), fallback="").lower()

    if not nick and fallback_folder_name:
        # raw_YYYYMMDD_HHMMSS_<별명>_<작업> 형태에서 별명 추론 보조
        parts = fallback_folder_name.split("_")
        if len(parts) >= 4 and parts[0] == "raw":
            nick = sanitize_name_token(parts[3], fallback="익명참여자")
    if not nick:
        nick = "익명참여자"

    if dev and dev not in ("dev", "dev_unknown", "unknown", "none"):
        if nick.lower().endswith(f"_{dev}"):
            return nick
        return f"{nick}_{dev}"
    return nick


def extract_display_nickname(participant_folder_name: str) -> str:
    """`교통대Suhyoun_5a86e75b` -> `교통대Suhyoun` (엑셀 파일명 표시용 깔끔한 이름 추출)."""
    m = _DEVICE_ID_SUFFIX_RE.match(participant_folder_name.strip())
    if m:
        return m.group("nick")
    return participant_folder_name.strip() or "참여자"


def lock_down_permissions(target_dir: str) -> None:
    """복호화된 개인정보 폴더는 소유자 전용 권한(폴더 0700, 파일 0600)으로 보호합니다."""
    if os.name == "nt" or not os.path.exists(target_dir):
        return
    for root, dirs, files in os.walk(target_dir):
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
        for d in dirs:
            try:
                os.chmod(os.path.join(root, d), 0o700)
            except OSError:
                pass
        for fn in files:
            if fn.endswith(".py"):
                continue
            try:
                os.chmod(os.path.join(root, fn), 0o600)
            except OSError:
                pass

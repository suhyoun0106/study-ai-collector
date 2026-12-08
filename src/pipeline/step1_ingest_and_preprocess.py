#!/usr/bin/env python3
"""
================================================================================
▶️ [바로 실행 코드 — 터미널에 그대로 복붙하세요]
================================================================================
# 1) `data/1_압축파일/` 안의 모든 암호화 압축파일을 한 번에 처리 (성공한 원본 자동 삭제)
python3 "/Users/home(sh)/Desktop/프로젝트/Focus Analysis API/src/pipeline/step1_ingest_and_preprocess.py"

# 2) 특정 파일 1개(`Mac라벨링테스트.zip.enc`)만 지정해서 처리
python3 "/Users/home(sh)/Desktop/프로젝트/Focus Analysis API/src/pipeline/step1_ingest_and_preprocess.py" --file "data/1_압축파일/Mac라벨링테스트.zip.enc"

# 3) (테스트용) 원본 압축파일을 삭제하지 않고 유지하면서 처리
python3 "/Users/home(sh)/Desktop/프로젝트/Focus Analysis API/src/pipeline/step1_ingest_and_preprocess.py" --file "data/1_압축파일/Mac라벨링테스트.zip.enc" --keep-archives
================================================================================

🚀 [1단계 원클릭 파이프라인] step1_ingest_and_preprocess.py
   암호화 압축해제 -> 2_raw_데이터 -> 전처리 + 1단계 규칙 라벨링 -> 3_전처리_완료 -> 검증 후 원본 삭제

수행 작업 (단 1회 실행으로 일괄 완료):
  1) `data/1_압축파일/` (또는 `--file` 지정 파일)의 `.zip.enc` / 드라이브 묶음 `.zip` 자동 탐색
  2) 연구자 개인키(`models/collector_master_private.pem`)로 임시 격리 복호화 및 무결성 검증
  3) `subject_nickname`(+`device_id`) 기준으로 동명이인 혼선 없이 `data/2_raw_데이터/<참여자>/`에 저장
     (※ 5분 연결 테스트 `is_setup_test=true`는 `<참여자>/_연결테스트/`로 자동 분리)
  4) 즉시 4~30초 가변 행 전처리(127컬럼 Final / 92컬럼 Live) + 1단계 파이썬 규칙 라벨링(토큰 0) 수행
  5) **AI 토큰 85~90% 절감형 초압축 프롬프트**(`00_AI라벨링_요청_프롬프트.md`) 자동 생성:
     - 1단계에서 확정된 ~70~80% 행은 제외하고, 애매한 `★TARGET` 행과 앞뒤 ±2행 문맥만 추출
     - 127개 컬럼 대신 값이 0이 아닌 핵심 물리 지표 + 도메인/제목/설문만 1행 ~40토큰으로 압축
     - 22종 코드표·출력 JSON 규격은 파일 상단에 단 1회만 배치 (세션별 중복 토큰 제거)
     - AI가 경로만 받아도 바로 판독·저장·2단계 실행까지 끝낼 수 있도록 출력 경로와 후속 명령 자동 기재
  6) [Verify-then-Delete]: `2_raw_데이터` + `3_전처리_완료` 파일 생성이 100% 검증된 압축파일만 삭제
     (실패 시 절대 삭제하지 않고 `data/1_압축파일/_실패_보관함/`으로 안전 격리)
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import sys
import tempfile
from typing import Any
import zipfile

PIPELINE_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.abspath(os.path.join(PIPELINE_DIR, ".."))
COLLECTOR_DIR = os.path.join(SRC_DIR, "collector")
PREPROCESSOR_DIR = os.path.join(SRC_DIR, "preprocessor")

for _p in (SRC_DIR, COLLECTOR_DIR, PREPROCESSOR_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from crypto_tools import HAS_CRYPTOGRAPHY, decrypt_archive_to_raw_dir
from labeler.compact_prompt_packer import build_compact_prompt_markdown
from labeler.rule_labeler import label_session_rows_by_rules
from pipeline.paths_config import (
    DEFAULT_PRIVATE_PEM,
    FAILED_ARCHIVES_DIR,
    INBOX_ARCHIVES_DIR,
    PREPROCESSED_DIR,
    RAW_DATA_DIR,
    SETUP_TEST_SUBDIR,
    lock_down_permissions,
    resolve_participant_folder_name,
)
from raw_v2_preprocessor import (
    build_live_only_rows,
    process_single_session,
    write_csv_rows,
)

MAX_OUTER_ZIP_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024  # 2GB Zip-Bomb 방어 상한


def _read_csv_rows(path: str) -> list[dict[str, str]]:
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _safe_extract_outer_drive_zip(zip_path: str, dest_dir: str) -> list[str]:
    """구글 드라이브가 폴더째 묶어준 일반 .zip을 Zip-Slip 및 Zip-Bomb 방어 후 해제하여 내부 .zip.enc 목록을 반환합니다."""
    enc_paths: list[str] = []
    total_uncompressed = 0
    abs_dest = os.path.abspath(dest_dir)

    with zipfile.ZipFile(zip_path, mode="r") as zf:
        for member in zf.infolist():
            norm_name = os.path.normpath(member.filename)
            if norm_name.startswith("..") or os.path.isabs(norm_name):
                raise ValueError(f"안전하지 않은 ZIP 내부 경로 차단: {member.filename}")
            total_uncompressed += max(0, int(member.file_size))
            if total_uncompressed > MAX_OUTER_ZIP_UNCOMPRESSED_BYTES:
                raise ValueError("외부 ZIP 해제 용량 상한(2GB) 초과 차단")
            out_p = os.path.abspath(os.path.join(abs_dest, norm_name))
            if not (out_p == abs_dest or out_p.startswith(abs_dest + os.sep)):
                raise ValueError(f"ZIP 경로 이탈 차단: {member.filename}")
            zf.extract(member, path=abs_dest)
            if not member.is_dir() and norm_name.endswith(".zip.enc"):
                enc_paths.append(out_p)
    return sorted(enc_paths)


def _find_session_dirs_in_tree(root_dir: str) -> list[str]:
    found: list[str] = []
    for cur_root, subdirs, files in os.walk(root_dir):
        subdirs.sort()
        if "0_session_meta.json" in files:
            subdirs[:] = []
            found.append(cur_root)
    return sorted(found)


def _cache_participant_profile_if_present(participant_raw_root: str, meta: dict[str, Any]) -> None:
    prof: dict[str, Any] = {}
    for k, v in meta.items():
        if isinstance(v, dict) and any(t in k.lower() for t in ("profile", "initial_", "baseline", "onboarding")):
            for pk, pv in v.items():
                if pv not in ("", None, [], {}):
                    prof[str(pk)] = pv
    if not prof:
        return
    os.makedirs(participant_raw_root, exist_ok=True)
    cache_p = os.path.join(participant_raw_root, "_participant_profile.json")
    merged: dict[str, Any] = {}
    if os.path.isfile(cache_p):
        try:
            with open(cache_p, "r", encoding="utf-8") as f:
                old = json.load(f)
            if isinstance(old, dict):
                merged.update(old)
        except Exception:
            pass
    merged.update(prof)
    with open(cache_p, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)


def _preprocess_and_stage1_label_session(
    raw_session_dir: str,
    out_pre_session_dir: str,
) -> dict[str, Any]:
    """단일 원시 세션을 전처리하고 1단계 규칙 라벨링 및 AI 프롬프트 팩을 `out_pre_session_dir`에 생성·검증합니다."""
    master_rows = process_single_session(raw_session_dir)
    os.makedirs(out_pre_session_dir, exist_ok=True)

    fin_csv = os.path.join(out_pre_session_dir, "preprocessed_segments_final.csv")
    live_csv = os.path.join(out_pre_session_dir, "preprocessed_segments_live.csv")
    stage1_csv = os.path.join(out_pre_session_dir, "stage1_rule_labeled.csv")
    prompt_md_path = os.path.join(out_pre_session_dir, "ai_labeling_prompt_pack.md")
    status_json_path = os.path.join(out_pre_session_dir, "stage1_summary.json")

    if not master_rows:
        summary = {
            "session_dir_name": os.path.basename(raw_session_dir),
            "total_segments": 0,
            "rule_confirmed_cnt": 0,
            "needs_ai_review_cnt": 0,
            "excluded_zero_weight_cnt": 0,
        }
        with open(status_json_path, "w", encoding="utf-8") as sf:
            json.dump(summary, sf, ensure_ascii=False, indent=2)
        return summary

    live_rows = build_live_only_rows(master_rows)
    decisions = label_session_rows_by_rules(master_rows)
    prompt_md, ambig_cnt = build_compact_prompt_markdown(master_rows, decisions)

    stage1_rows: list[dict[str, str]] = []
    confirmed_cnt = 0
    zero_cnt = 0
    for m_row, d in zip(master_rows, decisions):
        s1 = dict(m_row)
        s1["stage1_rule_class"] = d.activity_class
        s1["stage1_rule_weight"] = d.sample_weight
        s1["stage1_needs_ai"] = "1" if d.needs_ai_review else "0"
        s1["stage1_rule_tag"] = d.rule_tag
        s1["uncertain_reason"] = d.uncertain_reason
        stage1_rows.append(s1)
        if d.sample_weight == "0.0":
            zero_cnt += 1
        elif not d.needs_ai_review:
            confirmed_cnt += 1

    write_csv_rows(fin_csv, master_rows)
    write_csv_rows(live_csv, live_rows)
    write_csv_rows(stage1_csv, stage1_rows)

    if prompt_md:
        with open(prompt_md_path, "w", encoding="utf-8") as pf:
            pf.write(prompt_md)
    elif os.path.isfile(prompt_md_path):
        os.remove(prompt_md_path)

    summary = {
        "session_dir_name": os.path.basename(raw_session_dir),
        "session_id": master_rows[0].get("session_id", ""),
        "total_segments": len(master_rows),
        "rule_confirmed_cnt": confirmed_cnt,
        "needs_ai_review_cnt": ambig_cnt,
        "excluded_zero_weight_cnt": zero_cnt,
    }
    with open(status_json_path, "w", encoding="utf-8") as sf:
        json.dump(summary, sf, ensure_ascii=False, indent=2)

    if not (os.path.isfile(fin_csv) and os.path.isfile(live_csv) and os.path.isfile(stage1_csv)):
        raise RuntimeError(f"전처리 산출물 검증 실패: {out_pre_session_dir}")

    return summary


def rebuild_participant_combined_prompt(participant_pre_dir: str) -> tuple[str, int, int]:
    """
    [토큰 최소화 통합 프롬프트 빌더]
    참여자 폴더 내 아직 `ai_decisions.json`이 없는 본 수집 세션들의 행을 하나로 모아
    `build_compact_prompt_markdown()`을 단 1회 호출합니다.
    - 22종 활동 코드표 및 JSON 출력 지시문은 맨 위에 딱 1번만 출력 (세션별 중복 토큰 0%)
    - AI가 바로 판독 후 저장할 경로와 2단계 최종 반영 명령까지 자동 명기
    반환값: `(combined_prompt_path, pending_session_count, target_row_count)`
    """
    if not os.path.isdir(participant_pre_dir):
        return ("", 0, 0)

    all_pending_rows: list[dict[str, str]] = []
    all_pending_decisions = []
    pending_session_names: list[str] = []
    total_rows_scanned = 0

    for entry in sorted(os.listdir(participant_pre_dir)):
        if entry.startswith((".", "_")):
            continue
        sdir = os.path.join(participant_pre_dir, entry)
        fin_csv = os.path.join(sdir, "preprocessed_segments_final.csv")
        ai_dec_p = os.path.join(sdir, "ai_decisions.json")
        if not (os.path.isdir(sdir) and os.path.isfile(fin_csv)):
            continue
        if os.path.isfile(ai_dec_p):
            continue

        rows = _read_csv_rows(fin_csv)
        if not rows:
            continue
        total_rows_scanned += len(rows)
        decs = label_session_rows_by_rules(rows)
        if any(d.needs_ai_review for d in decs):
            all_pending_rows.extend(rows)
            all_pending_decisions.extend(decs)
            pending_session_names.append(entry)

    combined_path = os.path.join(participant_pre_dir, "00_AI라벨링_요청_프롬프트.md")
    if all_pending_rows:
        compact_body, target_cnt = build_compact_prompt_markdown(
            all_pending_rows,
            all_pending_decisions,
            context_radius=2,
        )
        ai_dec_out = os.path.join(participant_pre_dir, "ai_decisions.json")
        meta_header = "\n".join(
            [
                f"<!-- AI_AUTO_LABELING_TASK | participant={os.path.basename(participant_pre_dir)} -->",
                "## 📌 AI 에이전트 작업 지시 (토큰 절감형 자동 라벨링)",
                f"- 대상 참여자 폴더: `{participant_pre_dir}`",
                f"- 판독 대기 세션({len(pending_session_names)}개): {', '.join(pending_session_names)}",
                f"- 전체 {total_rows_scanned}행 중 1단계 규칙 확정 제외, **`★TARGET` {target_cnt}행만 판독**하면 됩니다.",
                f"- **판독 결과 저장 경로**: `{ai_dec_out}` (아래 JSON 배열 형식 그대로 저장, 각 항목에 `ai_note` 한 줄 근거 포함 권장)",
                f'- **저장 후 즉시 실행 명령**: `python3 src/pipeline/step2_finalize_ai_labeling.py --target "{participant_pre_dir}"`',
                "",
                "---",
                "",
            ]
        )
        with open(combined_path, "w", encoding="utf-8") as out_f:
            out_f.write(meta_header + compact_body + "\n")
        return (combined_path, len(pending_session_names), target_cnt)

    if os.path.isfile(combined_path):
        os.remove(combined_path)
    return (combined_path, 0, 0)


def _ingest_single_enc_file(
    enc_path: str,
    private_pem_path: str,
    touched_participants: set[str],
) -> list[dict[str, Any]]:
    """단일 `.zip.enc`를 임시 폴더에 복호화 후 `2_raw_데이터` 안착 및 `3_전처리_완료` 생성까지 원자적으로 수행합니다."""
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="study_ai_dec_") as tmp_dir:
        decrypt_archive_to_raw_dir(enc_path, tmp_dir, private_pem_path)
        staged_sessions = _find_session_dirs_in_tree(tmp_dir)
        if not staged_sessions:
            raise ValueError(f"복호화된 압축파일 내부에 유효한 세션(0_session_meta.json)이 없습니다: {enc_path}")

        for st_sdir in staged_sessions:
            meta_p = os.path.join(st_sdir, "0_session_meta.json")
            with open(meta_p, "r", encoding="utf-8") as mf:
                meta = json.load(mf)

            session_folder_name = os.path.basename(st_sdir)
            participant_folder = resolve_participant_folder_name(meta, fallback_folder_name=session_folder_name)
            is_setup_test = bool(meta.get("is_setup_test", False))

            participant_raw_root = os.path.join(RAW_DATA_DIR, participant_folder)
            _cache_participant_profile_if_present(participant_raw_root, meta)

            if is_setup_test:
                dest_raw_dir = os.path.join(participant_raw_root, SETUP_TEST_SUBDIR, session_folder_name)
                dest_pre_dir = os.path.join(PREPROCESSED_DIR, participant_folder, SETUP_TEST_SUBDIR, session_folder_name)
            else:
                dest_raw_dir = os.path.join(participant_raw_root, session_folder_name)
                dest_pre_dir = os.path.join(PREPROCESSED_DIR, participant_folder, session_folder_name)

            os.makedirs(os.path.dirname(dest_raw_dir), exist_ok=True)
            if os.path.exists(dest_raw_dir):
                shutil.rmtree(dest_raw_dir)
            shutil.move(st_sdir, dest_raw_dir)
            lock_down_permissions(participant_raw_root)

            summary = _preprocess_and_stage1_label_session(dest_raw_dir, dest_pre_dir)
            lock_down_permissions(os.path.join(PREPROCESSED_DIR, participant_folder))
            touched_participants.add(participant_folder)
            results.append(
                {
                    "participant": participant_folder,
                    "session": session_folder_name,
                    "is_setup_test": is_setup_test,
                    **summary,
                }
            )
    return results


def _quarantine_failed_file(src_path: str) -> str:
    os.makedirs(FAILED_ARCHIVES_DIR, exist_ok=True)
    base = os.path.basename(src_path)
    dst = os.path.join(FAILED_ARCHIVES_DIR, base)
    idx = 1
    while os.path.exists(dst):
        dst = os.path.join(FAILED_ARCHIVES_DIR, f"{idx}_{base}")
        idx += 1
    shutil.move(src_path, dst)
    return dst


def _cleanup_empty_inbox_subdirs(inbox_dir: str) -> None:
    for root, _dirs, _files in os.walk(inbox_dir, topdown=False):
        if os.path.abspath(root) == os.path.abspath(inbox_dir):
            continue
        if os.path.abspath(root).startswith(os.path.abspath(FAILED_ARCHIVES_DIR)):
            continue
        entries = [e for e in os.listdir(root) if e != ".DS_Store"]
        if not entries:
            ds = os.path.join(root, ".DS_Store")
            if os.path.isfile(ds):
                try:
                    os.remove(ds)
                except OSError:
                    pass
            try:
                os.rmdir(root)
            except OSError:
                pass


def sync_unprocessed_raw_sessions(
    reprocess_all: bool = False,
    touched_participants: set[str] | None = None,
) -> list[dict[str, Any]]:
    """`2_raw_데이터/`에 이미 들어있는 세션 중 아직 `3_전처리_완료/`에 없거나 `--reprocess-raw` 요청된 세션을 동기화합니다."""
    synced: list[dict[str, Any]] = []
    if not os.path.isdir(RAW_DATA_DIR):
        return synced

    for p_folder in sorted(os.listdir(RAW_DATA_DIR)):
        if p_folder.startswith((".", "_")):
            continue
        p_raw_root = os.path.join(RAW_DATA_DIR, p_folder)
        if not os.path.isdir(p_raw_root):
            continue

        candidates: list[tuple[str, bool]] = []
        for entry in sorted(os.listdir(p_raw_root)):
            if entry == SETUP_TEST_SUBDIR and os.path.isdir(os.path.join(p_raw_root, entry)):
                conn_root = os.path.join(p_raw_root, entry)
                for c_entry in sorted(os.listdir(conn_root)):
                    c_sdir = os.path.join(conn_root, c_entry)
                    if os.path.isfile(os.path.join(c_sdir, "0_session_meta.json")):
                        candidates.append((c_sdir, True))
            elif not entry.startswith((".", "_")):
                sdir = os.path.join(p_raw_root, entry)
                if os.path.isfile(os.path.join(sdir, "0_session_meta.json")):
                    candidates.append((sdir, False))

        for raw_sdir, is_setup in candidates:
            sname = os.path.basename(raw_sdir)
            pre_sdir = (
                os.path.join(PREPROCESSED_DIR, p_folder, SETUP_TEST_SUBDIR, sname)
                if is_setup
                else os.path.join(PREPROCESSED_DIR, p_folder, sname)
            )
            stage1_csv = os.path.join(pre_sdir, "stage1_rule_labeled.csv")
            status_json = os.path.join(pre_sdir, "stage1_summary.json")
            if not reprocess_all and (os.path.isfile(stage1_csv) or os.path.isfile(status_json)):
                continue

            with open(os.path.join(raw_sdir, "0_session_meta.json"), "r", encoding="utf-8") as mf:
                _cache_participant_profile_if_present(p_raw_root, json.load(mf))

            summary = _preprocess_and_stage1_label_session(raw_sdir, pre_sdir)
            if touched_participants is not None:
                touched_participants.add(p_folder)
            synced.append(
                {
                    "participant": p_folder,
                    "session": sname,
                    "is_setup_test": is_setup,
                    **summary,
                }
            )
    return synced


def run_step1_pipeline(
    inbox_dir: str = INBOX_ARCHIVES_DIR,
    single_file: str = "",
    private_pem_path: str = DEFAULT_PRIVATE_PEM,
    keep_archives: bool = False,
    reprocess_raw: bool = False,
) -> dict[str, Any]:
    os.makedirs(inbox_dir, exist_ok=True)
    os.makedirs(RAW_DATA_DIR, exist_ok=True)
    os.makedirs(PREPROCESSED_DIR, exist_ok=True)

    direct_enc_files: list[str] = []
    outer_zip_files: list[str] = []

    if single_file:
        abs_f = os.path.abspath(single_file)
        if not os.path.isfile(abs_f):
            raise FileNotFoundError(f"지정한 압축파일을 찾을 수 없습니다: {abs_f}")
        if abs_f.endswith(".zip.enc"):
            direct_enc_files.append(abs_f)
        elif abs_f.lower().endswith(".zip"):
            outer_zip_files.append(abs_f)
        else:
            raise ValueError(f"지원하지 않는 파일 형식입니다 (.zip.enc 또는 .zip만 가능): {abs_f}")
    else:
        for root, dirs, files in os.walk(inbox_dir):
            dirs[:] = [d for d in sorted(dirs) if not d.startswith("_")]
            for fn in sorted(files):
                if fn.startswith(".") or fn.endswith(".py"):
                    continue
                full_p = os.path.join(root, fn)
                if fn.endswith(".zip.enc"):
                    direct_enc_files.append(full_p)
                elif fn.lower().endswith(".zip"):
                    outer_zip_files.append(full_p)

    if (direct_enc_files or outer_zip_files) and not HAS_CRYPTOGRAPHY:
        raise RuntimeError(
            "현재 실행한 Python 환경에 `cryptography` 패키지가 없습니다.\n"
            "원본 파일은 건드리지 않고 중단했습니다. 아래 명령으로 설치 후 다시 실행해 주세요:\n"
            "  pip install cryptography"
        )

    if (direct_enc_files or outer_zip_files) and not os.path.isfile(private_pem_path):
        raise FileNotFoundError(
            f"복호화용 연구자 개인키(.pem)를 찾을 수 없습니다: {private_pem_path}\n"
            "절대 압축파일을 삭제하지 않고 중단했습니다."
        )

    processed_sessions: list[dict[str, Any]] = []
    deleted_archives: list[str] = []
    quarantined_archives: list[tuple[str, str]] = []
    touched_participants: set[str] = set()

    for enc_p in direct_enc_files:
        try:
            res = _ingest_single_enc_file(enc_p, private_pem_path, touched_participants)
            processed_sessions.extend(res)
            if not keep_archives:
                os.remove(enc_p)
                deleted_archives.append(os.path.basename(enc_p))
        except Exception as exc:
            q_dst = _quarantine_failed_file(enc_p)
            quarantined_archives.append((os.path.basename(q_dst), str(exc)))

    for z_p in outer_zip_files:
        try:
            with tempfile.TemporaryDirectory(prefix="study_ai_outerzip_") as z_tmp:
                inner_encs = _safe_extract_outer_drive_zip(z_p, z_tmp)
                if not inner_encs:
                    raise ValueError("드라이브 .zip 내부에 복호화할 .zip.enc 파일이 없습니다.")
                for inner_enc in inner_encs:
                    res = _ingest_single_enc_file(inner_enc, private_pem_path, touched_participants)
                    processed_sessions.extend(res)
            if not keep_archives:
                os.remove(z_p)
                deleted_archives.append(os.path.basename(z_p))
        except Exception as exc:
            q_dst = _quarantine_failed_file(z_p)
            quarantined_archives.append((os.path.basename(q_dst), str(exc)))

    if not keep_archives and not single_file:
        _cleanup_empty_inbox_subdirs(inbox_dir)

    if not single_file or reprocess_raw:
        synced = sync_unprocessed_raw_sessions(
            reprocess_all=reprocess_raw,
            touched_participants=touched_participants,
        )
        processed_sessions.extend(synced)

    prompt_ready_participants: list[tuple[str, str, int, int]] = []
    for pf in sorted(touched_participants):
        p_pre = os.path.join(PREPROCESSED_DIR, pf)
        c_path, pend_sess, target_rows = rebuild_participant_combined_prompt(p_pre)
        prompt_ready_participants.append((pf, c_path, pend_sess, target_rows))

    return {
        "processed_sessions": processed_sessions,
        "deleted_archives": deleted_archives,
        "quarantined_archives": quarantined_archives,
        "prompt_ready_participants": prompt_ready_participants,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="1단계 원클릭 파이프라인: 1_압축파일 복호화 -> 2_raw_데이터 -> 3_전처리_완료(전처리+1차규칙+AI프롬프트) -> 원본 안전 삭제"
    )
    parser.add_argument("--file", default="", help="특정 암호화 파일 1개만 지정 실행 (생략 시 1_압축파일 전체 처리)")
    parser.add_argument("--inbox", default=INBOX_ARCHIVES_DIR, help="암호화 압축파일 투입 폴더 경로")
    parser.add_argument("--key", default=DEFAULT_PRIVATE_PEM, help="연구자 개인키(.pem) 경로")
    parser.add_argument("--keep-archives", action="store_true", help="처리 후에도 1_압축파일 원본을 삭제하지 않고 유지")
    parser.add_argument("--reprocess-raw", action="store_true", help="2_raw_데이터의 기존 세션들도 모두 강제 재전처리")
    args = parser.parse_args()

    report = run_step1_pipeline(
        inbox_dir=args.inbox,
        single_file=args.file,
        private_pem_path=args.key,
        keep_archives=args.keep_archives,
        reprocess_raw=args.reprocess_raw,
    )

    print("=" * 84)
    print("🚀 [1단계 파이프라인 완료] 복호화 · 전처리 · 1차 규칙 라벨링 · AI 초압축 프롬프트 생성")
    print("=" * 84)
    print(f"• 처리 완료 세션 수       : {len(report['processed_sessions'])}개")
    print(f"• 검증 후 삭제된 압축파일 : {len(report['deleted_archives'])}개 {report['deleted_archives']}")
    if report["quarantined_archives"]:
        print(f"⚠️ 실패 격리된 압축파일   : {len(report['quarantined_archives'])}개 (삭제 안 함 -> _실패_보관함/)")
        for fn, reason in report["quarantined_archives"]:
            print(f"   - {fn}: {reason}")

    for item in report["processed_sessions"]:
        tag = "[5분 연결테스트 분리]" if item["is_setup_test"] else "[본 수집]"
        print(
            f"  ✅ {tag} {item['participant']} / {item['session']} -> "
            f"총 {item['total_segments']}행 (1차 확정={item['rule_confirmed_cnt']}, "
            f"AI 판독대상={item['needs_ai_review_cnt']}, 제외0.0={item['excluded_zero_weight_cnt']})"
        )

    if report["prompt_ready_participants"]:
        print("-" * 84)
        print("🤖 다음 단계 (AI 채팅창에 아래 경로만 붙여넣으면 토큰 최소화 자동 라벨링이 시작됩니다):")
        for pf, c_path, pend_sess, target_rows in report["prompt_ready_participants"]:
            p_path = os.path.join(PREPROCESSED_DIR, pf)
            if target_rows > 0:
                print(
                    f'   • "{p_path}" 라벨링해줘\n'
                    f"     └─ 초압축 프롬프트({pend_sess}세션, ★TARGET {target_rows}행만 추출): {c_path}"
                )
            else:
                print(
                    f"   • [{pf}] 1단계 규칙으로 100% 확정 완료! (AI 토큰 0 소모)\n"
                    f'     └─ 바로 엑셀 생성: python3 src/pipeline/step2_finalize_ai_labeling.py --target "{p_path}"'
                )


if __name__ == "__main__":
    main()

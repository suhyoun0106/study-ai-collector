#!/usr/bin/env python3
"""
================================================================================
🤖 [2단계 AI 라벨링 확정 & 개인/전체 엑셀 생성기] step2_finalize_ai_labeling.py
================================================================================

수행 작업:
  1) `data/3_전처리_완료/<참여자폴더>/` (또는 지정한 `--target` 경로)의 본 수집 세션들을 읽습니다.
     - AI(또는 `--call-gemini-api`)가 생성한 `ai_decisions.json`이 있으면 1차 규칙 결과 위에 병합합니다.
     - 미확정 행이 0개인 세션은 1차 파이썬 규칙 확정 결과를 그대로 최종 확정합니다.
  2) `data/4_ai_라벨링_완료/`를 깔끔하게 정리·갱신합니다:
     - [참여자 폴더 상단 엑셀 1개]:
       `data/4_ai_라벨링_완료/<참여자명_ID>/00_<이름>_데이터분석_리포트.xlsx`
       (클래스별 물리 데이터 분석 + 세션별 요약 + 컬러 비교표 + 136컬럼 전체 피처 통합표)
     - [개별 세션 상세 보관]:
       `data/4_ai_라벨링_완료/<참여자명_ID>/_세션별_원본_및_웹뷰/<세션폴더>/`
       (`labeled_segments_final.csv`, `labeled_segments_live.csv`, `labeling_color_comparison.html`)
     - [최상단 전체 통합 엑셀 1개]:
       `data/4_ai_라벨링_완료/00_전체_AI라벨링_통합리포트.xlsx`
       (모든 참여자 현황 + 전체 22종 클래스 분석 + 전체 세션 요약 + 전체 AI 라벨링 컬러 비교표)
     - [앙상블 학습 직행용 마스터 CSV]:
       `data/4_ai_라벨링_완료/_학습용_통합_CSV/labeled_segments_final_all.csv` (105 X 피처 + Y/가중치)
       `data/4_ai_라벨링_완료/_학습용_통합_CSV/labeled_segments_live_all.csv`  (86 X 피처 + Y/가중치)

실행 방법:
  # 1) 특정 참여자(또는 세션) 폴더 반영 + 전체 통합 엑셀 자동 갱신
  python3 src/pipeline/step2_finalize_ai_labeling.py --target "data/3_전처리_완료/교통대Suhyoun_5a86e75b"

  # 2) 3_전처리_완료 전체 참여자 일괄 반영 + 전체 통합 엑셀 갱신
  python3 src/pipeline/step2_finalize_ai_labeling.py
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import sys
import unicodedata
from typing import Any

PIPELINE_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.abspath(os.path.join(PIPELINE_DIR, ".."))
PREPROCESSOR_DIR = os.path.join(SRC_DIR, "preprocessor")

for _p in (SRC_DIR, PREPROCESSOR_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from labeler.compact_prompt_packer import (
    load_ai_decisions_file,
    load_ai_notes_and_confidence_file,
)
from labeler.label_pipeline import run_labeling_on_rows
from labeler.visual_report_exporter import export_colored_xlsx_and_html
from pipeline.paths_config import (
    AI_LABELED_DIR,
    GLOBAL_MASTER_XLSX_NAME,
    MASTER_TRAINING_CSV_SUBDIR,
    PREPROCESSED_DIR,
    SESSION_DETAIL_SUBDIR,
    extract_display_nickname,
    lock_down_permissions,
)
from pipeline.step1_ingest_and_preprocess import rebuild_participant_combined_prompt
from pipeline.xlsx_multi_report_builder import (
    export_global_master_xlsx,
    export_participant_analysis_xlsx,
)
from raw_v2_preprocessor import write_csv_rows


def _read_csv(path: str) -> list[dict[str, str]]:
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _resolve_target_participants(target_path: str) -> list[str]:
    if not os.path.isdir(PREPROCESSED_DIR):
        return []
    if not target_path:
        return [
            d
            for d in sorted(os.listdir(PREPROCESSED_DIR))
            if os.path.isdir(os.path.join(PREPROCESSED_DIR, d)) and not d.startswith((".", "_"))
        ]

    abs_t = unicodedata.normalize("NFC", os.path.abspath(target_path))
    abs_pre_root = unicodedata.normalize("NFC", os.path.abspath(PREPROCESSED_DIR))
    if abs_t == abs_pre_root:
        return [
            d
            for d in sorted(os.listdir(PREPROCESSED_DIR))
            if os.path.isdir(os.path.join(PREPROCESSED_DIR, d)) and not d.startswith((".", "_"))
        ]
    if abs_t.startswith(abs_pre_root + os.sep):
        rel = os.path.relpath(abs_t, abs_pre_root)
        top_part = rel.split(os.sep)[0]
        if top_part and not top_part.startswith((".", "_")):
            # macOS NFD/NFC 차이로 인한 폴더명 불일치 방지: 디스크 상의 실제 폴더명으로 매칭
            for entry in os.listdir(PREPROCESSED_DIR):
                if unicodedata.normalize("NFC", entry) == top_part:
                    return [entry]
            return [top_part]
    raise ValueError(f"유효한 `data/3_전처리_완료` 하위 경로가 아닙니다: {target_path}")


def _finalize_single_participant(
    participant_folder: str,
    call_gemini_api: bool = False,
    gemini_model: str = "gemini-2.5-flash",
) -> dict[str, Any]:
    p_pre_dir = os.path.join(PREPROCESSED_DIR, participant_folder)
    p_out_dir = os.path.join(AI_LABELED_DIR, participant_folder)
    detail_root = os.path.join(p_out_dir, SESSION_DETAIL_SUBDIR)

    if not os.path.isdir(p_pre_dir):
        return {"participant": participant_folder, "sessions": 0, "rows": 0}

    # 참여자 폴더 상단에 놓인 통합 ai_decisions.json이 있으면 각 세션에서도 참조 가능하도록 로드
    part_ai_dec_path = os.path.join(p_pre_dir, "ai_decisions.json")
    part_overrides = load_ai_decisions_file(part_ai_dec_path) if os.path.isfile(part_ai_dec_path) else {}
    part_notes, part_confs = (
        load_ai_notes_and_confidence_file(part_ai_dec_path)
        if os.path.isfile(part_ai_dec_path)
        else ({}, {})
    )

    participant_final_rows: list[dict[str, str]] = []
    participant_live_rows: list[dict[str, str]] = []
    merged_notes: dict[tuple[str, str], str] = dict(part_notes)
    session_cnt = 0
    unresolved_total = 0

    for entry in sorted(os.listdir(p_pre_dir)):
        # _연결테스트 등 언더스코어/숨김 폴더는 본 학습·분석 리포트에서 자동 제외
        if entry.startswith((".", "_")):
            continue
        s_pre_dir = os.path.join(p_pre_dir, entry)
        fin_in = os.path.join(s_pre_dir, "preprocessed_segments_final.csv")
        live_in = os.path.join(s_pre_dir, "preprocessed_segments_live.csv")
        if not (os.path.isdir(s_pre_dir) and os.path.isfile(fin_in)):
            continue

        m_rows = _read_csv(fin_in)
        l_rows = _read_csv(live_in) if os.path.isfile(live_in) else None
        if not m_rows:
            continue

        sess_ai_dec = os.path.join(s_pre_dir, "ai_decisions.json")
        # 참여자 통합 ai_decisions.json이 있고 세션 개별 파일이 없으면 해당 세션분만 자동 분배 저장
        if not os.path.isfile(sess_ai_dec) and part_overrides:
            sid0 = m_rows[0].get("session_id", "")
            sub_recs = []
            for (k_sid, k_idx), (cls_c, w_s, rsn) in part_overrides.items():
                if k_sid == sid0:
                    rec_obj: dict[str, Any] = {
                        "session_id": k_sid,
                        "segment_idx": int(k_idx) if k_idx.isdigit() else k_idx,
                        "activity_class": cls_c,
                        "sample_weight": float(w_s),
                        "uncertain_reason": rsn,
                    }
                    if (k_sid, k_idx) in part_confs:
                        rec_obj["confidence"] = float(part_confs[(k_sid, k_idx)])
                    if (k_sid, k_idx) in part_notes:
                        rec_obj["ai_note"] = part_notes[(k_sid, k_idx)]
                    sub_recs.append(rec_obj)
            if sub_recs:
                with open(sess_ai_dec, "w", encoding="utf-8") as sf:
                    json.dump(sub_recs, sf, ensure_ascii=False, indent=2)

        _s1, lab_fin, lab_live, _pmd, s_notes, stats = run_labeling_on_rows(
            m_rows,
            live_rows=l_rows,
            ai_decisions_path=sess_ai_dec if os.path.isfile(sess_ai_dec) else "",
            call_gemini_api=call_gemini_api,
            gemini_model=gemini_model,
        )
        merged_notes.update(s_notes)
        unresolved_total += int(stats.get("unresolved_ambiguous", 0))

        s_out_dir = os.path.join(detail_root, entry)
        os.makedirs(s_out_dir, exist_ok=True)
        write_csv_rows(os.path.join(s_out_dir, "labeled_segments_final.csv"), lab_fin)
        write_csv_rows(os.path.join(s_out_dir, "labeled_segments_live.csv"), lab_live)
        if os.path.isfile(sess_ai_dec):
            shutil.copy2(sess_ai_dec, os.path.join(s_out_dir, "ai_decisions.json"))

        export_colored_xlsx_and_html(
            lab_fin,
            os.path.join(s_out_dir, "session_color_comparison.xlsx"),
            os.path.join(s_out_dir, "session_color_comparison.html"),
            ai_notes_map=merged_notes,
        )

        for r in lab_fin:
            r_tagged = dict(r)
            r_tagged["_participant_folder"] = participant_folder
            participant_final_rows.append(r_tagged)
        participant_live_rows.extend(lab_live)
        session_cnt += 1

    if not participant_final_rows:
        return {"participant": participant_folder, "sessions": 0, "rows": 0}

    os.makedirs(p_out_dir, exist_ok=True)
    # 이전 이름의 상단 .xlsx가 남아있다면 중복 노출 방지를 위해 정리 후 1개만 생성
    for old_fn in os.listdir(p_out_dir):
        if old_fn.endswith(".xlsx"):
            try:
                os.remove(os.path.join(p_out_dir, old_fn))
            except OSError:
                pass

    disp_nick = extract_display_nickname(participant_folder)
    part_xlsx_path = os.path.join(p_out_dir, f"00_{disp_nick}_데이터분석_리포트.xlsx")
    export_participant_analysis_xlsx(
        participant_folder=participant_folder,
        participant_rows=participant_final_rows,
        out_xlsx_path=part_xlsx_path,
        ai_notes_map=merged_notes,
    )

    # 개인 통합 CSV 및 노트 캐시도 _세션별_원본_및_웹뷰 내부에 보관 (폴더 상단에는 xlsx 1개만 깔끔하게 노출!)
    os.makedirs(detail_root, exist_ok=True)
    clean_fin_rows = [{k: v for k, v in r.items() if not k.startswith("_")} for r in participant_final_rows]
    write_csv_rows(os.path.join(detail_root, "_participant_final_all.csv"), clean_fin_rows)
    write_csv_rows(os.path.join(detail_root, "_participant_live_all.csv"), participant_live_rows)
    notes_serializable = {f"{k[0]}::{k[1]}": v for k, v in merged_notes.items()}
    with open(os.path.join(detail_root, "_ai_notes_cache.json"), "w", encoding="utf-8") as nf:
        json.dump(notes_serializable, nf, ensure_ascii=False, indent=2)

    rebuild_participant_combined_prompt(p_pre_dir)
    lock_down_permissions(p_out_dir)

    return {
        "participant": participant_folder,
        "sessions": session_cnt,
        "rows": len(participant_final_rows),
        "unresolved_ambiguous": unresolved_total,
        "participant_xlsx": part_xlsx_path,
    }


def rebuild_global_master_outputs() -> dict[str, Any]:
    """`data/4_ai_라벨링_완료/`에 존재하는 모든 참여자 결과를 모아 최상단 통합 엑셀 1개와 학습용 마스터 CSV를 갱신합니다."""
    os.makedirs(AI_LABELED_DIR, exist_ok=True)
    all_final_tagged: list[dict[str, str]] = []
    all_final_clean: list[dict[str, str]] = []
    all_live_clean: list[dict[str, str]] = []
    all_notes: dict[tuple[str, str], str] = {}
    participant_cnt = 0

    for p_folder in sorted(os.listdir(AI_LABELED_DIR)):
        if p_folder.startswith((".", "_")):
            continue
        p_dir = os.path.join(AI_LABELED_DIR, p_folder)
        if not os.path.isdir(p_dir):
            continue
        fin_p = os.path.join(p_dir, SESSION_DETAIL_SUBDIR, "_participant_final_all.csv")
        live_p = os.path.join(p_dir, SESSION_DETAIL_SUBDIR, "_participant_live_all.csv")
        notes_p = os.path.join(p_dir, SESSION_DETAIL_SUBDIR, "_ai_notes_cache.json")
        if not os.path.isfile(fin_p):
            continue

        f_rows = _read_csv(fin_p)
        l_rows = _read_csv(live_p) if os.path.isfile(live_p) else []
        if not f_rows:
            continue

        participant_cnt += 1
        all_final_clean.extend(f_rows)
        all_live_clean.extend(l_rows)
        for r in f_rows:
            rt = dict(r)
            rt["_participant_folder"] = p_folder
            all_final_tagged.append(rt)

        if os.path.isfile(notes_p):
            try:
                raw_n = json.load(open(notes_p, "r", encoding="utf-8"))
                for comp_k, v in raw_n.items():
                    if "::" in comp_k:
                        s_id, s_idx = comp_k.split("::", 1)
                        all_notes[(s_id, s_idx)] = str(v)
            except Exception:
                pass

    master_xlsx = os.path.join(AI_LABELED_DIR, GLOBAL_MASTER_XLSX_NAME)
    if not all_final_tagged:
        return {"participants": 0, "total_rows": 0, "master_xlsx": ""}

    export_global_master_xlsx(
        all_rows=all_final_tagged,
        out_xlsx_path=master_xlsx,
        ai_notes_map=all_notes,
    )

    train_csv_dir = os.path.join(AI_LABELED_DIR, MASTER_TRAINING_CSV_SUBDIR)
    os.makedirs(train_csv_dir, exist_ok=True)
    fin_master_csv = os.path.join(train_csv_dir, "labeled_segments_final_all.csv")
    live_master_csv = os.path.join(train_csv_dir, "labeled_segments_live_all.csv")
    write_csv_rows(fin_master_csv, all_final_clean)
    write_csv_rows(live_master_csv, all_live_clean)
    lock_down_permissions(train_csv_dir)
    try:
        if os.name != "nt":
            os.chmod(master_xlsx, 0o600)
    except OSError:
        pass

    return {
        "participants": participant_cnt,
        "total_rows": len(all_final_clean),
        "master_xlsx": master_xlsx,
        "final_csv": fin_master_csv,
        "live_csv": live_master_csv,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="2단계 AI 라벨링 확정 및 개인/전체 통합 분석 엑셀(.xlsx) 생성기"
    )
    parser.add_argument(
        "--target",
        default="",
        help="처리할 전처리 완료 폴더 경로 (예: data/3_전처리_완료/교통대Suhyoun_5a86e75b, 생략 시 전체)",
    )
    parser.add_argument("--call-gemini-api", action="store_true", help="미확정 구간에 대해 GEMINI_API_KEY 자동 호출")
    parser.add_argument("--gemini-model", default="gemini-2.5-flash", help="Gemini API 모델명")
    args = parser.parse_args()

    targets = _resolve_target_participants(args.target)
    part_reports = [
        _finalize_single_participant(
            pf,
            call_gemini_api=args.call_gemini_api,
            gemini_model=args.gemini_model,
        )
        for pf in targets
    ]
    global_rep = rebuild_global_master_outputs()

    print("=" * 80)
    print("🏆 [2단계 AI 라벨링 & 엑셀 리포트 생성 완료]")
    print("=" * 80)
    for pr in part_reports:
        if pr.get("rows", 0) > 0:
            print(
                f"  👤 [{pr['participant']}] {pr['sessions']}개 세션 ({pr['rows']}행, "
                f"미결 경계구간={pr['unresolved_ambiguous']}행)\n"
                f"     -> 개인 분석 엑셀: {pr['participant_xlsx']}"
            )
        else:
            print(f"  ℹ️ [{pr['participant']}] 본 수집 세션 없음 (연결테스트 전용이거나 비어 있음)")

    if global_rep.get("master_xlsx"):
        print("-" * 80)
        print(
            f"📊 [전체 통합 엑셀 갱신] 참여자 {global_rep['participants']}명 / 총 {global_rep['total_rows']}행\n"
            f"   -> 상단 통합 엑셀 : {global_rep['master_xlsx']}\n"
            f"   -> Final 학습 CSV : {global_rep['final_csv']}\n"
            f"   -> Live  학습 CSV : {global_rep['live_csv']}"
        )


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
공부시간 측정 AI 앱 (v2) — 오프라인 AI 데이터 라벨링 통합 파이프라인 (label_pipeline.py)

단계별 생성 출력물 (세션 폴더 내 저장 모드 `--save-in-session-dir` 기준):
  1) 전처리 파일:
     - `preprocessed_segments_final.csv` (마스터 127컬럼)
     - `preprocessed_segments_live.csv`  (실시간 무누수 92컬럼)
  2) 1차 파이썬 규칙 라벨링 + 전처리 합친 표:
     - `stage1_rule_labeled.csv` (전처리 127컬럼 + 1차 규칙 결과 5컬럼 = 132컬럼)
  3) 2차 AI 라벨링 완료 최종 학습 표:
     - `labeled_segments_final.csv` (`Model_Final` 학습 직행용)
     - `labeled_segments_live.csv`  (`Model_Live` 실시간 학습 직행용)
  4) 색상으로 확 구분되는 시각 비교표 (엑셀/넘버스 & 웹 브라우저):
     - `labeling_color_comparison.xlsx` (🟢1차확정 / 🔵AI승격 / 🟣AI교정 / 🟡과도기0.2 / ⚪제외0.0 배경색 시트 2종)
     - `labeling_color_comparison.html` (단계별 원클릭 필터 버튼 탑재 컬러 비교 웹표)
"""

from __future__ import annotations

import argparse
from collections import Counter
import csv
import os
import sys
from typing import Any

LABELER_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.abspath(os.path.join(LABELER_DIR, ".."))
PROJECT_ROOT = os.path.abspath(os.path.join(SRC_DIR, ".."))
PREPROCESSOR_DIR = os.path.join(SRC_DIR, "preprocessor")

for p in (SRC_DIR, PREPROCESSOR_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from labeler.compact_prompt_packer import (
    build_compact_prompt_markdown,
    call_gemini_api_for_prompt,
    load_ai_decisions_file,
    load_ai_notes_and_confidence_file,
)
from labeler.rule_labeler import label_session_rows_by_rules
from labeler.visual_report_exporter import export_colored_xlsx_and_html
from raw_v2_preprocessor import (
    build_live_only_rows,
    get_student_feature_columns,
    process_single_session,
    write_csv_rows,
)

DEFAULT_MASTER_IN = os.path.join(PROJECT_ROOT, "data", "processed", "segments_v2_all_sessions.csv")
DEFAULT_LIVE_IN = os.path.join(PROJECT_ROOT, "data", "processed", "segments_v2_live_only.csv")
DEFAULT_STAGE1_OUT = os.path.join(PROJECT_ROOT, "data", "processed", "stage1_rule_labeled.csv")
DEFAULT_FINAL_OUT = os.path.join(PROJECT_ROOT, "data", "processed", "labeled_segments_final.csv")
DEFAULT_LIVE_OUT = os.path.join(PROJECT_ROOT, "data", "processed", "labeled_segments_live.csv")
DEFAULT_XLSX_OUT = os.path.join(PROJECT_ROOT, "data", "processed", "labeling_color_comparison.xlsx")
DEFAULT_HTML_OUT = os.path.join(PROJECT_ROOT, "data", "processed", "labeling_color_comparison.html")
DEFAULT_PROMPT_OUT = os.path.join(PROJECT_ROOT, "data", "processed", "ai_labeling_prompt_pack.md")


def _read_csv(path: str) -> list[dict[str, str]]:
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def run_labeling_on_rows(
    master_rows: list[dict[str, str]],
    live_rows: list[dict[str, str]] | None = None,
    ai_decisions_path: str = "",
    call_gemini_api: bool = False,
    gemini_model: str = "gemini-2.5-flash",
) -> tuple[
    list[dict[str, str]],
    list[dict[str, str]],
    list[dict[str, str]],
    str,
    dict[tuple[str, str], str],
    dict[str, Any],
]:
    """
    마스터 전처리 행 리스트에 1차 규칙 라벨링 + 2차 AI 판독 병합을 수행하여
    `(stage1_rows, labeled_final_rows, labeled_live_rows, prompt_markdown, ai_notes_map, stats)`를 반환합니다.
    """
    if not master_rows:
        return ([], [], [], "", {}, {"total": 0})

    if live_rows is None:
        live_rows = build_live_only_rows(master_rows)

    rule_decisions = label_session_rows_by_rules(master_rows)
    prompt_md, ambig_cnt = build_compact_prompt_markdown(master_rows, rule_decisions)

    ai_overrides: dict[tuple[str, str], tuple[str, str, str]] = {}
    ai_notes_map: dict[tuple[str, str], str] = {}
    ai_conf_map: dict[tuple[str, str], str] = {}

    if ai_decisions_path and os.path.isfile(ai_decisions_path):
        ai_overrides.update(load_ai_decisions_file(ai_decisions_path))
        ai_notes_map, ai_conf_map = load_ai_notes_and_confidence_file(ai_decisions_path)
    elif call_gemini_api and prompt_md:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("--call-gemini-api 사용 시 환경변수 GEMINI_API_KEY가 필요합니다.")
        ai_overrides.update(call_gemini_api_for_prompt(prompt_md, api_key=api_key, model_name=gemini_model))

    stage1_rows: list[dict[str, str]] = []
    labeled_final: list[dict[str, str]] = []
    labeled_live: list[dict[str, str]] = []
    weight_counts: Counter[str] = Counter()
    class_counts: Counter[str] = Counter()
    source_counts: Counter[str] = Counter()
    ai_merged_cnt = 0
    ai_corrected_cnt = 0

    for idx, (m_row, d) in enumerate(zip(master_rows, rule_decisions)):
        # 1) 1차 파이썬 규칙 전용 합본 표 행 조립
        s1_copy = dict(m_row)
        s1_copy["stage1_rule_class"] = d.activity_class
        s1_copy["stage1_rule_weight"] = d.sample_weight
        s1_copy["stage1_needs_ai"] = "1" if d.needs_ai_review else "0"
        s1_copy["stage1_rule_tag"] = d.rule_tag
        s1_copy["uncertain_reason"] = d.uncertain_reason
        stage1_rows.append(s1_copy)

        # 2) 2차 AI 판독 병합 후 최종 행 조립
        key = (m_row.get("session_id", ""), m_row.get("segment_idx", ""))
        if key in ai_overrides:
            cls_c, w_s, rsn = ai_overrides[key]
            ai_merged_cnt += 1
            if cls_c != d.activity_class:
                lbl_src = "2차_AI교정"
                ai_corrected_cnt += 1
            elif w_s == "1.0":
                lbl_src = "2차_AI확정"
            else:
                lbl_src = "2차_AI과도기완충"
            conf_str = ai_conf_map.get(key, w_s)
        else:
            cls_c, w_s, rsn = d.activity_class, d.sample_weight, d.uncertain_reason
            if w_s == "0.0":
                lbl_src = "0차_제외(기억안남/오프라인)"
            elif not d.needs_ai_review:
                lbl_src = "1차_규칙확정"
            else:
                lbl_src = "1차_미확정대기"
            conf_str = "1.00" if w_s == "1.0" else ("0.00" if w_s == "0.0" else "")

        weight_counts[w_s] += 1
        source_counts[lbl_src] += 1
        if w_s != "0.0":
            class_counts[cls_c] += 1

        f_copy = dict(m_row)
        f_copy["stage1_rule_class"] = d.activity_class
        f_copy["stage1_rule_weight"] = d.sample_weight
        f_copy["stage1_needs_ai"] = "1" if d.needs_ai_review else "0"
        f_copy["stage1_rule_tag"] = d.rule_tag
        f_copy["label_source"] = lbl_src
        f_copy["ai_confidence"] = conf_str
        f_copy["activity_class"] = cls_c
        f_copy["sample_weight"] = w_s
        f_copy["uncertain_reason"] = rsn
        labeled_final.append(f_copy)

        l_base = dict(live_rows[idx]) if idx < len(live_rows) else build_live_only_rows([m_row])[0]
        l_base["activity_class"] = cls_c
        l_base["sample_weight"] = w_s
        l_base["uncertain_reason"] = rsn
        labeled_live.append(l_base)

    unresolved_ambig = sum(
        1
        for m_row, d in zip(master_rows, rule_decisions)
        if d.needs_ai_review and (m_row.get("session_id", ""), m_row.get("segment_idx", "")) not in ai_overrides
    )

    stats = {
        "total": len(master_rows),
        "weight_1_0": weight_counts["1.0"],
        "weight_0_2": weight_counts["0.2"],
        "weight_0_0": weight_counts["0.0"],
        "rule_ambiguous": ambig_cnt,
        "ai_merged": ai_merged_cnt,
        "ai_corrected": ai_corrected_cnt,
        "unresolved_ambiguous": unresolved_ambig,
        "source_distribution": dict(source_counts),
        "class_distribution": dict(class_counts.most_common()),
    }
    return stage1_rows, labeled_final, labeled_live, prompt_md, ai_notes_map, stats


def main() -> None:
    parser = argparse.ArgumentParser(
        description="오프라인 AI 데이터 라벨러 통합 파이프라인 (전처리 -> 1차 규칙표 -> 2차 AI 최종표 & 컬러비교표)"
    )
    parser.add_argument("--in", dest="in_csv", default=DEFAULT_MASTER_IN, help="입력 마스터 전처리 CSV 경로")
    parser.add_argument("--live-in", dest="live_in_csv", default=DEFAULT_LIVE_IN, help="입력 실시간 무누수 전처리 CSV 경로")
    parser.add_argument("--session-dir", default="", help="단일 원시 세션 폴더 경로 지정 (전처리 미수행 시 자동 전처리 포함)")
    parser.add_argument("--reprocess", action="store_true", help="--session-dir 사용 시 기존 전처리 CSV가 있어도 원시 로우데이터에서 30초 단위로 강제 재전처리")
    parser.add_argument("--save-in-session-dir", action="store_true", help="--session-dir 사용 시 모든 결과 표를 해당 폴더 안에 저장")
    parser.add_argument("--ai-decisions", default="", help="AI가 판독한 JSON/JSONL 응답 파일 경로 (생략 시 세션 폴더 내 ai_decisions.json 자동 감지)")
    parser.add_argument("--call-gemini-api", action="store_true", help="GEMINI_API_KEY로 미확정 구간 자동 배치 판독 수행")
    parser.add_argument("--gemini-model", default="gemini-2.5-flash", help="Gemini API 호출 시 모델명")
    parser.add_argument("--out-stage1", default=DEFAULT_STAGE1_OUT, help="1차 파이썬 규칙 라벨링 CSV 경로")
    parser.add_argument("--out-final", default=DEFAULT_FINAL_OUT, help="최종 Model_Final 학습용 CSV 경로")
    parser.add_argument("--out-live", default=DEFAULT_LIVE_OUT, help="최종 Model_Live 학습용 CSV 경로")
    parser.add_argument("--out-xlsx", default=DEFAULT_XLSX_OUT, help="색상 구분 엑셀(.xlsx) 비교표 저장 경로")
    parser.add_argument("--out-html", default=DEFAULT_HTML_OUT, help="색상 구분 웹(.html) 비교표 저장 경로")
    parser.add_argument("--out-prompt", default=DEFAULT_PROMPT_OUT, help="미확정 구간 초압축 AI 프롬프트 팩 저장 경로")
    args = parser.parse_args()

    ai_dec_path = args.ai_decisions
    if args.session_dir:
        sdir = os.path.abspath(args.session_dir)
        fin_pre_p = os.path.join(sdir, "preprocessed_segments_final.csv")
        live_pre_p = os.path.join(sdir, "preprocessed_segments_live.csv")
        if args.reprocess or not os.path.isfile(fin_pre_p):
            s_rows = process_single_session(sdir)
            l_rows = build_live_only_rows(s_rows)
            if args.save_in_session_dir:
                write_csv_rows(fin_pre_p, s_rows)
                write_csv_rows(live_pre_p, l_rows)
        else:
            s_rows = _read_csv(fin_pre_p)
            l_rows = _read_csv(live_pre_p) if os.path.isfile(live_pre_p) else build_live_only_rows(s_rows)

        if not ai_dec_path:
            auto_ai_p = os.path.join(sdir, "ai_decisions.json")
            if os.path.isfile(auto_ai_p):
                ai_dec_path = auto_ai_p

        if args.save_in_session_dir:
            out_stage1 = os.path.join(sdir, "stage1_rule_labeled.csv")
            out_final = os.path.join(sdir, "labeled_segments_final.csv")
            out_live = os.path.join(sdir, "labeled_segments_live.csv")
            out_xlsx = os.path.join(sdir, "labeling_color_comparison.xlsx")
            out_html = os.path.join(sdir, "labeling_color_comparison.html")
            out_prompt = os.path.join(sdir, "ai_labeling_prompt_pack.md")
        else:
            out_stage1 = args.out_stage1
            out_final = args.out_final
            out_live = args.out_live
            out_xlsx = args.out_xlsx
            out_html = args.out_html
            out_prompt = args.out_prompt
    else:
        if not os.path.isfile(args.in_csv):
            raise FileNotFoundError(f"입력 전처리 마스터 CSV를 찾을 수 없습니다: {args.in_csv}")
        s_rows = _read_csv(args.in_csv)
        l_rows = _read_csv(args.live_in_csv) if os.path.isfile(args.live_in_csv) else build_live_only_rows(s_rows)
        out_stage1 = args.out_stage1
        out_final = args.out_final
        out_live = args.out_live
        out_xlsx = args.out_xlsx
        out_html = args.out_html
        out_prompt = args.out_prompt

    stage1_rows, labeled_fin, labeled_live, prompt_md, ai_notes_map, stats = run_labeling_on_rows(
        s_rows,
        live_rows=l_rows,
        ai_decisions_path=ai_dec_path,
        call_gemini_api=args.call_gemini_api,
        gemini_model=args.gemini_model,
    )

    write_csv_rows(out_stage1, stage1_rows)
    write_csv_rows(out_final, labeled_fin)
    write_csv_rows(out_live, labeled_live)
    export_colored_xlsx_and_html(labeled_fin, out_xlsx, out_html, ai_notes_map=ai_notes_map)

    if prompt_md:
        os.makedirs(os.path.dirname(os.path.abspath(out_prompt)), exist_ok=True)
        with open(out_prompt, "w", encoding="utf-8") as pf:
            pf.write(prompt_md)

    fin_x_cnt = len(get_student_feature_columns(list(labeled_fin[0].keys()), mode="final")) if labeled_fin else 0
    live_x_cnt = len(get_student_feature_columns(list(labeled_live[0].keys()), mode="live")) if labeled_live else 0

    print("=" * 78)
    print(f"🏷️  [오프라인 AI 라벨링 파이프라인 완료] 총 {stats['total']}행 처리")
    print("=" * 78)
    print(
        f"• 가중치 분포   : 확정(1.0)={stats['weight_1_0']}행 | "
        f"과도기 완충(0.2)={stats['weight_0_2']}행 | 미반영(0.0)={stats['weight_0_0']}행"
    )
    print(f"• 판정 출처 분포: {stats['source_distribution']}")
    print(f"• 클래스 분포   : {stats['class_distribution']}")
    print(f"• [1단계] 1차 규칙 합본 CSV : {len(stage1_rows)}행 × {len(stage1_rows[0])}컬럼 -> {out_stage1}")
    print(f"• [2단계] Model_Final 학습표: {len(labeled_fin)}행 × {len(labeled_fin[0])}컬럼 (순수 X={fin_x_cnt}개) -> {out_final}")
    print(f"• [2단계] Model_Live 학습표 : {len(labeled_live)}행 × {len(labeled_live[0])}컬럼 (순수 X={live_x_cnt}개) -> {out_live}")
    print(f"• [컬러표] 엑셀(.xlsx) 저장 : {out_xlsx}")
    print(f"• [컬러표] 웹뷰(.html) 저장 : {out_html}")


if __name__ == "__main__":
    main()

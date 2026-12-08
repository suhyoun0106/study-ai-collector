"""
공부시간 측정 AI 앱 (v2) — 참여자별 데이터 분석 리포트 & 전체 통합 엑셀(.xlsx) 빌더 (xlsx_multi_report_builder.py)

외부 라이브러리 설치 없이 순수 Python 표준 라이브러리만으로 다중 시트 컬러 `.xlsx`를 생성합니다:
  1) 개인 폴더 상단 엑셀: `data/4_ai_라벨링_완료/<참여자명_ID>/00_<이름>_데이터분석_리포트.xlsx`
     - 시트 1: `1_라벨링_타임라인_핵심표` (시간·앱·탭 + 1차vs2차 비교/변경값 강조색 + 핵심 물리/문맥 피처 20종)
     - 시트 2: `2_클래스별_비중_분석` (대분류 3단 요약 + 22종 세부 클래스 시간 비중 내림차순·교정유입·대표앱)
     - 시트 3: `3_RLE_블록타임라인` (연속 동일 클래스 병합 압축 타임라인 — 사람 파악 및 AI 저토큰 분석용)
     - 시트 4: `4_KPI_교정오답_저확신` (집중 품질 KPI + 1차→2차 교정 오답노트 + 저확신/과도기 재검수 필터)
     - 시트 5: `5_세션별_수집요약` (세션별 총괄 지표·주력 활동·설문 요약)
     - 시트 6: `6_전체피처_통합표` (전처리 + 라벨링 전 컬럼 합본)
  2) 전체 폴더 최상단 엑셀: `data/4_ai_라벨링_완료/00_전체_AI라벨링_통합리포트.xlsx`
     - 시트 1: `1_참여자별_통합현황`
     - 시트 2: `2_전체_클래스별_비중`
     - 시트 3: `3_전체_KPI_교정오답_저확신`
     - 시트 4: `4_전체_세션별_요약`
     - 시트 5: `5_전체_라벨링_타임라인`
"""

from __future__ import annotations

from collections import Counter, defaultdict
import os
import statistics
from typing import Any
from xml.sax.saxutils import escape as xml_escape
import zipfile

from labeler.class_schema import ACTIVITY_CLASSES_22, CLASS_INFO_MAP
from labeler.visual_report_exporter import (
    _build_sheet_xml,
    _build_styles_xml,
    _cls_ko,
    classify_row_visual_style,
)
from pipeline.paths_config import extract_display_nickname


_RULE_TAG_KO: dict[str, str] = {
    "step1_long_offline_idle_gate": "장기 자리이탈 게이트(제외)",
    "step1_survey_dont_remember": "사후설문 기억안남(제외)",
    "step2_doc_fast_writing": "문서 연속 작성",
    "step2_doc_deep_editing": "문서 숙고·퇴고",
    "step2_doc_reading": "문서 정독",
    "step2_doc_workspace_prep": "문서 작업 준비",
    "step2_ide_continuous_coding": "IDE 연속 코딩",
    "step2_ai_ide_natural_prompt": "AI 통합 IDE 자연어 프롬프트",
    "step2_ide_code_review": "IDE 코드·AI산출물 검토",
    "step2_ide_debug": "IDE 디버그·실행 검증",
    "step2_ide_wait": "IDE AI·처리 대기(R2)",
    "step2_term_build_wait": "터미널 빌드·연산 대기(R2)",
    "step2_idle_system_ai_wait": "AI·작업 처리 대기(R2)",
    "step2_ai_app_wait": "AI 앱 응답 대기(R2)",
    "step2_browser_ai_wait": "웹 AI 응답 대기(R2)",
    "step2_hopping_ai_wait": "AI·처리 대기 중 창 왕복(R2)",
    "step2_browser_tech_research_reading": "학술·기술문서 탐색·정독(C6)",
    "step2_browser_paste_converged_research": "웹 탐색 후 복붙 수렴(C6)",
    "step2_term_exec_verify": "터미널 실행·검증",
    "step2_system_prep": "시스템 환경 정리",
    "step2_idle_d8_away": "무입력 자리 이탈",
    "step2_idle_nonwork_d8": "비업무 무입력",
    "step2_browser_shopping_d3": "쇼핑 사이트 확정",
    "step2_browser_sns_d4": "SNS 피드 확정",
    "step2_browser_shorts_d2": "숏폼 시청 확정",
    "step2_browser_webtoon_d5": "웹툰 확정",
    "step2_browser_video_d6": "엔터 영상 확정",
    "step2_browser_lecture_c7": "강의·세미나 확정",
    "step2_browser_ai_c4": "웹 AI 협업 확정",
    "step2_messenger_d1": "사적 메신저 확정",
    "step2_visual_c3": "발표·시각자료 제작",
    "step3_browser_title_review_needed": "브라우저 제목·문맥 검토(C6 vs D3)",
    "step3_browser_video_browse": "브라우저 영상 탐색(BGM/강의/엔터 구분)",
    "step3_ide_ambig": "IDE 모호 구간(협업/조립/대기 구분)",
    "step3_ide_wait_fidget_or_review": "IDE AI 대기 조작 vs 산출물 검토",
    "step3_browser_ai_fidget_wait_or_read": "웹 AI 대기 조작 vs 답변 읽기",
    "step3_ai_app_fidget_wait_or_read": "AI 앱 대기 조작 vs 답변 읽기",
    "step3_ide_korean_prompt_or_doc": "IDE 한글 입력(AI 프롬프트/문서)",
    "step3_ambig_idle_c8_d8": "무입력 경계(깊은 사고 vs 이탈)",
    "step3_hopping_ai_wait_or_prep": "잦은 창 전환(AI 대기 vs 작업 준비)",
    "step3_hopping_prep_or_wait": "잦은 창 전환(작업 준비 vs 대기)",
    "step3_hopping_surfing": "잦은 창 전환(웹 서핑 vs 준비)",
    "step4_unknown_app": "미등록 앱 검토 필요",
}


def _rule_tag_ko(tag: str) -> str:
    t = (tag or "").strip()
    if not t:
        return "-"
    ko = _RULE_TAG_KO.get(t)
    return f"{ko} ({t})" if ko else t


def _fmt_mmss(sec: float) -> str:
    s = max(0, int(round(sec)))
    m, r = divmod(s, 60)
    return f"{m:02d}:{r:02d}"


def _cat_ko(cat: str) -> str:
    return {
        "Study": "본업 몰입",
        "Prep": "작업 준비·처리 대기",
        "Distract": "이탈·산만",
    }.get(cat, cat)


def _cls_cat(cls_code: str) -> str:
    code = (cls_code or "").strip().upper()
    if code not in CLASS_INFO_MAP:
        return "Other"
    if code.startswith(("C", "X")):
        return "Study"
    if code.startswith("R"):
        return "Prep"
    if code.startswith("D"):
        return "Distract"
    return "Other"


def _pretty_app_name(app_name: str) -> str:
    a = (app_name or "").strip()
    if a == "Code":
        return "VS Code"
    return a


def _fval(row: dict[str, str], key: str) -> float | None:
    raw = (row.get(key) or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _fstr(row: dict[str, str], key: str, digits: int = 1, default: str = "0") -> str:
    v = _fval(row, key)
    if v is None:
        return default
    if digits == 0:
        return str(int(round(v)))
    return f"{v:.{digits}f}"


def _mean_str(vals: list[float], digits: int = 1) -> str:
    return f"{statistics.fmean(vals):.{digits}f}" if vals else "0.0"


def _media_state_str(row: dict[str, str]) -> str:
    av = (row.get("media_audio_video_on") or "").strip()
    aud = (row.get("audio_output_on") or "").strip()
    vid = (row.get("video_decoder_on") or "").strip()
    if av == "1" or (aud == "1" and vid == "1"):
        return "영상+오디오"
    if aud == "1" and vid != "1":
        return "BGM만재생"
    if vid == "1":
        return "무음영상"
    return "무음"


def _tab_summary_str(row: dict[str, str]) -> str:
    title = (row.get("teacher_sanitized_title") or "").strip()
    dom = (row.get("teacher_all_domains_in_seg") or row.get("teacher_url_domain") or "").strip()
    if title and dom:
        return f"{title} | {dom}"
    return title or dom or "-"


def _write_multisheet_xlsx(
    out_xlsx_path: str,
    sheets: list[tuple[Any, ...]],
) -> None:
    """`sheets = [(title, headers, styled_rows, col_widths[, cell_style_overrides]), ...]`를 네이티브 `.xlsx`로 저장합니다."""
    if not sheets:
        return
    os.makedirs(os.path.dirname(os.path.abspath(out_xlsx_path)), exist_ok=True)

    override_parts = [
        '  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
    ]
    sheet_tags = []
    wb_rel_tags = []

    for idx, item in enumerate(sheets, start=1):
        title = item[0]
        safe_title = xml_escape(str(title)[:31])
        override_parts.append(
            f'  <Override PartName="/xl/worksheets/sheet{idx}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
        sheet_tags.append(f'    <sheet name="{safe_title}" sheetId="{idx}" r:id="rId{idx}"/>')
        wb_rel_tags.append(
            f'  <Relationship Id="rId{idx}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{idx}.xml"/>'
        )

    styles_rid = len(sheets) + 1
    wb_rel_tags.append(
        f'  <Relationship Id="rId{styles_rid}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
    )

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        '  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
        '  <Default Extension="xml" ContentType="application/xml"/>\n'
        + "\n".join(override_parts)
        + "\n</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        '  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>\n'
        "</Relationships>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"\n'
        '          xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">\n'
        "  <sheets>\n"
        + "\n".join(sheet_tags)
        + "\n  </sheets>\n</workbook>"
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        + "\n".join(wb_rel_tags)
        + "\n</Relationships>"
    )

    with zipfile.ZipFile(out_xlsx_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/styles.xml", _build_styles_xml())
        for idx, item in enumerate(sheets, start=1):
            headers = item[1]
            s_rows = item[2]
            widths = item[3]
            cell_overrides = item[4] if len(item) >= 5 else None
            zf.writestr(
                f"xl/worksheets/sheet{idx}.xml",
                _build_sheet_xml(headers, s_rows, widths, cell_style_overrides=cell_overrides),
            )


# ==============================================================================
# 1. 메인 시트: 사람 검수용 라벨링 타임라인 핵심표 (1차 vs 2차 강조 + 핵심 피처 20종)
# ==============================================================================
def _build_color_comparison_rows(
    rows: list[dict[str, str]],
    ai_notes_map: dict[tuple[str, str], str],
    include_participant_col: bool,
) -> tuple[list[str], list[float], list[tuple[int, list[str]]], dict[tuple[int, int], int]]:
    prefix_headers = ["참여자 폴더"] if include_participant_col else []
    prefix_widths = [20.0] if include_participant_col else []

    headers = prefix_headers + [
        # [A] 시간·앱·탭 (6열)
        "세션 ID",
        "행번호",
        "시간 구간(분:초)",
        "행동 길이(초)",
        "활성 앱 (그룹)",
        "활성 탭 / 창 제목 · 도메인",
        # [B] 1차 규칙 vs 2차 AI 비교 (7열)
        "1차 라벨링 결과",
        "1차 확신값",
        "1차 규칙 판정 근거",
        "2차 변경 여부",
        "2차 최종 라벨링",
        "2차 확신도 (가중치)",
        "2차 판정 사유 / 불확실 사유",
        # [C] 핵심 물리·문맥 피처 20종
        "활성비율(%)",
        "타수(KPM)",
        "한글(%)",
        "코드기호(%)",
        "삭제비율(%)",
        "복붙(/분)",
        "순수클릭(/분)",
        "드래그(/분)",
        "마우스이동(px/분)",
        "하향스크롤(px/분)",
        "상향스크롤(%)",
        "I-Beam체류(%)",
        "연속무입력(초)",
        "3초내복귀",
        "복귀후창이탈",
        "마우스우선복귀",
        "창전환(/분)",
        "직전15분본업(%)",
        "미디어/BGM",
        "동적부하",
    ]
    widths = prefix_widths + [
        # [A]
        28.0, 8.0, 14.0, 11.0, 20.0, 38.0,
        # [B]
        23.0, 10.0, 30.0, 22.0, 24.0, 16.0, 44.0,
        # [C] 20 features
        11.0, 10.0, 9.0, 11.0, 11.0, 10.0, 11.0, 10.0, 14.0, 14.0,
        11.0, 12.0, 12.0, 10.0, 11.0, 12.0, 10.0, 13.0, 12.0, 9.0,
    ]

    final_cls_col_idx = len(prefix_headers) + 10  # "2차 최종 라벨링" 컬럼 인덱스
    change_badge_col_idx = len(prefix_headers) + 9  # "2차 변경 여부" 컬럼 인덱스

    out: list[tuple[int, list[str]]] = []
    cell_overrides: dict[tuple[int, int], int] = {}

    for row_idx, r in enumerate(rows):
        style_id, badge_txt, _css = classify_row_visual_style(r)
        sid = r.get("session_id", "")
        sidx = r.get("segment_idx", "0")
        t0 = float(r.get("seg_start_sec") or 0.0)
        t1 = float(r.get("seg_end_sec") or 0.0)
        span_mmss = f"{_fmt_mmss(t0)}~{_fmt_mmss(t1)}"

        app_name = (r.get("app_name") or "").strip()
        app_grp = (r.get("app_group_tag") or "").strip()
        app_disp = f"{app_name} ({app_grp})" if app_grp else app_name

        s1_c = (r.get("stage1_rule_class") or "").strip()
        s1_w = (r.get("stage1_rule_weight") or "").strip()
        s1_tag = _rule_tag_ko(r.get("stage1_rule_tag", ""))
        fin_c = (r.get("activity_class") or "").strip()
        fin_w = (r.get("sample_weight") or "").strip()
        ai_conf = (r.get("ai_confidence") or "").strip()
        src = (r.get("label_source") or "").strip()

        is_changed = bool(src.startswith("2차_AI") and s1_c and fin_c and s1_c != fin_c)
        if is_changed:
            # 1차와 2차 값이 바뀐 행은 최종 라벨 셀을 진한 로즈핑크(style 7)로 별도 강조
            cell_overrides[(row_idx, final_cls_col_idx)] = 7
            cell_overrides[(row_idx, change_badge_col_idx)] = 7

        conf_disp = f"{ai_conf} (w={fin_w})" if ai_conf else f"- (w={fin_w})"

        note = ai_notes_map.get((sid, sidx), "").strip()
        rsn = (r.get("uncertain_reason") or "").strip()
        gap_ans = (r.get("teacher_gap_label") or "").strip()
        reason_parts: list[str] = []
        if note:
            reason_parts.append(note)
        elif src == "1차_규칙확정":
            reason_parts.append("1차 규칙 확정(변경 없음)")
        if rsn:
            reason_parts.append(f"[불확실:{rsn}]")
        if gap_ans and not note:
            reason_parts.append(f"[구간:{gap_ans}]")

        copy_paste = (_fval(r, "primary_copy_per_min") or 0.0) + (_fval(r, "primary_paste_per_min") or 0.0)
        del_pct = (_fval(r, "del_ratio") or 0.0)
        del_disp = f"{del_pct * 100.0:.1f}" if 0 < del_pct <= 1.0 else f"{del_pct:.1f}"

        prefix = [r.get("_participant_folder", "")] if include_participant_col else []
        out.append(
            (
                style_id,
                prefix
                + [
                    sid,
                    sidx,
                    span_mmss,
                    _fstr(r, "segment_duration_sec", 1),
                    app_disp,
                    _tab_summary_str(r),
                    _cls_ko(s1_c),
                    s1_w,
                    s1_tag,
                    badge_txt,
                    f"★ {_cls_ko(fin_c)}" if is_changed else _cls_ko(fin_c),
                    conf_disp,
                    " ".join(reason_parts) or "-",
                    # 핵심 물리·문맥 피처 20종
                    _fstr(r, "active_sec_ratio", 1),
                    _fstr(r, "kpm", 1),
                    _fstr(r, "korean_key_ratio", 1),
                    _fstr(r, "code_sym_ratio", 1),
                    del_disp,
                    f"{copy_paste:.1f}",
                    _fstr(r, "pure_click_per_min", 1),
                    _fstr(r, "phys_drag_per_min", 1),
                    _fstr(r, "mouse_path_px_per_min", 0),
                    _fstr(r, "active_down_scroll_px_per_min", 0),
                    _fstr(r, "up_scroll_ratio", 1),
                    _fstr(r, "ibeam_dwell_sec_ratio", 1),
                    _fstr(r, "total_idle_run_sec", 1),
                    "Y" if (r.get("resume_3s_immediate") or "").strip() == "1" else "-",
                    "Y" if (r.get("post_idle_left_work_app") or "").strip() == "1" else "-",
                    "Y" if (r.get("post_idle_mouse_first_flag") or "").strip() == "1" else "-",
                    _fstr(r, "window_switches_per_min", 1),
                    _fstr(r, "prev_15m_work_active_ratio", 1, default="-"),
                    _media_state_str(r),
                    "ON" if (r.get("sys_dynamic_load_on") or "").strip() == "1" else "-",
                ],
            )
        )
    return headers, widths, out, cell_overrides


# ==============================================================================
# 2. 클래스별 비중 분석 시트 (대분류 3단 요약 + 22종 세부 비중 내림차순)
# ==============================================================================
def _build_class_distribution_sheet(
    rows: list[dict[str, str]],
) -> tuple[list[str], list[float], list[tuple[int, list[str]]]]:
    headers = [
        "구분 / 활동 클래스 (한글)",
        "대분류",
        "누적 시간(분)",
        "시간 비중(%)",
        "행 수",
        "확정(1.0)",
        "과도기(0.2)",
        "AI교정 유입",
        "평균 확신도",
        "평균 KPM",
        "평균 클릭/분",
        "평균 스크롤px/분",
        "평균 무입력(초)",
        "대표 앱 · 도메인",
    ]
    widths = [26.0, 12.0, 13.0, 12.0, 9.0, 10.0, 10.0, 11.0, 11.0, 10.0, 11.0, 14.0, 13.0, 32.0]

    valid_rows = [r for r in rows if r.get("sample_weight") != "0.0" and r.get("gate_long_offline_idle") != "1"]
    total_valid_sec = max(1e-6, sum(float(r.get("segment_duration_sec") or 0.0) for r in valid_rows))

    styled: list[tuple[int, list[str]]] = []

    # [상단] 대분류 3단 요약
    styled.append((8, ["■ 대분류별 시간 비중 요약"] + [""] * (len(headers) - 1)))
    for cat_key, st_id in (("Study", 2), ("Prep", 3), ("Distract", 5)):
        c_rows = [r for r in valid_rows if _cls_cat(r.get("activity_class", "")) == cat_key]
        c_sec = sum(float(r.get("segment_duration_sec") or 0.0) for r in c_rows)
        pct = 100.0 * c_sec / total_valid_sec if valid_rows else 0.0
        w1 = sum(1 for r in c_rows if r.get("sample_weight") == "1.0")
        w02 = sum(1 for r in c_rows if r.get("sample_weight") == "0.2")
        ai_in = sum(1 for r in c_rows if (r.get("label_source") or "").startswith("2차_AI교정"))
        confs = [v for r in c_rows if (v := _fval(r, "ai_confidence")) is not None]
        kpms = [v for r in c_rows if (v := _fval(r, "kpm")) is not None]
        clicks = [v for r in c_rows if (v := _fval(r, "pure_click_per_min")) is not None]
        scrolls = [v for r in c_rows if (v := _fval(r, "active_down_scroll_px_per_min")) is not None]
        idles = [v for r in c_rows if (v := _fval(r, "total_idle_run_sec")) is not None]
        apps = Counter(_pretty_app_name(r.get("app_name") or "") for r in c_rows if (r.get("app_name") or "").strip())
        top_apps = ", ".join(a for a, _ in apps.most_common(3)) or "-"
        styled.append(
            (
                st_id,
                [
                    f"[{_cat_ko(cat_key)}] 합계",
                    cat_key,
                    f"{c_sec / 60.0:.1f}",
                    f"{pct:.1f}%",
                    str(len(c_rows)),
                    str(w1),
                    str(w02),
                    str(ai_in),
                    _mean_str(confs, 2),
                    _mean_str(kpms, 1),
                    _mean_str(clicks, 1),
                    _mean_str(scrolls, 0),
                    _mean_str(idles, 1),
                    top_apps,
                ],
            )
        )

    # 전체 합계 행
    tot_w1 = sum(1 for r in valid_rows if r.get("sample_weight") == "1.0")
    tot_w02 = sum(1 for r in valid_rows if r.get("sample_weight") == "0.2")
    tot_ai = sum(1 for r in valid_rows if (r.get("label_source") or "").startswith("2차_AI교정"))
    styled.append(
        (
            6,
            [
                "전체 유효 합계",
                "ALL",
                f"{total_valid_sec / 60.0:.1f}" if valid_rows else "0.0",
                "100.0%" if valid_rows else "0.0%",
                str(len(valid_rows)),
                str(tot_w1),
                str(tot_w02),
                str(tot_ai),
                _mean_str([v for r in valid_rows if (v := _fval(r, "ai_confidence")) is not None], 2),
                _mean_str([v for r in valid_rows if (v := _fval(r, "kpm")) is not None], 1),
                _mean_str([v for r in valid_rows if (v := _fval(r, "pure_click_per_min")) is not None], 1),
                _mean_str([v for r in valid_rows if (v := _fval(r, "active_down_scroll_px_per_min")) is not None], 0),
                _mean_str([v for r in valid_rows if (v := _fval(r, "total_idle_run_sec")) is not None], 1),
                "-",
            ],
        )
    )

    styled.append((0, [""] * len(headers)))
    styled.append((8, ["■ 20종 세부 클래스별 비중 (시간 비중 내림차순)"] + [""] * (len(headers) - 1)))

    by_cls: dict[str, list[dict[str, str]]] = defaultdict(list)
    for r in valid_rows:
        by_cls[r.get("activity_class", "")].append(r)

    ranked = sorted(
        [(c, by_cls[c]) for c in ACTIVITY_CLASSES_22 if by_cls.get(c)],
        key=lambda item: sum(float(r.get("segment_duration_sec") or 0.0) for r in item[1]),
        reverse=True,
    )

    for cls_code, c_rows in ranked:
        c_sec = sum(float(r.get("segment_duration_sec") or 0.0) for r in c_rows)
        pct = 100.0 * c_sec / total_valid_sec
        w1 = sum(1 for r in c_rows if r.get("sample_weight") == "1.0")
        w02 = sum(1 for r in c_rows if r.get("sample_weight") == "0.2")
        ai_in = sum(1 for r in c_rows if (r.get("label_source") or "").startswith("2차_AI교정"))

        confs = [v for r in c_rows if (v := _fval(r, "ai_confidence")) is not None]
        kpms = [v for r in c_rows if (v := _fval(r, "kpm")) is not None]
        clicks = [v for r in c_rows if (v := _fval(r, "pure_click_per_min")) is not None]
        scrolls = [v for r in c_rows if (v := _fval(r, "active_down_scroll_px_per_min")) is not None]
        idles = [v for r in c_rows if (v := _fval(r, "total_idle_run_sec")) is not None]

        apps = Counter(_pretty_app_name(r.get("app_name") or "") for r in c_rows if (r.get("app_name") or "").strip())
        doms = Counter(
            (r.get("teacher_url_domain") or "").strip()
            for r in c_rows
            if (r.get("teacher_url_domain") or "").strip()
        )
        min_dom_cnt = max(3, int(len(c_rows) * 0.03))
        sig_doms = [d for d, cnt in doms.most_common(2) if cnt >= min_dom_cnt]
        rep_str = ", ".join(a for a, _ in apps.most_common(3)) or "-"
        if sig_doms:
            rep_str = f"{rep_str} ({', '.join(sig_doms)})"

        cat = _cls_cat(cls_code)
        st = 2 if cat == "Study" else (3 if cat == "Prep" else 5)
        styled.append(
            (
                st,
                [
                    _cls_ko(cls_code),
                    _cat_ko(cat),
                    f"{c_sec / 60.0:.1f}",
                    f"{pct:.1f}%",
                    str(len(c_rows)),
                    str(w1),
                    str(w02),
                    str(ai_in),
                    _mean_str(confs, 2),
                    _mean_str(kpms, 1),
                    _mean_str(clicks, 1),
                    _mean_str(scrolls, 0),
                    _mean_str(idles, 1),
                    rep_str,
                ],
            )
        )
    return headers, widths, styled


# ==============================================================================
# 3. RLE 연속 활동 블록 요약표 (연속 동일 클래스 병합 — 토큰 절감 핵심)
# ==============================================================================
def _build_rle_blocks(rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    by_session: dict[str, list[dict[str, str]]] = defaultdict(list)
    for r in rows:
        by_session[r.get("session_id", "unknown")].append(r)

    blocks: list[dict[str, Any]] = []
    for sid, s_rows in sorted(by_session.items()):
        s_sorted = sorted(s_rows, key=lambda x: int(x.get("segment_idx") or 0))
        cur: list[dict[str, str]] = []
        b_idx = 0

        def _flush(grp: list[dict[str, str]], block_num: int) -> dict[str, Any]:
            cls_code = (grp[0].get("activity_class") or "").strip()
            t0 = float(grp[0].get("seg_start_sec") or 0.0)
            t1 = float(grp[-1].get("seg_end_sec") or 0.0)
            dur = sum(float(x.get("segment_duration_sec") or 0.0) for x in grp)
            apps = Counter(_pretty_app_name(x.get("app_name") or "") for x in grp if (x.get("app_name") or "").strip())
            tabs = Counter(
                (x.get("teacher_sanitized_title") or x.get("teacher_url_domain") or "").strip()
                for x in grp
                if (x.get("teacher_sanitized_title") or x.get("teacher_url_domain") or "").strip()
            )
            kpms = [v for x in grp if (v := _fval(x, "kpm")) is not None]
            max_idle = max((_fval(x, "total_idle_run_sec") or 0.0) for x in grp)
            ai_corr_cnt = sum(1 for x in grp if (x.get("label_source") or "").startswith("2차_AI교정"))
            top_apps = ", ".join(a for a, _ in apps.most_common(2)) or "-"
            top_tabs = " / ".join(t[:28] for t, _ in tabs.most_common(2)) or "-"
            return {
                "session_id": sid,
                "block_idx": block_num,
                "seg_start": grp[0].get("segment_idx", "0"),
                "seg_end": grp[-1].get("segment_idx", "0"),
                "t0": t0,
                "t1": t1,
                "dur_sec": dur,
                "cls": cls_code,
                "cat": _cls_cat(cls_code),
                "row_cnt": len(grp),
                "top_apps": top_apps,
                "top_tabs": top_tabs,
                "mean_kpm": statistics.fmean(kpms) if kpms else 0.0,
                "max_idle": max_idle,
                "ai_corr_cnt": ai_corr_cnt,
            }

        for r in s_sorted:
            c = (r.get("activity_class") or "").strip()
            if cur and (cur[0].get("activity_class") or "").strip() != c:
                b_idx += 1
                blocks.append(_flush(cur, b_idx))
                cur = [r]
            else:
                cur.append(r)
        if cur:
            b_idx += 1
            blocks.append(_flush(cur, b_idx))
    return blocks


def _build_rle_timeline_sheet(
    rows: list[dict[str, str]],
) -> tuple[list[str], list[float], list[tuple[int, list[str]]]]:
    headers = [
        "세션 ID",
        "블록#",
        "행 범위(seg)",
        "시간 구간(분:초)",
        "지속시간(초)",
        "지속시간(분)",
        "대분류",
        "활동 클래스 (한글)",
        "병합 행 수",
        "대표 앱",
        "대표 탭 · 도메인 요약",
        "평균 KPM",
        "최대 무입력(초)",
        "AI교정 포함",
        "초압축 1줄 요약 (AI 저토큰 분석용)",
    ]
    widths = [28.0, 8.0, 12.0, 14.0, 11.0, 11.0, 11.0, 23.0, 10.0, 18.0, 34.0, 10.0, 13.0, 11.0, 46.0]

    blocks = _build_rle_blocks(rows)
    out: list[tuple[int, list[str]]] = []
    for b in blocks:
        st = 2 if b["cat"] == "Study" else (3 if b["cat"] == "Prep" else 5)
        seg_rng = f"{b['seg_start']}" if b["seg_start"] == b["seg_end"] else f"{b['seg_start']}~{b['seg_end']}"
        mmss = f"{_fmt_mmss(b['t0'])}~{_fmt_mmss(b['t1'])}"
        dur_s = b["dur_sec"]
        dur_disp = f"{dur_s/60.0:.1f}분" if dur_s >= 60.0 else f"{dur_s:.0f}초"
        compact = f"{mmss} [{_cls_ko(b['cls'])} {dur_disp}: {b['top_apps']} | {b['top_tabs']}]"
        out.append(
            (
                st,
                [
                    b["session_id"],
                    str(b["block_idx"]),
                    seg_rng,
                    mmss,
                    f"{dur_s:.1f}",
                    f"{dur_s / 60.0:.2f}",
                    _cat_ko(b["cat"]),
                    _cls_ko(b["cls"]),
                    str(b["row_cnt"]),
                    b["top_apps"],
                    b["top_tabs"],
                    f"{b['mean_kpm']:.1f}",
                    f"{b['max_idle']:.1f}",
                    f"{b['ai_corr_cnt']}건" if b["ai_corr_cnt"] > 0 else "-",
                    compact,
                ],
            )
        )
    return headers, widths, out


# ==============================================================================
# 4. 집중 품질 KPI + 1차→2차 교정 오답노트 + 저확신·재검수 필터 시트
# ==============================================================================
def _build_diagnostics_sheet(
    rows: list[dict[str, str]],
    ai_notes_map: dict[tuple[str, str], str],
    low_conf_threshold: float = 0.75,
) -> tuple[list[str], list[float], list[tuple[int, list[str]]]]:
    headers = [
        "섹션 / 세션",
        "지표 · 항목",
        "핵심 수치 / 1차→2차",
        "상세 구간 · 건수",
        "대표 앱 · 도메인 · 창 제목",
        "진단 요약 / 개선 힌트 / 판정 근거",
    ]
    widths = [28.0, 26.0, 26.0, 18.0, 34.0, 48.0]
    out: list[tuple[int, list[str]]] = []

    # ------------------------------------------------------------------
    # [섹션 A] 집중 품질 KPI 5종 (세션별)
    # ------------------------------------------------------------------
    out.append((8, ["■ [섹션 1] 집중 품질 KPI (세션별 진단 지표)", "", "", "", "", ""]))

    by_session: dict[str, list[dict[str, str]]] = defaultdict(list)
    for r in rows:
        by_session[r.get("session_id", "unknown")].append(r)

    for sid, s_rows in sorted(by_session.items()):
        s_sorted = sorted(s_rows, key=lambda x: int(x.get("segment_idx") or 0))
        valid = [r for r in s_sorted if r.get("sample_weight") != "0.0" and r.get("gate_long_offline_idle") != "1"]
        tot_valid_sec = max(1e-6, sum(float(r.get("segment_duration_sec") or 0.0) for r in valid))
        study_sec = sum(float(r.get("segment_duration_sec") or 0.0) for r in valid if _cls_cat(r.get("activity_class", "")) == "Study")
        distract_sec = sum(float(r.get("segment_duration_sec") or 0.0) for r in valid if _cls_cat(r.get("activity_class", "")) == "Distract")

        # 연속 몰입(Study) 덩어리 계산 (30초 이하 짧은 R1 전환은 몰입 유지로 보지 않고 순수 Study 연속으로 집계)
        study_bouts: list[tuple[float, float, float, str]] = []
        cur_dur = 0.0
        cur_t0: float | None = None
        cur_t1 = 0.0
        cur_apps: Counter[str] = Counter()
        for r in valid:
            cat = _cls_cat(r.get("activity_class", ""))
            d = float(r.get("segment_duration_sec") or 0.0)
            if cat == "Study":
                if cur_t0 is None:
                    cur_t0 = float(r.get("seg_start_sec") or 0.0)
                cur_t1 = float(r.get("seg_end_sec") or 0.0)
                cur_dur += d
                if r.get("app_name"):
                    cur_apps[r["app_name"]] += 1
            else:
                if cur_dur > 0 and cur_t0 is not None:
                    study_bouts.append((cur_dur, cur_t0, cur_t1, ", ".join(a for a, _ in cur_apps.most_common(2))))
                    cur_dur = 0.0
                    cur_t0 = None
                    cur_apps.clear()
        if cur_dur > 0 and cur_t0 is not None:
            study_bouts.append((cur_dur, cur_t0, cur_t1, ", ".join(a for a, _ in cur_apps.most_common(2))))

        if study_bouts:
            longest = max(study_bouts, key=lambda x: x[0])
            mean_bout_min = statistics.fmean(b[0] for b in study_bouts) / 60.0
            longest_str = f"{longest[0] / 60.0:.1f}분 ({longest[0]:.0f}초)"
            longest_span = f"{_fmt_mmss(longest[1])}~{_fmt_mmss(longest[2])}"
            longest_apps = longest[3] or "-"
        else:
            mean_bout_min = 0.0
            longest_str = "0.0분"
            longest_span = "-"
            longest_apps = "-"

        # 첫 집중 붕괴 시점 (첫 Study 이후 처음 등장하는 Distract)
        seen_study = False
        first_break_row: dict[str, str] | None = None
        prev_row: dict[str, str] | None = None
        first_break_prev: dict[str, str] | None = None
        for r in valid:
            cat = _cls_cat(r.get("activity_class", ""))
            if cat == "Study":
                seen_study = True
            elif seen_study and cat == "Distract" and first_break_row is None:
                first_break_row = r
                first_break_prev = prev_row
                break
            prev_row = r

        if first_break_row is not None:
            fb_t = _fmt_mmss(float(first_break_row.get("seg_start_sec") or 0.0))
            fb_cls = _cls_ko(first_break_row.get("activity_class", ""))
            fb_app = _tab_summary_str(first_break_row)
            prev_desc = f"{_cls_ko(first_break_prev.get('activity_class', ''))}({first_break_prev.get('app_name', '')})" if first_break_prev else "-"
            fb_note = f"직전 [{prev_desc}] → [{fb_cls}] 전환으로 첫 집중 이탈 발생"
        else:
            fb_t = "붕괴 없음"
            fb_cls = "-"
            fb_app = "-"
            fb_note = "본업 몰입 중 이탈(D1~D8) 구간이 감지되지 않음"

        # 이탈 트리거 경로 Top 3 (RLE 블록 기준, Distract 직전→Distract→다음 블록 패턴)
        s_blocks = _build_rle_blocks(valid)
        trigger_paths: Counter[str] = Counter()
        for bi, blk in enumerate(s_blocks):
            if blk["cat"] == "Distract":
                # Distract가 시작되는 지점만 포착
                if bi == 0 or s_blocks[bi - 1]["cat"] != "Distract":
                    chain = []
                    if bi > 0:
                        pb = s_blocks[bi - 1]
                        chain.append(f"{pb['cls']}({pb['top_apps']})")
                    # 이어지는 Distract 블록 최대 3개까지 연결
                    j = bi
                    while j < len(s_blocks) and s_blocks[j]["cat"] == "Distract" and len(chain) < 4:
                        db = s_blocks[j]
                        chain.append(f"{db['cls']}({db['top_apps']})")
                        j += 1
                    trigger_paths[" → ".join(chain)] += 1
        top_triggers = " | ".join(f"{p} ({cnt}회)" for p, cnt in trigger_paths.most_common(3)) or "이탈 경로 없음"

        survey_sum = next((r.get("teacher_survey_summary", "") for r in s_sorted if r.get("teacher_survey_summary")), "-")

        out.append((2, [sid, "① 최장 연속 몰입 시간", longest_str, longest_span, longest_apps, f"총 몰입 블록 {len(study_bouts)}개 중 최장 구간"]))
        out.append((2, [sid, "② 평균 연속 몰입 길이", f"{mean_bout_min:.1f}분", f"{len(study_bouts)}회 몰입", "-", "짧을수록 잦은 작업 전환/집중 파편화"]))
        out.append((5 if first_break_row else 2, [sid, "③ 첫 집중 붕괴 시점", fb_t, fb_cls, fb_app, fb_note]))
        out.append((5 if trigger_paths else 2, [sid, "④ 이탈 트리거 경로 Top 3", f"이탈 비중 {100.0*distract_sec/tot_valid_sec:.1f}%", f"{len(trigger_paths)}종 패턴", top_triggers, "집중이 무너질 때 반복되는 앱/행동 연쇄 경로"]))
        out.append((3, [sid, "⑤ 설문·계획 vs 실제 몰입률", f"본업 {100.0*study_sec/tot_valid_sec:.1f}% / 이탈 {100.0*distract_sec/tot_valid_sec:.1f}%", f"유효 {tot_valid_sec/60.0:.1f}분", "-", survey_sum]))

    # ------------------------------------------------------------------
    # [섹션 B] 1차 규칙 → 2차 AI 교정 패턴표 (규칙 개선용 오답노트)
    # ------------------------------------------------------------------
    out.append((0, [""] * len(headers)))
    out.append((8, ["■ [섹션 2] 1차 규칙 → 2차 AI 교정 패턴표 (규칙 개선용 오답노트)", "교정 패턴", "건수 (비중)", "1차 규칙 태그", "주요 앱 · 도메인 · 창 제목 예시", "1차 규칙 고도화 힌트 (토큰 절감)"]))

    corr_rows = [
        r
        for r in rows
        if (r.get("label_source") or "").startswith("2차_AI교정")
        and (r.get("stage1_rule_class") or "").strip() != (r.get("activity_class") or "").strip()
    ]
    corr_groups: dict[tuple[str, str, str], list[dict[str, str]]] = defaultdict(list)
    for r in corr_rows:
        key = (
            (r.get("stage1_rule_class") or "").strip(),
            (r.get("activity_class") or "").strip(),
            (r.get("stage1_rule_tag") or "").strip(),
        )
        corr_groups[key].append(r)

    if corr_groups:
        tot_corr = len(corr_rows)
        for (s1_c, fin_c, tag), grp in sorted(corr_groups.items(), key=lambda x: len(x[1]), reverse=True):
            examples = Counter(f"{r.get('app_name', '')}:{ (r.get('teacher_sanitized_title') or r.get('teacher_url_domain') or '-')[:22] }" for r in grp)
            ex_str = " / ".join(k for k, _ in examples.most_common(3))
            hint = f"규칙 `{tag}`에 위 앱/키워드 조건을 추가하면 1차 확정률↑ · AI 토큰↓"
            out.append(
                (
                    4,
                    [
                        "규칙 오답노트",
                        f"{_cls_ko(s1_c)} → {_cls_ko(fin_c)}",
                        f"{len(grp)}건 ({100.0 * len(grp) / tot_corr:.1f}%)",
                        _rule_tag_ko(tag),
                        ex_str,
                        hint,
                    ],
                )
            )
    else:
        out.append((2, ["규칙 오답노트", "교정 건수 없음 (0건)", "0건", "-", "-", "1차 규칙과 2차 AI 판정이 100% 일치"]))

    # ------------------------------------------------------------------
    # [섹션 C] 저확신 · 재검수 후보 자동 필터 (ai_confidence < 0.75 또는 weight == 0.2)
    # ------------------------------------------------------------------
    out.append((0, [""] * len(headers)))
    out.append((8, [f"■ [섹션 3] 저확신·재검수 후보 자동 필터 (확신도 < {low_conf_threshold:.2f} 또는 가중치 0.2)", "행번호 / 시간구간", "1차 → 2차 라벨", "확신도 (가중치)", "활성 앱 / 탭·제목", "AI 판정 근거 / 불확실 사유"]))

    low_rows: list[dict[str, str]] = []
    for r in rows:
        w = (r.get("sample_weight") or "").strip()
        if w == "0.0":
            continue
        conf = _fval(r, "ai_confidence")
        if w == "0.2" or (conf is not None and conf < low_conf_threshold):
            low_rows.append(r)

    if low_rows:
        for r in low_rows:
            sid = r.get("session_id", "")
            sidx = r.get("segment_idx", "0")
            t0 = float(r.get("seg_start_sec") or 0.0)
            t1 = float(r.get("seg_end_sec") or 0.0)
            s1_c = (r.get("stage1_rule_class") or "").strip()
            fin_c = (r.get("activity_class") or "").strip()
            conf_s = (r.get("ai_confidence") or "-").strip()
            w_s = (r.get("sample_weight") or "-").strip()
            note = ai_notes_map.get((sid, sidx), "").strip()
            rsn = (r.get("uncertain_reason") or "").strip()
            note_full = f"{note} [{rsn}]".strip() if rsn else (note or _rule_tag_ko(r.get("stage1_rule_tag", "")))
            out.append(
                (
                    5,
                    [
                        sid,
                        f"seg={sidx} ({_fmt_mmss(t0)}~{_fmt_mmss(t1)}, {_fstr(r, 'segment_duration_sec', 1)}초)",
                        f"{s1_c} → {_cls_ko(fin_c)}",
                        f"{conf_s} (w={w_s})",
                        f"{r.get('app_name', '')} | {_tab_summary_str(r)}",
                        note_full,
                    ],
                )
            )
    else:
        out.append((2, ["재검수 후보 없음", "-", "0건", f"전원 ≥ {low_conf_threshold:.2f}", "-", "저확신·과도기(0.2) 행이 없어 추가 수동 검수 불필요"]))

    return headers, widths, out


# ==============================================================================
# 5. 세션별 수집 요약 시트
# ==============================================================================
def _build_session_summary_rows(
    rows: list[dict[str, str]], include_participant_col: bool
) -> tuple[list[str], list[float], list[tuple[int, list[str]]]]:
    by_session: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
    for r in rows:
        p_folder = r.get("_participant_folder", "") or r.get("subject_nickname", "참여자")
        sid = r.get("session_id", "unknown")
        by_session[(p_folder, sid)].append(r)

    headers = (["참여자 폴더", "닉네임"] if include_participant_col else []) + [
        "세션 ID",
        "총 시간(분)",
        "유효 학습시간(분)",
        "총 행(Segment)",
        "확정(1.0) 행",
        "과도기(0.2) 행",
        "제외(0.0) 행",
        "AI 교정 행",
        "평균 KPM",
        "평균 Hold(ms)",
        "평균 클릭/분",
        "평균 스크롤px/분",
        "주력 활동 Top 3 (시간 기준)",
        "설문 요약",
    ]
    widths = ([22.0, 14.0] if include_participant_col else []) + [
        34.0, 11.0, 14.0, 12.0, 11.0, 12.0, 11.0, 10.0, 10.0, 12.0, 11.0, 14.0, 34.0, 42.0
    ]

    out: list[tuple[int, list[str]]] = []
    for (p_folder, sid), s_rows in sorted(by_session.items()):
        tot_sec = sum(float(r.get("segment_duration_sec") or 0.0) for r in s_rows)
        valid_rows = [r for r in s_rows if r.get("sample_weight") != "0.0" and r.get("gate_long_offline_idle") != "1"]
        valid_sec = sum(float(r.get("segment_duration_sec") or 0.0) for r in valid_rows)

        w1 = sum(1 for r in s_rows if r.get("sample_weight") == "1.0")
        w02 = sum(1 for r in s_rows if r.get("sample_weight") == "0.2")
        w0 = sum(1 for r in s_rows if r.get("sample_weight") == "0.0")
        ai_corr = sum(
            1
            for r in s_rows
            if (r.get("label_source") or "").startswith("2차_AI교정")
        )

        kpms = [v for r in valid_rows if (v := _fval(r, "kpm")) is not None]
        holds = [v for r in valid_rows if (v := _fval(r, "hold_mean_ms")) is not None and v > 0]
        clicks = [v for r in valid_rows if (v := _fval(r, "pure_click_per_min")) is not None]
        scrolls = [v for r in valid_rows if (v := _fval(r, "active_down_scroll_px_per_min")) is not None]

        cls_sec: Counter[str] = Counter()
        for r in valid_rows:
            cls_sec[r.get("activity_class", "")] += float(r.get("segment_duration_sec") or 0.0)
        top3 = ", ".join(
            f"{_cls_ko(c)}({sec/60.0:.1f}분)" for c, sec in cls_sec.most_common(3) if c
        )
        survey_sum = next((r.get("teacher_survey_summary", "") for r in s_rows if r.get("teacher_survey_summary")), "")
        nick = s_rows[0].get("subject_nickname") or extract_display_nickname(p_folder)

        style_id = 2 if w02 == 0 else (4 if ai_corr > 0 else 3)
        prefix = [p_folder, nick] if include_participant_col else []
        out.append(
            (
                style_id,
                prefix
                + [
                    sid,
                    f"{tot_sec / 60.0:.1f}",
                    f"{valid_sec / 60.0:.1f}",
                    str(len(s_rows)),
                    str(w1),
                    str(w02),
                    str(w0),
                    str(ai_corr),
                    _mean_str(kpms, 1),
                    _mean_str(holds, 1),
                    _mean_str(clicks, 1),
                    _mean_str(scrolls, 0),
                    top3 or "-",
                    survey_sum,
                ],
            )
        )
    return headers, widths, out


# ==============================================================================
# 외부 호출 엔트리포인트: 개인 리포트 & 전체 통합 리포트
# ==============================================================================
def export_participant_analysis_xlsx(
    participant_folder: str,
    participant_rows: list[dict[str, str]],
    out_xlsx_path: str,
    ai_notes_map: dict[tuple[str, str], str] | None = None,
) -> None:
    """참여자 개인 폴더 상단에 배치되는 1개의 통합 데이터 분석 + 라벨링 `.xlsx` 생성."""
    if not participant_rows:
        return
    notes = ai_notes_map or {}

    cmp_headers, cmp_widths, cmp_rows, cmp_overrides = _build_color_comparison_rows(
        participant_rows, notes, include_participant_col=False
    )
    cls_headers, cls_widths, cls_rows = _build_class_distribution_sheet(participant_rows)
    rle_headers, rle_widths, rle_rows = _build_rle_timeline_sheet(participant_rows)
    diag_headers, diag_widths, diag_rows = _build_diagnostics_sheet(participant_rows, notes)
    sess_headers, sess_widths, sess_rows = _build_session_summary_rows(
        participant_rows, include_participant_col=False
    )

    public_keys = [k for k in participant_rows[0].keys() if not k.startswith("_")]
    full_headers = ["판정_색상구분"] + public_keys
    full_rows: list[tuple[int, list[str]]] = []
    for r in participant_rows:
        st_id, badge_txt, _css = classify_row_visual_style(r)
        full_rows.append((st_id, [badge_txt] + [r.get(k, "") for k in public_keys]))

    sheets = [
        ("1_라벨링_타임라인_핵심표", cmp_headers, cmp_rows, cmp_widths, cmp_overrides),
        ("2_클래스별_비중_분석", cls_headers, cls_rows, cls_widths),
        ("3_RLE_블록타임라인", rle_headers, rle_rows, rle_widths),
        ("4_KPI_교정오답_저확신", diag_headers, diag_rows, diag_widths),
        ("5_세션별_수집요약", sess_headers, sess_rows, sess_widths),
        ("6_전체피처_통합표", full_headers, full_rows, None),
    ]
    _write_multisheet_xlsx(out_xlsx_path, sheets)


def export_global_master_xlsx(
    all_rows: list[dict[str, str]],
    out_xlsx_path: str,
    ai_notes_map: dict[tuple[str, str], str] | None = None,
) -> None:
    """`data/4_ai_라벨링_완료/` 최상단에 보이는 모든 참여자·전체 파일 통합 엑셀 생성."""
    if not all_rows:
        return
    notes = ai_notes_map or {}

    by_part: dict[str, list[dict[str, str]]] = defaultdict(list)
    for r in all_rows:
        by_part[r.get("_participant_folder", "미분류")].append(r)

    p_headers = [
        "참여자 폴더",
        "표시 이름",
        "세션 수",
        "총 수집시간(분)",
        "유효 학습시간(분)",
        "총 세그먼트 수",
        "확정(1.0) 행",
        "과도기(0.2) 행",
        "제외(0.0) 행",
        "AI 교정 행",
        "평균 KPM",
        "평균 Hold(ms)",
        "주력 활동 Top 3",
    ]
    p_widths = [24.0, 15.0, 9.0, 14.0, 15.0, 13.0, 12.0, 12.0, 11.0, 11.0, 11.0, 13.0, 38.0]
    p_rows: list[tuple[int, list[str]]] = []

    for pf, pr in sorted(by_part.items()):
        sessions = {r.get("session_id", "") for r in pr}
        tot_sec = sum(float(r.get("segment_duration_sec") or 0.0) for r in pr)
        valid = [r for r in pr if r.get("sample_weight") != "0.0" and r.get("gate_long_offline_idle") != "1"]
        val_sec = sum(float(r.get("segment_duration_sec") or 0.0) for r in valid)
        w1 = sum(1 for r in pr if r.get("sample_weight") == "1.0")
        w02 = sum(1 for r in pr if r.get("sample_weight") == "0.2")
        w0 = sum(1 for r in pr if r.get("sample_weight") == "0.0")
        ai_corr = sum(1 for r in pr if (r.get("label_source") or "").startswith("2차_AI교정"))
        kpms = [v for r in valid if (v := _fval(r, "kpm")) is not None]
        holds = [v for r in valid if (v := _fval(r, "hold_mean_ms")) is not None and v > 0]
        cls_sec: Counter[str] = Counter()
        for r in valid:
            cls_sec[r.get("activity_class", "")] += float(r.get("segment_duration_sec") or 0.0)
        top3 = ", ".join(f"{_cls_ko(c)}({sec/60.0:.1f}분)" for c, sec in cls_sec.most_common(3) if c)

        p_rows.append(
            (
                2 if w02 == 0 else 3,
                [
                    pf,
                    extract_display_nickname(pf),
                    str(len(sessions)),
                    f"{tot_sec / 60.0:.1f}",
                    f"{val_sec / 60.0:.1f}",
                    str(len(pr)),
                    str(w1),
                    str(w02),
                    str(w0),
                    str(ai_corr),
                    _mean_str(kpms, 1),
                    _mean_str(holds, 1),
                    top3 or "-",
                ],
            )
        )

    cls_headers, cls_widths, cls_rows = _build_class_distribution_sheet(all_rows)
    diag_headers, diag_widths, diag_rows = _build_diagnostics_sheet(all_rows, notes)
    sess_headers, sess_widths, sess_rows = _build_session_summary_rows(all_rows, include_participant_col=True)
    cmp_headers, cmp_widths, cmp_rows, cmp_overrides = _build_color_comparison_rows(
        all_rows, notes, include_participant_col=True
    )

    sheets = [
        ("1_참여자별_통합현황", p_headers, p_rows, p_widths),
        ("2_전체_클래스별_비중", cls_headers, cls_rows, cls_widths),
        ("3_전체_KPI_교정오답_저확신", diag_headers, diag_rows, diag_widths),
        ("4_전체_세션별_요약", sess_headers, sess_rows, sess_widths),
        ("5_전체_라벨링_타임라인", cmp_headers, cmp_rows, cmp_widths, cmp_overrides),
    ]
    _write_multisheet_xlsx(out_xlsx_path, sheets)

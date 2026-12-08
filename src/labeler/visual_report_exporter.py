"""
공부시간 측정 AI 앱 (v2) — 라벨링 단계별 시각 비교표 생성기 (visual_report_exporter.py)

외부 패키지(openpyxl 등) 설치 없이 Python 표준 라이브러리만으로:
  1) 맥 Finder 스페이스바 미리보기 · Numbers · Excel에서 행 배경색이 바로 보이는 네이티브 `.xlsx` 파일
     - 시트 1 (`한눈에_보는_비교표`): 시간·창·도메인·핵심 물리 수치 + [1차 규칙 vs 2차 AI 최종] 한눈 비교
     - 시트 2 (`전체피처_통합_컬러표`): 127개 전처리 컬럼 전체 + 1차 라벨 + 2차 AI 라벨 합본 (동일 색상 적용)
  2) Safari/Chrome에서 더블클릭하면 필터 탭·범례와 함께 열리는 대화형 `.html` 컬러 비교표
를 동시에 생성합니다.

색상 구분 체계:
  - 🟢 초록 (#DCFCE7) : 1차 파이썬 규칙 즉시 확정 (weight = 1.0)
  - 🔵 파랑 (#DBEAFE) : 2차 AI 판독으로 승격 확정 (1차 후보 유지, weight 0.2 -> 1.0)
  - 🟣 보라 (#EDE9FE) : 2차 AI가 1차 임시 후보를 다른 클래스로 '교정'한 행 (예: C6 -> D3)
  - 🟡 노랑 (#FEF3C7) : 과도기·경계 구간 완충 유지 (weight = 0.2)
  - ⚪ 회색 (#E5E7EB) : 오프라인 게이트 또는 설문 '기억안남' 미반영 (weight = 0.0)
"""

from __future__ import annotations

import html
import os
from xml.sax.saxutils import escape as xml_escape
import zipfile

from .class_schema import CLASS_INFO_MAP


def _cls_ko(code: str) -> str:
    info = CLASS_INFO_MAP.get((code or "").strip().upper())
    return f"{code} ({info[1]})" if info else code


def classify_row_visual_style(row: dict[str, str]) -> tuple[int, str, str]:
    """
    행의 라벨 출처와 가중치를 판별해 `(xlsx_style_id, badge_label, css_class)`를 반환합니다.
      style_id:
        2 -> 🟢 1차 규칙 확정 (1.0)
        3 -> 🔵 2차 AI 승격 확정 (1.0, 클래스 동일)
        4 -> 🟣 2차 AI 교정 (클래스 변경됨!)
        5 -> 🟡 과도기 완충 (0.2)
        6 -> ⚪ 미반영 제외 (0.0)
    """
    src = (row.get("label_source") or "").strip()
    w = (row.get("sample_weight") or "").strip()
    s1_cls = (row.get("stage1_rule_class") or "").strip()
    fin_cls = (row.get("activity_class") or "").strip()

    if w == "0.0":
        return (6, "⚪ 제외(0.0)", "row-excluded")
    if src.startswith("2차_AI"):
        if s1_cls and fin_cls and s1_cls != fin_cls:
            tag = f"🟣 AI교정({s1_cls}→{fin_cls}, w={w})"
            return (4, tag, "row-ai-corrected")
        if w == "1.0":
            return (3, "🔵 AI확정(1.0)", "row-ai-confirmed")
        return (5, "🟡 AI과도기(0.2)", "row-ambiguous")
    if w == "1.0":
        return (2, "🟢 1차규칙확정(1.0)", "row-rule-confirmed")
    return (5, "🟡 1차미확정(0.2)", "row-ambiguous")


def _col_letter(col_idx_1based: int) -> str:
    res = []
    n = col_idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res.append(chr(65 + rem))
    return "".join(reversed(res))


def _is_numeric_cell(val: str) -> bool:
    if not val or val in ("-", "+"):
        return False
    try:
        float(val)
        # 0으로 시작하는 식별자 문자열 보호 ("0.0" 등은 숫자로 허용)
        if len(val) > 1 and val[0] == "0" and val[1] != ".":
            return False
        return True
    except ValueError:
        return False


def _build_sheet_xml(
    headers: list[str],
    data_rows: list[tuple[int, list[str]]],
    col_widths: list[float] | None = None,
    cell_style_overrides: dict[tuple[int, int], int] | None = None,
) -> str:
    cols_xml_parts: list[str] = []
    for ci, h in enumerate(headers, start=1):
        w = (
            col_widths[ci - 1]
            if (col_widths and ci - 1 < len(col_widths))
            else max(11.0, min(36.0, len(h) * 1.35 + 3.0))
        )
        cols_xml_parts.append(f'<col min="{ci}" max="{ci}" width="{w:.1f}" customWidth="1"/>')
    cols_xml = "<cols>" + "".join(cols_xml_parts) + "</cols>"

    overrides = cell_style_overrides or {}
    rows_xml: list[str] = []
    # Header row (style 1)
    h_cells = []
    for ci, h in enumerate(headers, start=1):
        ref = f"{_col_letter(ci)}1"
        h_cells.append(f'<c r="{ref}" s="1" t="inlineStr"><is><t>{xml_escape(str(h))}</t></is></c>')
    rows_xml.append(f'<row r="1" ht="24" customHeight="1">{"".join(h_cells)}</row>')

    # Data rows
    for row_zero_idx, (style_id, vals) in enumerate(data_rows):
        r_idx = row_zero_idx + 2
        c_parts = []
        for col_zero_idx, v in enumerate(vals):
            ci = col_zero_idx + 1
            ref = f"{_col_letter(ci)}{r_idx}"
            cell_sid = overrides.get((row_zero_idx, col_zero_idx), style_id)
            s_val = "" if v is None else str(v)
            if _is_numeric_cell(s_val):
                c_parts.append(f'<c r="{ref}" s="{cell_sid}"><v>{s_val}</v></c>')
            else:
                c_parts.append(
                    f'<c r="{ref}" s="{cell_sid}" t="inlineStr"><is><t>{xml_escape(s_val)}</t></is></c>'
                )
        rows_xml.append(f'<row r="{r_idx}" ht="20" customHeight="1">{"".join(c_parts)}</row>')

    last_col = _col_letter(max(1, len(headers)))
    last_row = len(data_rows) + 1
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        "</sheetView></sheetViews>"
        f"{cols_xml}"
        f"<sheetData>{''.join(rows_xml)}</sheetData>"
        f'<autoFilter ref="A1:{last_col}{last_row}"/>'
        "</worksheet>"
    )


def _build_styles_xml() -> str:
    # OpenXML 규격: fill 0(none), fill 1(gray125)는 필수 예약 슬롯이며 커스텀 색상은 index 2부터 시작
    # style 7: 2차 AI 교정 변경값 강조 셀 (진한 로즈핑크 배경 + 진한 와인색 굵은 글씨)
    # style 8: 섹션 타이틀 행 (진한 슬레이트 블루 배경 + 흰색 굵은 글씨)
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="9">
    <font><sz val="10"/><color rgb="FF111827"/><name val="Apple SD Gothic Neo"/></font>
    <font><b/><sz val="10.5"/><color rgb="FFFFFFFF"/><name val="Apple SD Gothic Neo"/></font>
    <font><sz val="10"/><color rgb="FF064E3B"/><name val="Apple SD Gothic Neo"/></font>
    <font><b/><sz val="10"/><color rgb="FF1E3A8A"/><name val="Apple SD Gothic Neo"/></font>
    <font><b/><sz val="10"/><color rgb="FF4C1D95"/><name val="Apple SD Gothic Neo"/></font>
    <font><sz val="10"/><color rgb="FF78350F"/><name val="Apple SD Gothic Neo"/></font>
    <font><sz val="10"/><color rgb="FF4B5563"/><name val="Apple SD Gothic Neo"/></font>
    <font><b/><sz val="10.5"/><color rgb="FF9D174D"/><name val="Apple SD Gothic Neo"/></font>
    <font><b/><sz val="10.5"/><color rgb="FFFFFFFF"/><name val="Apple SD Gothic Neo"/></font>
  </fonts>
  <fills count="10">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF1E293B"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFDCFCE7"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFDBEAFE"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFEDE9FE"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFEF3C7"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFE5E7EB"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFCE7F3"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF334155"/><bgColor indexed="64"/></patternFill></fill>
  </fills>
  <borders count="2">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border>
      <left style="thin"><color rgb="FFD1D5DB"/></left>
      <right style="thin"><color rgb="FFD1D5DB"/></right>
      <top style="thin"><color rgb="FFD1D5DB"/></top>
      <bottom style="thin"><color rgb="FFD1D5DB"/></bottom>
      <diagonal/>
    </border>
  </borders>
  <cellStyleXfs count="1">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>
  </cellStyleXfs>
  <cellXfs count="9">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment vertical="center"/>
    </xf>
    <xf numFmtId="0" fontId="2" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment vertical="center"/>
    </xf>
    <xf numFmtId="0" fontId="3" fillId="4" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment vertical="center"/>
    </xf>
    <xf numFmtId="0" fontId="4" fillId="5" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment vertical="center"/>
    </xf>
    <xf numFmtId="0" fontId="5" fillId="6" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment vertical="center"/>
    </xf>
    <xf numFmtId="0" fontId="6" fillId="7" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment vertical="center"/>
    </xf>
    <xf numFmtId="0" fontId="7" fillId="8" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment vertical="center"/>
    </xf>
    <xf numFmtId="0" fontId="8" fillId="9" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment vertical="center"/>
    </xf>
  </cellXfs>
</styleSheet>"""


def _build_summary_view_rows(
    labeled_rows: list[dict[str, str]],
    ai_notes_map: dict[tuple[str, str], str],
) -> tuple[list[str], list[float], list[tuple[int, str, str, list[str]]]]:
    headers = [
        "판정 구분(색상)",
        "행번호",
        "구간(분)",
        "길이(초)",
        "앱 이름",
        "창 그룹",
        "1차 규칙 판정",
        "2차 AI 최종 라벨",
        "가중치",
        "타수(KPM)",
        "한글%",
        "클릭/분",
        "드래그/분",
        "스크롤px/분",
        "무입력(초)",
        "도메인 요약 (Teacher)",
        "창 제목 (Teacher)",
        "설문·구간 응답 / AI 판독 근거",
    ]
    widths = [20, 7, 13, 9, 13, 10, 21, 23, 8, 10, 8, 9, 9, 12, 10, 30, 34, 46]
    built: list[tuple[int, str, str, list[str]]] = []

    for r in labeled_rows:
        style_id, badge_txt, css_cls = classify_row_visual_style(r)
        sid = r.get("session_id", "")
        sidx = r.get("segment_idx", "0")
        t0 = float(r.get("seg_start_sec") or 0.0)
        t1 = float(r.get("seg_end_sec") or 0.0)
        span_min = f"{t0/60.0:04.1f}~{t1/60.0:04.1f}분"

        s1_c = r.get("stage1_rule_class", "")
        s1_w = r.get("stage1_rule_weight", "")
        fin_c = r.get("activity_class", "")
        fin_w = r.get("sample_weight", "")

        note = ai_notes_map.get((sid, sidx), "")
        gap_ans = r.get("teacher_gap_label", "")
        rsn = r.get("uncertain_reason", "")
        reason_bits = []
        if note:
            reason_bits.append(f"[AI] {note}")
        else:
            reason_bits.append(f"[1차규칙] {r.get('stage1_rule_tag', '')}")
        if gap_ans:
            reason_bits.append(f"[구간설문] {gap_ans}")
        if rsn:
            reason_bits.append(f"({rsn})")

        vals = [
            badge_txt,
            sidx,
            span_min,
            r.get("segment_duration_sec", ""),
            r.get("app_name", ""),
            r.get("app_group_tag", ""),
            f"{_cls_ko(s1_c)} [{s1_w}]",
            _cls_ko(fin_c),
            fin_w,
            r.get("kpm", "0"),
            r.get("korean_key_ratio", "0"),
            r.get("pure_click_per_min", "0"),
            r.get("phys_drag_per_min", "0"),
            r.get("active_down_scroll_px_per_min", "0"),
            r.get("total_idle_run_sec", "0"),
            r.get("teacher_all_domains_in_seg") or r.get("teacher_url_domain") or "",
            r.get("teacher_sanitized_title", ""),
            " ".join(reason_bits),
        ]
        built.append((style_id, badge_txt, css_cls, vals))
    return headers, widths, built


def export_colored_xlsx_and_html(
    labeled_rows: list[dict[str, str]],
    out_xlsx_path: str,
    out_html_path: str,
    ai_notes_map: dict[tuple[str, str], str] | None = None,
) -> None:
    """
    최종 라벨링 행 리스트로부터 색상 구분이 적용된 `.xlsx`(2개 시트)와 `.html` 파일을 동시에 저장합니다.
    """
    if not labeled_rows:
        return
    notes = ai_notes_map or {}
    sum_headers, sum_widths, sum_built = _build_summary_view_rows(labeled_rows, notes)

    # Sheet 1 데이터
    sheet1_rows = [(st_id, vals) for (st_id, _b, _c, vals) in sum_built]
    sheet1_xml = _build_sheet_xml(sum_headers, sheet1_rows, sum_widths)

    # Sheet 2 데이터 (전체 전처리 컬럼 + 판정 배지 맨 앞 배치)
    full_keys = list(labeled_rows[0].keys())
    sheet2_headers = ["판정_색상구분"] + full_keys
    sheet2_rows: list[tuple[int, list[str]]] = []
    for r in labeled_rows:
        st_id, badge_txt, _css = classify_row_visual_style(r)
        sheet2_rows.append((st_id, [badge_txt] + [r.get(k, "") for k in full_keys]))
    sheet2_xml = _build_sheet_xml(sheet2_headers, sheet2_rows, None)

    # OpenXML 패키징 (.xlsx)
    os.makedirs(os.path.dirname(os.path.abspath(out_xlsx_path)), exist_ok=True)
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
</Types>"""
    root_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""
    workbook_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
          xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="1_한눈에보는_비교표" sheetId="1" r:id="rId1"/>
    <sheet name="2_전체피처_통합컬러표" sheetId="2" r:id="rId2"/>
  </sheets>
</workbook>"""
    wb_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""

    with zipfile.ZipFile(out_xlsx_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/styles.xml", _build_styles_xml())
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)
        zf.writestr("xl/worksheets/sheet2.xml", sheet2_xml)

    # 대화형 HTML 리포트 생성
    cnt_by_css: dict[str, int] = {}
    for _st, _b, css, _v in sum_built:
        cnt_by_css[css] = cnt_by_css.get(css, 0) + 1

    tr_html_list: list[str] = []
    for _st, _b, css, vals in sum_built:
        tds = "".join(f"<td>{html.escape(str(v))}</td>" for v in vals)
        tr_html_list.append(f'<tr class="seg-row {css}" data-kind="{css}">{tds}</tr>')

    th_html = "".join(f"<th>{html.escape(h)}</th>" for h in sum_headers)
    sid_title = labeled_rows[0].get("session_id", "Session")

    html_doc = f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<title>라벨링 단계별 컬러 비교표 — {html.escape(sid_title)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", sans-serif; margin: 20px; background: #F8FAFC; color: #0F172A; }}
  h1 {{ font-size: 20px; margin-bottom: 6px; }}
  .sub {{ font-size: 13px; color: #475569; margin-bottom: 14px; }}
  .legend {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; }}
  .btn {{ border: 1px solid #CBD5E1; border-radius: 8px; padding: 7px 12px; font-size: 13px; font-weight: 600; cursor: pointer; background: #FFFFFF; }}
  .btn.active {{ outline: 2px solid #0F172A; }}
  .lg-green {{ background: #DCFCE7; color: #064E3B; }}
  .lg-blue {{ background: #DBEAFE; color: #1E3A8A; }}
  .lg-purple {{ background: #EDE9FE; color: #4C1D95; }}
  .lg-yellow {{ background: #FEF3C7; color: #78350F; }}
  .lg-gray {{ background: #E5E7EB; color: #4B5563; }}
  .table-wrap {{ overflow-x: auto; border-radius: 10px; box-shadow: 0 2px 8px rgba(0,0,0,0.06); background: white; }}
  table {{ border-collapse: collapse; width: 100%; font-size: 12.5px; white-space: nowrap; }}
  th {{ position: sticky; top: 0; background: #1E293B; color: #FFFFFF; padding: 10px 9px; text-align: left; font-weight: 700; }}
  td {{ padding: 8px 9px; border-bottom: 1px solid #CBD5E1; }}
  tr.row-rule-confirmed {{ background: #DCFCE7; color: #064E3B; }}
  tr.row-ai-confirmed {{ background: #DBEAFE; color: #1E3A8A; font-weight: 600; }}
  tr.row-ai-corrected {{ background: #EDE9FE; color: #4C1D95; font-weight: 700; }}
  tr.row-ambiguous {{ background: #FEF3C7; color: #78350F; }}
  tr.row-excluded {{ background: #E5E7EB; color: #4B5563; text-decoration: line-through; }}
  tr:hover td {{ filter: brightness(0.96); }}
</style>
</head>
<body>
  <h1>🏷️ 전처리 + 1차 규칙 + 2차 AI 라벨링 컬러 비교표 ({html.escape(sid_title)})</h1>
  <div class="sub">버튼을 클릭하면 원하는 색상의 라벨링 단계만 필터링해서 볼 수 있습니다. (총 {len(labeled_rows)}행)</div>
  <div class="legend">
    <button class="btn active" onclick="filterRows('all', this)">전체 보기 ({len(labeled_rows)})</button>
    <button class="btn lg-green" onclick="filterRows('row-rule-confirmed', this)">🟢 1차 파이썬 규칙 확정 ({cnt_by_css.get('row-rule-confirmed', 0)})</button>
    <button class="btn lg-blue" onclick="filterRows('row-ai-confirmed', this)">🔵 2차 AI 승격 확정 ({cnt_by_css.get('row-ai-confirmed', 0)})</button>
    <button class="btn lg-purple" onclick="filterRows('row-ai-corrected', this)">🟣 2차 AI 라벨 교정 ({cnt_by_css.get('row-ai-corrected', 0)})</button>
    <button class="btn lg-yellow" onclick="filterRows('row-ambiguous', this)">🟡 과도기 완충 0.2 ({cnt_by_css.get('row-ambiguous', 0)})</button>
    <button class="btn lg-gray" onclick="filterRows('row-excluded', this)">⚪ 기억안남/오프라인 제외 0.0 ({cnt_by_css.get('row-excluded', 0)})</button>
  </div>
  <div class="table-wrap">
    <table>
      <thead><tr>{th_html}</tr></thead>
      <tbody>{''.join(tr_html_list)}</tbody>
    </table>
  </div>
<script>
function filterRows(kind, btnEl) {{
  document.querySelectorAll('.btn').forEach(b => b.classList.remove('active'));
  btnEl.classList.add('active');
  document.querySelectorAll('.seg-row').forEach(tr => {{
    tr.style.display = (kind === 'all' || tr.dataset.kind === kind) ? '' : 'none';
  }});
}}
</script>
</body>
</html>"""

    os.makedirs(os.path.dirname(os.path.abspath(out_html_path)), exist_ok=True)
    with open(out_html_path, "w", encoding="utf-8") as hf:
        hf.write(html_doc)

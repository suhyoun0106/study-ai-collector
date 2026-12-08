"""
공부시간 측정 AI 앱 (v2) — 순수 Python 네이티브 OpenXML 차트 & 히트맵 엑셀 엔진 (xlsx_chart_engine.py)

외부 패키지(openpyxl, xlsxwriter, matplotlib 등) 설치 없이 Python 3 표준 라이브러리만으로:
  1) 다중 섹션 표 + Z-Score 컬러 히트맵 셀 스타일링
  2) 네이티브 Excel DrawingML 차트 6종:
     - 도넛 차트 (doughnut)
     - 세로/가로 막대 차트 (col / bar)
     - 히스토그램 막대 차트 (histogram — 좁은 간격 막대)
     - 부드러운 밀도·추이 곡선 차트 (line_curve — smooth spline)
     - 방사형 레이더 차트 (radar)
     - 2D 군집 산점도 차트 (scatter)
가 내장된 표준 `.xlsx` 통합문서를 생성합니다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import os
import re
from typing import Any
from xml.sax.saxutils import escape as xml_escape
import zipfile


# =====================================================================
# 스타일 ID 상수 (styles.xml cellXfs 인덱스와 1:1 대응)
# =====================================================================
STYLE_DEFAULT = 0          # 기본 흰색 배경 본문 셀
STYLE_HEADER = 1           # 진한 네이비 테이블 헤더 (#1E293B, 흰색 굵은 글씨)
STYLE_BANNER = 2           # 섹션 배너 (#0F172A, 흰색 11pt 굵은 글씨)
STYLE_SUBBANNER = 3        # 서브 배너/요약 강조 (#EEF2FF, 진청색 굵은 글씨)
STYLE_STUDY = 4            # 본업 몰입 C/X 배지 (#DCFCE7 연초록)
STYLE_PREP = 5             # 작업 준비 R1 배지 (#DBEAFE 연파랑)
STYLE_DISTRACT = 6         # 딴짓·비집중 D 배지 (#FEE2E2 연코랄)
STYLE_WARN = 7             # 주의·과도기 (#FEF3C7 연노랑)
STYLE_MUTED = 8            # 회색 보조/제외 (#F3F4F6 연회색)
STYLE_HEAT_POS2 = 9        # Z >= +1.2 강한 양(+) 지문 (#FECACA 진코랄)
STYLE_HEAT_POS1 = 10       # +0.5 <= Z < +1.2 약한 양(+) (#FEF08A 연노랑)
STYLE_HEAT_NEG1 = 11       # -1.2 < Z <= -0.5 약한 음(-) (#E0F2FE 연하늘)
STYLE_HEAT_NEG2 = 12       # Z <= -1.2 강한 음(-) (#BFDBFE 진하늘)
STYLE_GOOD_BOLD = 13       # 우수/충분 강조 (#BBF7D0 초록 굵은 글씨)
STYLE_BAD_BOLD = 14        # 부족/경고 강조 (#FECDD3 핑크레드 굵은 글씨)
STYLE_CHART_DATA_HDR = 15  # 우측 차트 원본 데이터 헤더 (#64748B 회청색)

# 차트 시리즈 기본 컬러 팔레트 (6자리 RGB Hex)
PALETTE_HEX: tuple[str, ...] = (
    "2563EB",  # Blue
    "EF4444",  # Red
    "10B981",  # Emerald
    "F59E0B",  # Amber
    "8B5CF6",  # Violet
    "EC4899",  # Pink
    "06B6D4",  # Cyan
    "84CC16",  # Lime
    "F97316",  # Orange
    "6366F1",  # Indigo
)

_INVALID_SHEET_CHARS = re.compile(r'[:\\/?*\[\]]+')


def sanitize_sheet_title(title: str, used_titles: set[str]) -> str:
    """Excel 시트명 규격(최대 31자, 특수문자 금지, 중복 금지)에 맞게 정규화합니다."""
    cleaned = _INVALID_SHEET_CHARS.sub("_", (title or "").strip()).strip("'")
    if not cleaned:
        cleaned = "Sheet"
    base = cleaned[:31]
    cand = base
    seq = 2
    while cand.lower() in {u.lower() for u in used_titles}:
        suffix = f"_{seq}"
        cand = base[: 31 - len(suffix)] + suffix
        seq += 1
    used_titles.add(cand)
    return cand


def col_letter(col_idx_1based: int) -> str:
    res: list[str] = []
    n = max(1, col_idx_1based)
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res.append(chr(65 + rem))
    return "".join(reversed(res))


def z_to_heat_style(z_val: float) -> int:
    if math.isnan(z_val) or math.isinf(z_val):
        return STYLE_DEFAULT
    if z_val >= 1.20:
        return STYLE_HEAT_POS2
    if z_val >= 0.50:
        return STYLE_HEAT_POS1
    if z_val <= -1.20:
        return STYLE_HEAT_NEG2
    if z_val <= -0.50:
        return STYLE_HEAT_NEG1
    return STYLE_DEFAULT


def _quote_sheet_name(sheet_name: str) -> str:
    escaped = sheet_name.replace("'", "''")
    return f"'{escaped}'"


def _is_clean_number(val: Any) -> tuple[bool, float]:
    if isinstance(val, bool):
        return False, 0.0
    if isinstance(val, (int, float)):
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return False, 0.0
        return True, f
    if isinstance(val, str):
        s = val.strip()
        if not s or s in ("-", "+", "NaN", "nan", "None"):
            return False, 0.0
        if len(s) > 1 and s[0] == "0" and s[1] not in (".",):
            return False, 0.0
        try:
            f = float(s)
            if math.isnan(f) or math.isinf(f):
                return False, 0.0
            return True, f
        except ValueError:
            return False, 0.0
    return False, 0.0


@dataclass
class ChartSeriesSpec:
    name: str
    values: list[float]
    x_values: list[float] | None = None  # scatter 전용 X축 수치
    color_hex: str = ""


@dataclass
class ChartSpec:
    chart_type: str  # "doughnut" | "col" | "bar" | "histogram" | "line_curve" | "radar" | "scatter"
    title: str
    categories: list[str]
    series: list[ChartSeriesSpec]
    anchor_col1: int   # 0-based 시작 열 (예: 19 -> T열)
    anchor_row1: int   # 0-based 시작 행
    anchor_col2: int   # 0-based 끝 열 (예: 27 -> AB열)
    anchor_row2: int   # 0-based 끝 행
    stacked: str = ""  # "" | "stacked" | "percentStacked"
    legend_pos: str = "b"


class SheetBuilder:
    """
    단일 워크시트 위에 좌측 다중 분석 표(A~R열)와 우측 네이티브 차트 갤러리(T~AI열),
    그리고 우측 외곽 차트 데이터 영역(AK열~)을 충돌 없이 배치하는 빌더입니다.
    """

    def __init__(self, title: str, freeze_row: int = 0) -> None:
        self.title = title
        self.freeze_row = freeze_row
        # cells[(row_1based, col_1based)] = (value, style_id)
        self.cells: dict[tuple[int, int], tuple[Any, int]] = {}
        self.row_heights: dict[int, float] = {}
        self.col_widths: dict[int, float] = {}
        self.merges: list[str] = []
        self.charts: list[ChartSpec] = []
        self.cursor_row: int = 1
        self._chart_data_col_cursor: int = 37  # AK열(37)부터 차트 백업 시리즈 기록

    def set_cell(self, row_1b: int, col_1b: int, value: Any, style_id: int = STYLE_DEFAULT) -> None:
        self.cells[(row_1b, col_1b)] = (value, style_id)

    def set_col_widths(self, width_map: dict[int, float]) -> None:
        for c_idx, w in width_map.items():
            self.col_widths[c_idx] = max(self.col_widths.get(c_idx, 0.0), w)

    def add_title_banner(self, title_text: str, subtitle_text: str = "", span_cols: int = 16) -> int:
        r = self.cursor_row
        self.set_cell(r, 1, title_text, STYLE_BANNER)
        for c in range(2, span_cols + 1):
            self.set_cell(r, c, "", STYLE_BANNER)
        self.merges.append(f"A{r}:{col_letter(span_cols)}{r}")
        self.row_heights[r] = 28.0
        self.cursor_row += 1

        if subtitle_text:
            r2 = self.cursor_row
            self.set_cell(r2, 1, subtitle_text, STYLE_SUBBANNER)
            for c in range(2, span_cols + 1):
                self.set_cell(r2, c, "", STYLE_SUBBANNER)
            self.merges.append(f"A{r2}:{col_letter(span_cols)}{r2}")
            self.row_heights[r2] = 21.0
            self.cursor_row += 1

        self.cursor_row += 1
        return r

    def add_section_table(
        self,
        section_title: str,
        headers: list[str],
        rows: list[list[Any]],
        row_styles: list[int] | None = None,
        cell_styles: dict[tuple[int, int], int] | None = None,
        col_widths: list[float] | None = None,
        note_line: str = "",
    ) -> tuple[int, int]:
        """섹션 제목 배너 + 헤더 행 + 본문 행을 순서대로 배치하고 (header_row_1b, last_row_1b)를 반환합니다."""
        n_cols = max(1, len(headers))
        r_sec = self.cursor_row
        self.set_cell(r_sec, 1, section_title, STYLE_BANNER)
        for c in range(2, n_cols + 1):
            self.set_cell(r_sec, c, "", STYLE_BANNER)
        if n_cols > 1:
            self.merges.append(f"A{r_sec}:{col_letter(n_cols)}{r_sec}")
        self.row_heights[r_sec] = 24.0
        self.cursor_row += 1

        if note_line:
            r_note = self.cursor_row
            self.set_cell(r_note, 1, note_line, STYLE_SUBBANNER)
            for c in range(2, n_cols + 1):
                self.set_cell(r_note, c, "", STYLE_SUBBANNER)
            if n_cols > 1:
                self.merges.append(f"A{r_note}:{col_letter(n_cols)}{r_note}")
            self.row_heights[r_note] = 19.5
            self.cursor_row += 1

        r_hdr = self.cursor_row
        for ci, h in enumerate(headers, start=1):
            self.set_cell(r_hdr, ci, h, STYLE_HEADER)
            est_w = (
                col_widths[ci - 1]
                if (col_widths and ci - 1 < len(col_widths))
                else max(10.5, min(34.0, len(str(h)) * 1.45 + 3.0))
            )
            self.col_widths[ci] = max(self.col_widths.get(ci, 0.0), est_w)
        self.row_heights[r_hdr] = 23.0
        self.cursor_row += 1

        c_overrides = cell_styles or {}
        for ri, r_vals in enumerate(rows):
            rr = self.cursor_row
            base_sid = row_styles[ri] if (row_styles and ri < len(row_styles)) else STYLE_DEFAULT
            for ci_zero, val in enumerate(r_vals):
                sid = c_overrides.get((ri, ci_zero), base_sid)
                self.set_cell(rr, ci_zero + 1, val, sid)
            self.row_heights[rr] = 19.5
            self.cursor_row += 1

        last_r = max(r_hdr, self.cursor_row - 1)
        self.cursor_row += 1  # 테이블 간 1행 여백
        return r_hdr, last_r

    def add_chart(self, spec: ChartSpec) -> None:
        self.charts.append(spec)

    def materialize_chart_backing_cells(self, final_sheet_name: str) -> list[str]:
        """
        차트 시리즈 데이터를 AK열(37열) 이후 보조 데이터 영역에 기록하고,
        각 ChartSpec을 OpenXML `<c:chartSpace>` XML 문자열 리스트로 변환합니다.
        """
        # S열(19열)을 시각적 여백으로 확보
        self.col_widths.setdefault(19, 3.0)
        chart_xmls: list[str] = []

        for c_idx, spec in enumerate(self.charts, start=1):
            base_col = self._chart_data_col_cursor
            self.set_cell(1, base_col, f"[Chart {c_idx}] {spec.title}", STYLE_CHART_DATA_HDR)
            self.col_widths[base_col] = 16.0

            if spec.chart_type == "scatter":
                # scatter는 각 시리즈마다 (X열, Y열) 2열씩 기록
                ser_ranges: list[tuple[ChartSeriesSpec, str, str]] = []
                cur_c = base_col
                for s_i, ser in enumerate(spec.series):
                    x_vals = ser.x_values or [float(i) for i in range(len(ser.values))]
                    n_pts = min(len(x_vals), len(ser.values))
                    self.set_cell(2, cur_c, f"{ser.name}_X", STYLE_CHART_DATA_HDR)
                    self.set_cell(2, cur_c + 1, f"{ser.name}_Y", STYLE_CHART_DATA_HDR)
                    self.col_widths[cur_c] = 10.0
                    self.col_widths[cur_c + 1] = 10.0
                    for pi in range(n_pts):
                        self.set_cell(3 + pi, cur_c, round(float(x_vals[pi]), 4), STYLE_DEFAULT)
                        self.set_cell(3 + pi, cur_c + 1, round(float(ser.values[pi]), 4), STYLE_DEFAULT)
                    end_r = max(3, 2 + n_pts)
                    xc_let = col_letter(cur_c)
                    yc_let = col_letter(cur_c + 1)
                    q_sh = _quote_sheet_name(final_sheet_name)
                    x_ref = f"{q_sh}!${xc_let}$3:${xc_let}${end_r}"
                    y_ref = f"{q_sh}!${yc_let}$3:${yc_let}${end_r}"
                    ser_trimmed = ChartSeriesSpec(
                        name=ser.name,
                        values=[round(float(v), 4) for v in ser.values[:n_pts]],
                        x_values=[round(float(v), 4) for v in x_vals[:n_pts]],
                        color_hex=ser.color_hex or PALETTE_HEX[s_i % len(PALETTE_HEX)],
                    )
                    ser_ranges.append((ser_trimmed, x_ref, y_ref))
                    cur_c += 2
                self._chart_data_col_cursor = cur_c + 1
                chart_xmls.append(_build_scatter_chart_xml(spec, ser_ranges))
            else:
                cats = list(spec.categories)
                n_cats = len(cats)
                self.set_cell(2, base_col, "Category", STYLE_CHART_DATA_HDR)
                for ri, cat_label in enumerate(cats):
                    self.set_cell(3 + ri, base_col, str(cat_label), STYLE_DEFAULT)
                end_r = max(3, 2 + n_cats)
                cat_let = col_letter(base_col)
                q_sh = _quote_sheet_name(final_sheet_name)
                cat_ref = f"{q_sh}!${cat_let}$3:${cat_let}${end_r}"

                cat_ser_ranges: list[tuple[ChartSeriesSpec, str]] = []
                cur_c = base_col + 1
                for s_i, ser in enumerate(spec.series):
                    self.set_cell(2, cur_c, ser.name, STYLE_CHART_DATA_HDR)
                    self.col_widths[cur_c] = 11.0
                    vals_padded = [
                        round(float(ser.values[i]), 4) if i < len(ser.values) else 0.0
                        for i in range(n_cats)
                    ]
                    for ri, v in enumerate(vals_padded):
                        self.set_cell(3 + ri, cur_c, v, STYLE_DEFAULT)
                    v_let = col_letter(cur_c)
                    val_ref = f"{q_sh}!${v_let}$3:${v_let}${end_r}"
                    ser_clean = ChartSeriesSpec(
                        name=ser.name,
                        values=vals_padded,
                        color_hex=ser.color_hex or PALETTE_HEX[s_i % len(PALETTE_HEX)],
                    )
                    cat_ser_ranges.append((ser_clean, val_ref))
                    cur_c += 1

                self._chart_data_col_cursor = cur_c + 1
                chart_xmls.append(_build_category_chart_xml(spec, cats, cat_ref, cat_ser_ranges))

        return chart_xmls

    def build_worksheet_xml(self, has_drawing: bool) -> str:
        max_r = max((r for (r, _) in self.cells.keys()), default=1)
        max_c = max((c for (_, c) in self.cells.keys()), default=1)

        cols_parts: list[str] = []
        for ci in range(1, max_c + 1):
            w = self.col_widths.get(ci, 11.5)
            cols_parts.append(f'<col min="{ci}" max="{ci}" width="{w:.1f}" customWidth="1"/>')
        cols_xml = f"<cols>{''.join(cols_parts)}</cols>"

        rows_by_r: dict[int, list[tuple[int, Any, int]]] = {}
        for (r, c), (val, sid) in self.cells.items():
            rows_by_r.setdefault(r, []).append((c, val, sid))

        row_xml_parts: list[str] = []
        for r in range(1, max_r + 1):
            items = rows_by_r.get(r)
            if not items and r not in self.row_heights:
                continue
            ht = self.row_heights.get(r, 19.0)
            c_xml: list[str] = []
            if items:
                items.sort(key=lambda x: x[0])
                for c, val, sid in items:
                    ref = f"{col_letter(c)}{r}"
                    is_num, f_num = _is_clean_number(val)
                    if is_num:
                        num_str = str(int(f_num)) if f_num.is_integer() and abs(f_num) < 1e12 else f"{f_num:.6g}"
                        if "e" in num_str or "E" in num_str:
                            num_str = f"{f_num:.4f}"
                        c_xml.append(f'<c r="{ref}" s="{sid}"><v>{num_str}</v></c>')
                    else:
                        s_txt = "" if val is None else str(val)
                        c_xml.append(
                            f'<c r="{ref}" s="{sid}" t="inlineStr"><is><t>{xml_escape(s_txt)}</t></is></c>'
                        )
            row_xml_parts.append(f'<row r="{r}" ht="{ht:.1f}" customHeight="1">{"".join(c_xml)}</row>')

        if self.freeze_row > 0:
            top_cell = f"A{self.freeze_row + 1}"
            sheet_views = (
                '<sheetViews><sheetView workbookViewId="0">'
                f'<pane ySplit="{self.freeze_row}" topLeftCell="{top_cell}" activePane="bottomLeft" state="frozen"/>'
                "</sheetView></sheetViews>"
            )
        else:
            sheet_views = '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'

        merges_xml = ""
        if self.merges:
            m_items = "".join(f'<mergeCell ref="{m}"/>' for m in self.merges)
            merges_xml = f'<mergeCells count="{len(self.merges)}">{m_items}</mergeCells>'

        drawing_xml = '<drawing r:id="rId1"/>' if has_drawing else ""
        dim_ref = f"A1:{col_letter(max_c)}{max_r}"

        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<dimension ref="{dim_ref}"/>'
            f"{sheet_views}"
            f"{cols_xml}"
            f"<sheetData>{''.join(row_xml_parts)}</sheetData>"
            f"{merges_xml}"
            f"{drawing_xml}"
            "</worksheet>"
        )


# =====================================================================
# OpenXML DrawingML 차트 XML 생성기 (ECMA-376 스키마 순서 엄수)
# =====================================================================

def _str_ref_xml(formula: str, cats: list[str]) -> str:
    pts = "".join(
        f'<c:pt idx="{i}"><c:v>{xml_escape(str(c))}</c:v></c:pt>' for i, c in enumerate(cats)
    )
    return (
        "<c:strRef>"
        f"<c:f>{xml_escape(formula)}</c:f>"
        f'<c:strCache><c:ptCount val="{len(cats)}"/>{pts}</c:strCache>'
        "</c:strRef>"
    )


def _num_ref_xml(formula: str, vals: list[float]) -> str:
    pts = "".join(f'<c:pt idx="{i}"><c:v>{v:.4f}</c:v></c:pt>' for i, v in enumerate(vals))
    return (
        "<c:numRef>"
        f"<c:f>{xml_escape(formula)}</c:f>"
        f'<c:numCache><c:formatCode>General</c:formatCode><c:ptCount val="{len(vals)}"/>{pts}</c:numCache>'
        "</c:numRef>"
    )


def _chart_title_xml(title: str) -> str:
    return (
        "<c:title>"
        "<c:tx><c:rich><a:bodyPr/><a:lstStyle/>"
        '<a:p><a:pPr><a:defRPr sz="1050" b="1"/></a:pPr>'
        f'<a:r><a:rPr lang="ko-KR" sz="1050" b="1"><a:solidFill><a:srgbClr val="0F172A"/></a:solidFill></a:rPr>'
        f"<a:t>{xml_escape(title)}</a:t></a:r></a:p>"
        "</c:rich></c:tx>"
        "<c:layout/>"
        '<c:overlay val="0"/>'
        "</c:title>"
    )


def _cat_val_axes_xml(ax1: int, ax2: int, is_horizontal_bar: bool = False) -> str:
    cat_pos = "l" if is_horizontal_bar else "b"
    val_pos = "b" if is_horizontal_bar else "l"
    return (
        "<c:catAx>"
        f'<c:axId val="{ax1}"/>'
        '<c:scaling><c:orientation val="minMax"/></c:scaling>'
        '<c:delete val="0"/>'
        f'<c:axPos val="{cat_pos}"/>'
        '<c:numFmt formatCode="General" sourceLinked="1"/>'
        '<c:majorTickMark val="out"/>'
        '<c:minorTickMark val="none"/>'
        '<c:tickLblPos val="nextTo"/>'
        f'<c:crossAx val="{ax2}"/>'
        '<c:crosses val="autoZero"/>'
        '<c:auto val="1"/>'
        '<c:lblAlgn val="ctr"/>'
        '<c:lblOffset val="100"/>'
        "</c:catAx>"
        "<c:valAx>"
        f'<c:axId val="{ax2}"/>'
        '<c:scaling><c:orientation val="minMax"/></c:scaling>'
        '<c:delete val="0"/>'
        f'<c:axPos val="{val_pos}"/>'
        "<c:majorGridlines/>"
        '<c:numFmt formatCode="General" sourceLinked="1"/>'
        '<c:majorTickMark val="out"/>'
        '<c:minorTickMark val="none"/>'
        '<c:tickLblPos val="nextTo"/>'
        f'<c:crossAx val="{ax1}"/>'
        '<c:crosses val="autoZero"/>'
        '<c:crossBetween val="between"/>'
        "</c:valAx>"
    )


def _build_category_chart_xml(
    spec: ChartSpec,
    cats: list[str],
    cat_ref: str,
    ser_ranges: list[tuple[ChartSeriesSpec, str]],
) -> str:
    ax1, ax2 = 100101, 100102
    ctype = spec.chart_type

    if ctype == "doughnut":
        ser_parts: list[str] = []
        for s_i, (ser, val_ref) in enumerate(ser_ranges):
            # 도넛 슬라이스별 구분 색상 지정
            dpt_xml = "".join(
                f'<c:dPt><c:idx val="{pi}"/>'
                f'<c:spPr><a:solidFill><a:srgbClr val="{PALETTE_HEX[pi % len(PALETTE_HEX)]}"/></a:solidFill></c:spPr>'
                "</c:dPt>"
                for pi in range(len(cats))
            )
            ser_parts.append(
                "<c:ser>"
                f'<c:idx val="{s_i}"/><c:order val="{s_i}"/>'
                f"<c:tx><c:v>{xml_escape(ser.name)}</c:v></c:tx>"
                f"{dpt_xml}"
                f"<c:cat>{_str_ref_xml(cat_ref, cats)}</c:cat>"
                f"<c:val>{_num_ref_xml(val_ref, ser.values)}</c:val>"
                "</c:ser>"
            )
        plot_inner = (
            "<c:doughnutChart>"
            '<c:varyColors val="1"/>'
            f"{''.join(ser_parts)}"
            '<c:firstSliceAng val="0"/>'
            '<c:holeSize val="55"/>'
            "</c:doughnutChart>"
        )
    elif ctype in ("col", "bar", "histogram"):
        bar_dir = "bar" if ctype == "bar" else "col"
        grouping = spec.stacked if spec.stacked in ("stacked", "percentStacked") else "clustered"
        gap_w = "12" if ctype == "histogram" else "95"
        overlap = "100" if grouping in ("stacked", "percentStacked") else "0"
        ser_parts = []
        for s_i, (ser, val_ref) in enumerate(ser_ranges):
            clr = (ser.color_hex or PALETTE_HEX[s_i % len(PALETTE_HEX)]).upper()
            ser_parts.append(
                "<c:ser>"
                f'<c:idx val="{s_i}"/><c:order val="{s_i}"/>'
                f"<c:tx><c:v>{xml_escape(ser.name)}</c:v></c:tx>"
                f'<c:spPr><a:solidFill><a:srgbClr val="{clr}"/></a:solidFill></c:spPr>'
                f"<c:cat>{_str_ref_xml(cat_ref, cats)}</c:cat>"
                f"<c:val>{_num_ref_xml(val_ref, ser.values)}</c:val>"
                "</c:ser>"
            )
        plot_inner = (
            "<c:barChart>"
            f'<c:barDir val="{bar_dir}"/>'
            f'<c:grouping val="{grouping}"/>'
            '<c:varyColors val="0"/>'
            f"{''.join(ser_parts)}"
            f'<c:gapWidth val="{gap_w}"/>'
            f'<c:overlap val="{overlap}"/>'
            f'<c:axId val="{ax1}"/><c:axId val="{ax2}"/>'
            "</c:barChart>"
            + _cat_val_axes_xml(ax1, ax2, is_horizontal_bar=(bar_dir == "bar"))
        )
    elif ctype == "radar":
        ser_parts = []
        for s_i, (ser, val_ref) in enumerate(ser_ranges):
            clr = (ser.color_hex or PALETTE_HEX[s_i % len(PALETTE_HEX)]).upper()
            ser_parts.append(
                "<c:ser>"
                f'<c:idx val="{s_i}"/><c:order val="{s_i}"/>'
                f"<c:tx><c:v>{xml_escape(ser.name)}</c:v></c:tx>"
                f'<c:spPr><a:ln w="25400"><a:solidFill><a:srgbClr val="{clr}"/></a:solidFill></a:ln></c:spPr>'
                '<c:marker><c:symbol val="circle"/><c:size val="4"/></c:marker>'
                f"<c:cat>{_str_ref_xml(cat_ref, cats)}</c:cat>"
                f"<c:val>{_num_ref_xml(val_ref, ser.values)}</c:val>"
                "</c:ser>"
            )
        plot_inner = (
            "<c:radarChart>"
            '<c:radarStyle val="marker"/>'
            '<c:varyColors val="0"/>'
            f"{''.join(ser_parts)}"
            f'<c:axId val="{ax1}"/><c:axId val="{ax2}"/>'
            "</c:radarChart>"
            + _cat_val_axes_xml(ax1, ax2, is_horizontal_bar=False)
        )
    else:
        # "line_curve" (밀도 곡선 / 세션 추이 곡선)
        ser_parts = []
        for s_i, (ser, val_ref) in enumerate(ser_ranges):
            clr = (ser.color_hex or PALETTE_HEX[s_i % len(PALETTE_HEX)]).upper()
            ser_parts.append(
                "<c:ser>"
                f'<c:idx val="{s_i}"/><c:order val="{s_i}"/>'
                f"<c:tx><c:v>{xml_escape(ser.name)}</c:v></c:tx>"
                f'<c:spPr><a:ln w="28575"><a:solidFill><a:srgbClr val="{clr}"/></a:solidFill></a:ln></c:spPr>'
                '<c:marker><c:symbol val="circle"/><c:size val="3"/></c:marker>'
                f"<c:cat>{_str_ref_xml(cat_ref, cats)}</c:cat>"
                f"<c:val>{_num_ref_xml(val_ref, ser.values)}</c:val>"
                '<c:smooth val="1"/>'
                "</c:ser>"
            )
        plot_inner = (
            "<c:lineChart>"
            '<c:grouping val="standard"/>'
            '<c:varyColors val="0"/>'
            f"{''.join(ser_parts)}"
            '<c:marker val="1"/>'
            '<c:smooth val="1"/>'
            f'<c:axId val="{ax1}"/><c:axId val="{ax2}"/>'
            "</c:lineChart>"
            + _cat_val_axes_xml(ax1, ax2, is_horizontal_bar=False)
        )

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<c:roundedCorners val="0"/>'
        "<c:chart>"
        f"{_chart_title_xml(spec.title)}"
        '<c:autoTitleDeleted val="0"/>'
        f"<c:plotArea><c:layout/>{plot_inner}</c:plotArea>"
        f'<c:legend><c:legendPos val="{spec.legend_pos}"/><c:layout/><c:overlay val="0"/></c:legend>'
        '<c:plotVisOnly val="1"/>'
        "</c:chart>"
        "</c:chartSpace>"
    )


def _build_scatter_chart_xml(
    spec: ChartSpec,
    ser_ranges: list[tuple[ChartSeriesSpec, str, str]],
) -> str:
    ax1, ax2 = 200201, 200202
    ser_parts: list[str] = []
    for s_i, (ser, x_ref, y_ref) in enumerate(ser_ranges):
        clr = (ser.color_hex or PALETTE_HEX[s_i % len(PALETTE_HEX)]).upper()
        x_vals = ser.x_values or [0.0] * len(ser.values)
        ser_parts.append(
            "<c:ser>"
            f'<c:idx val="{s_i}"/><c:order val="{s_i}"/>'
            f"<c:tx><c:v>{xml_escape(ser.name)}</c:v></c:tx>"
            "<c:spPr><a:ln><a:noFill/></a:ln></c:spPr>"
            '<c:marker><c:symbol val="circle"/><c:size val="8"/>'
            f'<c:spPr><a:solidFill><a:srgbClr val="{clr}"/></a:solidFill></c:spPr></c:marker>'
            f"<c:xVal>{_num_ref_xml(x_ref, x_vals)}</c:xVal>"
            f"<c:yVal>{_num_ref_xml(y_ref, ser.values)}</c:yVal>"
            '<c:smooth val="0"/>'
            "</c:ser>"
        )

    axes_xml = (
        "<c:valAx>"
        f'<c:axId val="{ax1}"/>'
        '<c:scaling><c:orientation val="minMax"/></c:scaling>'
        '<c:delete val="0"/>'
        '<c:axPos val="b"/>'
        "<c:majorGridlines/>"
        '<c:numFmt formatCode="0.00" sourceLinked="0"/>'
        '<c:majorTickMark val="out"/>'
        '<c:minorTickMark val="none"/>'
        '<c:tickLblPos val="nextTo"/>'
        f'<c:crossAx val="{ax2}"/>'
        '<c:crosses val="autoZero"/>'
        '<c:crossBetween val="midCat"/>'
        "</c:valAx>"
        "<c:valAx>"
        f'<c:axId val="{ax2}"/>'
        '<c:scaling><c:orientation val="minMax"/></c:scaling>'
        '<c:delete val="0"/>'
        '<c:axPos val="l"/>'
        "<c:majorGridlines/>"
        '<c:numFmt formatCode="0.00" sourceLinked="0"/>'
        '<c:majorTickMark val="out"/>'
        '<c:minorTickMark val="none"/>'
        '<c:tickLblPos val="nextTo"/>'
        f'<c:crossAx val="{ax1}"/>'
        '<c:crosses val="autoZero"/>'
        '<c:crossBetween val="midCat"/>'
        "</c:valAx>"
    )

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<c:roundedCorners val="0"/>'
        "<c:chart>"
        f"{_chart_title_xml(spec.title)}"
        '<c:autoTitleDeleted val="0"/>'
        "<c:plotArea><c:layout/>"
        "<c:scatterChart>"
        '<c:scatterStyle val="lineMarker"/>'
        '<c:varyColors val="0"/>'
        f"{''.join(ser_parts)}"
        f'<c:axId val="{ax1}"/><c:axId val="{ax2}"/>'
        "</c:scatterChart>"
        f"{axes_xml}"
        "</c:plotArea>"
        f'<c:legend><c:legendPos val="{spec.legend_pos}"/><c:layout/><c:overlay val="0"/></c:legend>'
        '<c:plotVisOnly val="1"/>'
        "</c:chart>"
        "</c:chartSpace>"
    )


def _build_drawing_xml(charts: list[ChartSpec]) -> str:
    anchors: list[str] = []
    for k, ch in enumerate(charts, start=1):
        anchors.append(
            "<xdr:twoCellAnchor>"
            f"<xdr:from><xdr:col>{ch.anchor_col1}</xdr:col><xdr:colOff>0</xdr:colOff>"
            f"<xdr:row>{ch.anchor_row1}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>"
            f"<xdr:to><xdr:col>{ch.anchor_col2}</xdr:col><xdr:colOff>0</xdr:colOff>"
            f"<xdr:row>{ch.anchor_row2}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:to>"
            '<xdr:graphicFrame macro="">'
            "<xdr:nvGraphicFramePr>"
            f'<xdr:cNvPr id="{k + 1}" name="Chart {k}"/>'
            "<xdr:cNvGraphicFramePr/>"
            "</xdr:nvGraphicFramePr>"
            '<xdr:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/></xdr:xfrm>'
            "<a:graphic>"
            '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/chart">'
            f'<c:chart r:id="rId{k}"/>'
            "</a:graphicData>"
            "</a:graphic>"
            "</xdr:graphicFrame>"
            "<xdr:clientData/>"
            "</xdr:twoCellAnchor>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart">'
        f"{''.join(anchors)}"
        "</xdr:wsDr>"
    )


def _build_styles_xml() -> str:
    # OpenXML 필수 규격: fill 0(none), fill 1(gray125) 예약 후 index 2부터 커스텀 색상 배치
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="10">
    <font><sz val="10"/><color rgb="FF111827"/><name val="Apple SD Gothic Neo"/></font>
    <font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Apple SD Gothic Neo"/></font>
    <font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Apple SD Gothic Neo"/></font>
    <font><b/><sz val="9.5"/><color rgb="FF1E3A8A"/><name val="Apple SD Gothic Neo"/></font>
    <font><b/><sz val="10"/><color rgb="FF065F46"/><name val="Apple SD Gothic Neo"/></font>
    <font><b/><sz val="10"/><color rgb="FF991B1B"/><name val="Apple SD Gothic Neo"/></font>
    <font><sz val="10"/><color rgb="FF92400E"/><name val="Apple SD Gothic Neo"/></font>
    <font><sz val="9.5"/><color rgb="FF4B5563"/><name val="Apple SD Gothic Neo"/></font>
    <font><b/><sz val="9.5"/><color rgb="FF7F1D1D"/><name val="Apple SD Gothic Neo"/></font>
    <font><b/><sz val="9.5"/><color rgb="FF1E40AF"/><name val="Apple SD Gothic Neo"/></font>
  </fonts>
  <fills count="17">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF1E293B"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF0F172A"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFEEF2FF"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFDCFCE7"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFDBEAFE"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFEE2E2"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFEF3C7"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF3F4F6"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFECACA"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFEF08A"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFE0F2FE"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFBFDBFE"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFBBF7D0"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFECDD3"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF64748B"/><bgColor indexed="64"/></patternFill></fill>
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
  <cellXfs count="16">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="2" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="3" fillId="4" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="4" fillId="5" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="9" fillId="6" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="5" fillId="7" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="6" fillId="8" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="7" fillId="9" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="8" fillId="10" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="0" fillId="11" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="0" fillId="12" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="9" fillId="13" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="4" fillId="14" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="5" fillId="15" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="1" fillId="16" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>
  </cellXfs>
</styleSheet>
"""


def write_workbook_with_charts(out_xlsx_path: str, sheet_builders: list[SheetBuilder]) -> None:
    """여러 `SheetBuilder`를 묶어 차트·히트맵 포함 표준 OpenXML `.xlsx` 파일로 저장합니다."""
    if not sheet_builders:
        return
    os.makedirs(os.path.dirname(os.path.abspath(out_xlsx_path)), exist_ok=True)

    used_titles: set[str] = set()
    final_titles: list[str] = [sanitize_sheet_title(sb.title, used_titles) for sb in sheet_builders]

    overrides = [
        '  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
    ]
    sheet_tags: list[str] = []
    wb_rels: list[str] = []

    drawing_counter = 0
    chart_counter = 0
    zip_entries: list[tuple[str, str]] = []

    for s_idx, (sb, s_title) in enumerate(zip(sheet_builders, final_titles), start=1):
        overrides.append(
            f'  <Override PartName="/xl/worksheets/sheet{s_idx}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
        sheet_tags.append(f'    <sheet name="{xml_escape(s_title)}" sheetId="{s_idx}" r:id="rId{s_idx}"/>')
        wb_rels.append(
            f'  <Relationship Id="rId{s_idx}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{s_idx}.xml"/>'
        )

        chart_xml_list = sb.materialize_chart_backing_cells(s_title)
        has_drawing = len(chart_xml_list) > 0
        ws_xml = sb.build_worksheet_xml(has_drawing=has_drawing)
        zip_entries.append((f"xl/worksheets/sheet{s_idx}.xml", ws_xml))

        if has_drawing:
            drawing_counter += 1
            d_idx = drawing_counter
            overrides.append(
                f'  <Override PartName="/xl/drawings/drawing{d_idx}.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/>'
            )
            ws_rels_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
                '  <Relationship Id="rId1" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" '
                f'Target="../drawings/drawing{d_idx}.xml"/>\n'
                "</Relationships>"
            )
            zip_entries.append((f"xl/worksheets/_rels/sheet{s_idx}.xml.rels", ws_rels_xml))
            zip_entries.append((f"xl/drawings/drawing{d_idx}.xml", _build_drawing_xml(sb.charts)))

            dr_rel_lines: list[str] = []
            for local_k, ch_xml in enumerate(chart_xml_list, start=1):
                chart_counter += 1
                c_global = chart_counter
                overrides.append(
                    f'  <Override PartName="/xl/charts/chart{c_global}.xml" '
                    'ContentType="application/vnd.openxmlformats-officedocument.drawingml.chart+xml"/>'
                )
                dr_rel_lines.append(
                    f'  <Relationship Id="rId{local_k}" '
                    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart" '
                    f'Target="../charts/chart{c_global}.xml"/>'
                )
                zip_entries.append((f"xl/charts/chart{c_global}.xml", ch_xml))

            dr_rels_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
                + "\n".join(dr_rel_lines)
                + "\n</Relationships>"
            )
            zip_entries.append((f"xl/drawings/_rels/drawing{d_idx}.xml.rels", dr_rels_xml))

    style_rid = len(sheet_builders) + 1
    wb_rels.append(
        f'  <Relationship Id="rId{style_rid}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
    )

    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        '  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
        '  <Default Extension="xml" ContentType="application/xml"/>\n'
        + "\n".join(overrides)
        + "\n</Types>"
    )
    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        '  <Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>\n'
        "</Relationships>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">\n'
        "  <sheets>\n"
        + "\n".join(sheet_tags)
        + "\n  </sheets>\n</workbook>"
    )
    workbook_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        + "\n".join(wb_rels)
        + "\n</Relationships>"
    )

    with zipfile.ZipFile(out_xlsx_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", root_rels_xml)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels_xml)
        zf.writestr("xl/styles.xml", _build_styles_xml())
        for arc_name, xml_body in zip_entries:
            zf.writestr(arc_name, xml_body)

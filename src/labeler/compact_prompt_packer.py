"""
공부시간 측정 AI 앱 (v2) — 초압축 AI 라벨링 프롬프트 패커 & 응답 병합기 (compact_prompt_packer.py)

핵심 설계:
  1. [토큰 85~90% 절약]:
     - 127개 전체 컬럼을 넣지 않고, 1차 규칙(`rule_labeler.py`)에서 미확정(`needs_ai_review=True`)된 구간만 추려
       앞뒤 ±2행 문맥과 함께 **1행당 약 35~45토큰짜리 1줄 요약**으로 압축합니다 (0인 부수 카운터는 생략).
  2. [질문지 변경 완전 무결합]:
     - `teacher_profile_json`, `teacher_pre_survey_json`, `teacher_post_survey_json`, `teacher_extra_meta_json`을
       동적 JSON 사전으로 언패킹하여 세션 헤더에 출력합니다.
     - 수집기에서 문항 수가 10개든 3개든 20개든, 질문 이름이 어떻게 바뀌든 코드 수정 없이 AI에게 그대로 전달됩니다.
"""

from __future__ import annotations

from collections import defaultdict
import json
import os
import re
import ssl
from typing import Any
import urllib.error
import urllib.request

from .class_schema import (
    ACTIVITY_CLASSES_22,
    CLASS_INFO_MAP,
    CONFIDENCE_CONFIRM_THRESHOLD,
    validate_label_decision,
)
from .rule_labeler import RuleDecision, extract_row_indirect_state


def _safe_json_dict(raw: str) -> dict[str, Any]:
    if not raw or not raw.strip():
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _fmt_dynamic_dict(d: dict[str, Any]) -> str:
    if not d:
        return "없음"
    parts: list[str] = []
    for k, v in d.items():
        if isinstance(v, list):
            vs = "/".join(str(x) for x in v if x != "")
        elif isinstance(v, dict):
            vs = str(v.get("trajectory_str") or json.dumps(v, ensure_ascii=False))
        else:
            vs = str(v).strip()
        if vs:
            parts.append(f"{k}={vs}")
    return " | ".join(parts) if parts else "없음"


def _compact_row_line(
    row: dict[str, str],
    dec: RuleDecision,
    is_target: bool,
) -> str:
    """126개 컬럼 1행을 약 35~45토큰의 고밀도 1줄 문자열로 압축합니다 (값이 0인 희소 피처는 자동 생략)."""
    seg_idx = row.get("segment_idx", "0")
    t0 = row.get("seg_start_sec", "0")
    t1 = row.get("seg_end_sec", "0")
    dur = row.get("segment_duration_sec", "0")
    grp = row.get("app_group_tag", "UNKNOWN")
    app = row.get("app_name", "")
    dom_all = row.get("teacher_all_domains_in_seg") or row.get("teacher_url_domain") or ""
    title = (row.get("teacher_sanitized_title") or "")[:42]

    phys: list[str] = []

    def _add_nz(label: str, key: str, thresh: float = 0.01) -> None:
        val_s = row.get(key, "")
        if not val_s:
            return
        try:
            vf = float(val_s)
        except ValueError:
            return
        if abs(vf) > thresh:
            phys.append(f"{label}={val_s}")

    _add_nz("act%", "active_sec_ratio", 0.5)
    _add_nz("kpm", "kpm", 0.5)
    _add_nz("kor%", "korean_key_ratio", 1.0)
    _add_nz("sym%", "code_sym_ratio", 0.5)
    _add_nz("delB", "del_burst_per_min", 0.5)
    _add_nz("copy", "primary_copy_per_min", 0.1)
    _add_nz("paste", "primary_paste_per_min", 0.1)
    _add_nz("save", "primary_save_per_min", 0.1)
    _add_nz("clk", "pure_click_per_min", 0.5)
    _add_nz("drag", "phys_drag_per_min", 0.5)
    _add_nz("scDn", "active_down_scroll_px_per_min", 10.0)
    _add_nz("up%", "up_scroll_ratio", 2.0)
    _add_nz("ibDwell%", "ibeam_dwell_sec_ratio", 2.0)
    _add_nz("zSwp", "text_z_sweep_per_min", 0.2)
    _add_nz("mPath", "mouse_path_px_per_min", 30.0)
    _add_nz("jit", "stroke_jitter_ratio", 0.18)
    _add_nz("winSw", "window_switches_per_min", 0.5)
    _add_nz("selLen", "max_selected_text_len", 0.5)
    if row.get("is_window_hopping_segment") == "1":
        phys.append("hop=1")
    if row.get("video_decoder_on") == "1":
        phys.append(
            f"video=1(audio={row.get('audio_output_on','0')},idle={row.get('continuous_media_no_input_sec', '0')}s,"
            f"alt10m={row.get('media_typing_alternation_10m', '0')})"
        )
    elif row.get("audio_output_on") == "1":
        phys.append("bgmAudioOnly=1")
    if row.get("sys_dynamic_load_on") == "1":
        phys.append("dynLoad=1")
    ai_send_sec = float(row.get("sec_since_ai_app_send") or 1800.0)
    if 0.0 <= ai_send_sec <= 300.0:
        phys.append(f"aiSendAgo={row.get('sec_since_ai_app_send')}s")
    if float(row.get("total_idle_run_sec") or 0.0) >= 30.0:
        phys.append(
            f"idle={row.get('total_idle_run_sec')}s(imm3s={row.get('resume_3s_immediate','')},"
            f"mFirst={row.get('post_idle_mouse_first_flag','')},leftW={row.get('post_idle_left_work_app','')})"
        )

    ctx_bits: list[str] = []
    if row.get("prev_15m_work_active_ratio"):
        ctx_bits.append(f"prev15mW={row['prev_15m_work_active_ratio']}%")
    if row.get("return_to_work_within_10m", "") != "":
        ctx_bits.append(f"ret10m={row.get('return_to_work_within_10m', '')}")
    if row.get("converged_paste_within_5m") == "1":
        ctx_bits.append("paste5m=1")

    st_ctx = extract_row_indirect_state(row)
    state_parts: list[str] = []
    if st_ctx["slot_20m_score"] > 0:
        live_mk = "*" if st_ctx["slot_from_live_popup"] else ""
        state_parts.append(f"s20m={st_ctx['slot_20m_score']}/5{live_mk}({st_ctx['slot_20m_lbl']})")
    if st_ctx["pre_fatigue_lbl"] or st_ctx["post_fatigue_lbl"]:
        state_parts.append(f"fat={st_ctx['pre_fatigue_lbl'] or '?'}->{st_ctx['post_fatigue_lbl'] or '?'}")
    if state_parts:
        ctx_bits.append(",".join(state_parts))

    if row.get("teacher_gap_label"):
        ctx_bits.append(f"gapHint={row['teacher_gap_label']}")
    if row.get("teacher_window_intent"):
        ctx_bits.append(f"winHint={row['teacher_window_intent']}")
    if dec.uncertain_reason == "U2_LABEL_CONFLICT":
        ctx_bits.append("⚠사후응답충돌(대충클릭의심)")

    head = "★TARGET" if is_target else f"  ctx({dec.activity_class})"
    loc = f"{grp}({app})"
    if dom_all:
        loc += f" dom={dom_all}"
    if title:
        loc += f' ttl="{title}"'

    phys_str = ", ".join(phys) if phys else "무입력"
    ctx_str = ", ".join(ctx_bits)
    cand_str = f" | 후보힌트={'/'.join(dec.candidate_hints)}" if is_target and dec.candidate_hints else ""

    return (
        f"{head} [seg={seg_idx} | {t0}~{t1}s({dur}s) | {loc} | {phys_str}"
        + (f" | {ctx_str}" if ctx_str else "")
        + f"{cand_str}]"
    )


def build_compact_prompt_markdown(
    rows: list[dict[str, str]],
    decisions: list[RuleDecision],
    context_radius: int = 2,
) -> tuple[str, int]:
    """
    `needs_ai_review == True`인 행들만 세션별로 모아 앞뒤 ±context_radius 문맥 행과 함께
    AI(Carbon Medium 등)에게 바로 전달할 초압축 마크다운 프롬프트를 생성합니다.
    반환값: `(prompt_markdown, target_count)`
    """
    by_session: dict[str, list[tuple[int, dict[str, str], RuleDecision]]] = defaultdict(list)
    target_cnt = 0
    for global_i, (r, d) in enumerate(zip(rows, decisions)):
        if d.needs_ai_review:
            target_cnt += 1
        by_session[r.get("session_id", "unknown")].append((global_i, r, d))

    if target_cnt == 0:
        return ("", 0)

    cls_guide = " / ".join(f"{c}:{CLASS_INFO_MAP[c][1]}" for c in ACTIVITY_CLASSES_22)
    lines: list[str] = [
        "# 오프라인 AI 데이터 라벨링 배치 요청 (Step 3~4 경계 구간 판독 — 20종 공식 체계)",
        "",
        "아래 `★TARGET`으로 표시된 가변 행(Segment)들에 대해 가장 적합한 **20종 활동 유형 코드(`activity_class`)**와",
        f"**1위 확신도(`confidence`: `0.0~1.0`)**, **학습 가중치(`sample_weight`: 확신도 `≥ {CONFIDENCE_CONFIRM_THRESHOLD:.2f}`이면 `1.0`, `< {CONFIDENCE_CONFIRM_THRESHOLD:.2f}` 경계·과도기면 `0.2`, 물리단서 0+기억안남이면 `0.0`)**,",
        "**불확실 사유(`uncertain_reason`: `1.0`이면 `\"\"`, `0.2`면 `\"U3_BOUNDARY_TIE\"` 또는 `\"U4_NOVEL_PATTERN\"` / `\"U2_LABEL_CONFLICT\"`)**를 판정해 주세요.",
        "",
        "## 핵심 분류 개편 규칙 (필독 — C5·C9·D7 사용 절대 금지)",
        "- **`C6 (자료 탐색·문서 정독)`**: 웹 검색·기술블로그 탐색·복붙 수렴(구 C5)과 논문·PDF·문서 정독(C6)을 하나로 통합했습니다. 본업 목적 웹 탐색 및 문서 읽기는 모두 `C6`입니다.",
        "- **`R2 (AI·작업 처리 대기, 대분류=작업 준비·처리 대기)`**: 구 C9이 `R2`로 변경되었습니다. 완전 무입력 대기뿐 아니라, **AI 응답 생성·빌드·연산 대기 중 실질 키보드 타이핑(`kpm < 5`) 없이 마우스를 살짝 움직이거나, 화면을 가볍게 스크롤하거나, 빈 곳을 클릭하거나, 이 창 저 창 짧게 왔다갔다(`winSw`/`hop=1`)하는 대기 거동도 모두 `R2`**로 판정합니다. (단, 이미 출력된 긴 답변·코드를 드래그·복사·정독하는 구간은 `C4` 또는 `X4`).",
        "- **`D7` 완전 삭제**: 무의미 조작 코드는 폐지되었습니다. 맥락에 따라 작업 준비·환경 정리(`R1`), AI·작업 처리 대기(`R2`), 웹 서핑(`D3`), 또는 본업 저밀도 검토(`X4`/`C2`)로 판정하세요.",
        "",
        "## 판정 우선순위 (3축 삼각 교차검증 — 사후 귀찮음·회상 편향 방어)",
        "1. **1순위(객관적 팩트)**: 실제 물리 입력·도메인·창 제목·미래 수렴(`ret10m`, `paste5m`, `alt10m`, 복귀 반응 `imm3s`/`mFirst`/`leftW`).",
        "2. **2순위(간접 인지·피로 상태)**: 해당 시각 20분 집중도 슬롯(`s20m`, `*`는 실시간 팝업 응답) + 시작/종료 피로도 궤적(`fat`).",
        "3. **3순위(보조 참고)**: 사후 직접 응답(`gapHint`, `winHint`)은 종료 후 귀찮아서 대충 눌렀거나 회상 미화가 섞일 수 있으므로 **절대 맹신 금지**. `⚠사후응답충돌` 표시나 1·2순위와 모순 시 물리·상태 팩트를 우선해 교정하세요.",
        "",
        "## 허용 20종 코드 요약",
        f"- {cls_guide}",
        "",
        "## 출력 형식 (반드시 순수 JSON 배열만 출력)",
        "```json",
        '[',
        '  {"session_id": "세션ID", "segment_idx": 1, "activity_class": "C6", "confidence": 0.78, "sample_weight": 1.0, "uncertain_reason": ""}',
        ']',
        "```",
        "",
        "---",
    ]

    for sid, items in by_session.items():
        target_local_indices = [i for i, (_gi, _r, d) in enumerate(items) if d.needs_ai_review]
        if not target_local_indices:
            continue

        # 표시할 행 인덱스 집합 (타겟 행 ± context_radius 이웃 행)
        show_set: set[int] = set()
        for ti in target_local_indices:
            for k in range(max(0, ti - context_radius), min(len(items), ti + context_radius + 1)):
                show_set.add(k)

        first_row = items[0][1]
        prof_d = _safe_json_dict(first_row.get("teacher_profile_json", ""))
        extra_d = _safe_json_dict(first_row.get("teacher_extra_meta_json", ""))

        # 세션 내 등장하는 모든 동적 사전/사후 설문 요약 (질문 개수/키 무관)
        pre_merged: dict[str, Any] = {}
        post_merged: dict[str, Any] = {}
        for _gi, r, _d in items:
            pre_merged.update(_safe_json_dict(r.get("teacher_pre_survey_json", "")))
            post_merged.update(_safe_json_dict(r.get("teacher_post_survey_json", "")))

        lines.append(f"### Session: `{sid}` (닉네임: `{first_row.get('subject_nickname', '')}`)")
        if prof_d:
            lines.append(f"- **최초 프로필 설문**: {_fmt_dynamic_dict(prof_d)}")
        if pre_merged or post_merged:
            lines.append(
                f"- **행동 전 설문**: {_fmt_dynamic_dict(pre_merged)}  |  **행동 후 설문**: {_fmt_dynamic_dict(post_merged)}"
            )
        if extra_d:
            lines.append(f"- **추가 메타**: {_fmt_dynamic_dict(extra_d)}")
        lines.append("```text")
        prev_shown = -1
        for li in sorted(show_set):
            if prev_shown >= 0 and li > prev_shown + 1:
                lines.append("  ...")
            _gi, r, d = items[li]
            lines.append(_compact_row_line(r, d, is_target=d.needs_ai_review))
            prev_shown = li
        lines.append("```")
        lines.append("")

    return ("\n".join(lines), target_cnt)


def parse_ai_decisions_text(raw_text: str) -> dict[tuple[str, str], tuple[str, str, str]]:
    """
    AI가 반환한 JSON 배열(마크다운 코드블록 포함 가능) 또는 JSONL 텍스트를 파싱·검증하여
    `{(session_id, segment_idx_str): (activity_class, sample_weight_str, uncertain_reason)}` 사전을 반환합니다.
    """
    txt = (raw_text or "").strip()
    if not txt:
        return {}

    fence = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", txt, flags=re.DOTALL)
    if fence:
        txt = fence.group(1).strip()

    records: list[dict[str, Any]] = []
    if txt.startswith("["):
        arr = json.loads(txt)
        if isinstance(arr, list):
            records = [x for x in arr if isinstance(x, dict)]
    else:
        for line in txt.splitlines():
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                records.append(json.loads(line))

    validated: dict[tuple[str, str], tuple[str, str, str]] = {}
    for rec in records:
        sid = str(rec.get("session_id") or "").strip()
        sidx = str(rec.get("segment_idx") if rec.get("segment_idx") is not None else "").strip()
        if not sid or sidx == "":
            continue
        # confidence(0.0~1.0) 필드가 있으면 0.60 기준으로 자동 정규화, 없으면 sample_weight 사용
        raw_score = rec.get("confidence") if rec.get("confidence") is not None else rec.get("sample_weight", 0.2)
        cls_c, w_s, rsn = validate_label_decision(
            str(rec.get("activity_class") or ""),
            raw_score,
            str(rec.get("uncertain_reason") or ""),
        )
        validated[(sid, sidx)] = (cls_c, w_s, rsn)
    return validated


def load_ai_decisions_file(path: str) -> dict[tuple[str, str], tuple[str, str, str]]:
    with open(path, "r", encoding="utf-8") as f:
        return parse_ai_decisions_text(f.read())


def load_ai_notes_and_confidence_file(path: str) -> tuple[dict[tuple[str, str], str], dict[tuple[str, str], str]]:
    """AI 판정 파일에 포함된 선택적 `ai_note`와 `confidence`를 추출해 반환합니다."""
    if not path or not os.path.isfile(path):
        return ({}, {})
    txt = open(path, "r", encoding="utf-8").read().strip()
    fence = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", txt, flags=re.DOTALL)
    if fence:
        txt = fence.group(1).strip()
    notes: dict[tuple[str, str], str] = {}
    confs: dict[tuple[str, str], str] = {}
    try:
        arr = json.loads(txt) if txt.startswith("[") else [json.loads(ln) for ln in txt.splitlines() if ln.strip().startswith("{")]
        for rec in arr:
            if not isinstance(rec, dict):
                continue
            sid = str(rec.get("session_id") or "").strip()
            sidx = str(rec.get("segment_idx") if rec.get("segment_idx") is not None else "").strip()
            if not sid or sidx == "":
                continue
            if rec.get("ai_note"):
                notes[(sid, sidx)] = str(rec["ai_note"]).strip()
            if rec.get("confidence") is not None:
                confs[(sid, sidx)] = f"{float(rec['confidence']):.2f}"
    except Exception:
        pass
    return notes, confs


def call_gemini_api_for_prompt(
    prompt_md: str,
    api_key: str,
    model_name: str = "gemini-2.5-flash",
) -> dict[tuple[str, str], tuple[str, str, str]]:
    """선택 사항: GEMINI_API_KEY가 주어졌을 때 외부 패키지 없이 표준 라이브러리로 배치 JSON 판독을 호출합니다."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": prompt_md}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key.strip().strip('"').strip("'"),
        },
        method="POST",
    )

    ctx = ssl.create_default_context()
    ca_loaded = False
    try:
        import certifi  # type: ignore

        ctx = ssl.create_default_context(cafile=certifi.where())
        ca_loaded = True
    except Exception:
        pass
    if not ca_loaded:
        for sys_ca in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
            if os.path.isfile(sys_ca):
                ctx = ssl.create_default_context(cafile=sys_ca)
                break

    try:
        with urllib.request.urlopen(req, context=ctx, timeout=90) as resp:
            resp_obj = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_detail = ""
        try:
            err_detail = exc.read().decode("utf-8", errors="ignore")[:300]
        except Exception:
            pass
        raise RuntimeError(
            f"Gemini API 호출 실패 (HTTP {exc.code}): {err_detail or exc.reason}\n"
            "  → GEMINI_API_KEY가 AIza... 형식의 유효한 Google AI Studio 키인지 확인하세요."
        ) from None

    cand_text = (
        resp_obj.get("candidates", [{}])[0]
        .get("content", {})
        .get("parts", [{}])[0]
        .get("text", "")
    )
    return parse_ai_decisions_text(cand_text)

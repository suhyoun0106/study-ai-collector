"""
공부시간 측정 AI 앱 (v2) — 1차 파이썬 정밀 규칙 라벨러 (rule_labeler.py)

특징:
  1. [질문지 변경 완전 무결합 (Survey-Schema-Agnostic)]:
     - 특정 질문 번호(Q1, Q6, Q8 등)나 고정 선택지에 전혀 의존하지 않습니다.
     - 수집기에서 최초 설문(10문항 등)·사전·사후 설문을 바꾸거나 아예 없애도 100% 동일하게 동작합니다.
     - 만약 구간 응답(`teacher_gap_label`)이나 창별 의도(`teacher_window_intent`)가 존재하면 유연 의미/코드 매칭으로
       Step 1 Gold 앵커에 반영하고, 없으면 곧바로 Step 2 물리·도메인·미래수렴 규칙으로 넘어갑니다.
  2. [토큰 0 소모 Step 0~2 확정 + 애매한 경계 구간 자동 분리]:
     - 명확한 주력 구간(~70~80%)은 즉시 `sample_weight = 1.0`(또는 오프라인 게이트 `0.0`)으로 확정합니다.
     - 한 행 안에 상반된 도메인이 섞였거나 물리 경계가 겹치는 구간은 억지 단정하지 않고
       `needs_ai_review = True` + 최선 추정 후보(`candidate_classes`) + `sample_weight = 0.2`(`U3_BOUNDARY_TIE`)를 부여합니다.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any

from .class_schema import VALID_CLASS_SET, normalize_legacy_class_code, validate_label_decision

WORK_GROUPS = frozenset({"IDE", "TERMINAL", "DOC", "SLIDE", "PDF", "AI_APP"})

AI_DOMAINS = (
    "chatgpt.com",
    "openai.com",
    "claude.ai",
    "gemini.google.com",
    "aistudio.google.com",
    "perplexity.ai",
    "deepseek.com",
    "copilot.microsoft.com",
    "wrtn.ai",
    "poe.com",
    "v0.dev",
)

WEBTOON_DOMAINS = (
    "comic.naver.com",
    "series.naver.com",
    "page.kakao.com",
    "webtoon.kakao.com",
    "ridibooks.com",
    "toonkor",
    "toki",
    "newtoki",
)

SNS_DOMAINS = (
    "instagram.com",
    "x.com",
    "twitter.com",
    "threads.net",
    "facebook.com",
    "tiktok.com",
)

LECTURE_DEDICATED_DOMAINS = (
    "inflearn.com",
    "coursera.org",
    "udemy.com",
    "edx.org",
    "boostcourse.org",
    "kocw.net",
    "kmooc.kr",
    "ebsi.co.kr",
    "megastudy.net",
    "etoos.com",
    "mimacstudy.com",
    "fastcampus.co.kr",
    "spartacodingclub.kr",
    "icampus",
    "ecampus",
    "blackboard",
    "canvas",
)

VIDEO_STREAM_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "netflix.com",
    "tving.com",
    "wavve.com",
    "coupangplay.com",
    "disneyplus.com",
    "watcha.com",
    "chzzk.naver.com",
    "sooplive.co.kr",
    "afreecatv.com",
    "twitch.tv",
)

ACADEMIC_TECH_DOMAINS = (
    "arxiv.org",
    "scholar.google",
    "pubmed.ncbi",
    "semanticscholar.org",
    "ieee.org",
    "acm.org",
    "sciencedirect.com",
    "nature.com",
    "springer.com",
    "riss.kr",
    "dbpia.co.kr",
    "kci.go.kr",
    "docs.python.org",
    "developer.mozilla.org",
    "pytorch.org",
    "tensorflow.org",
    "huggingface.co",
    "readthedocs.io",
    "wikidocs.net",
    "stackoverflow.com",
)

CODE_REPO_DOMAINS = (
    "github.com",
    "gitlab.com",
    "bitbucket.org",
    "colab.research.google.com",
    "kaggle.com",
)

CASUAL_COMM_SHOP_DOMAINS = (
    "dcinside.com",
    "fmkorea.com",
    "theqoo.net",
    "ruliweb.com",
    "clien.net",
    "inven.co.kr",
    "instiz.net",
    "everytime.kr",
    "blind.com",
    "teamblind.com",
    "coupang.com",
    "shopping.naver.com",
    "musinsa.com",
    "29cm.co.kr",
    "oliveyoung.co.kr",
    "zigzag.kr",
    "a-bly.com",
    "kurly.com",
    "ssg.com",
    "11st.co.kr",
    "gmarket.co.kr",
    "aliexpress.com",
    "nespresso.com",
    "namu.wiki",
)

PREP_TITLE_KEYWORDS = (
    "일정",
    "할일",
    "할 일",
    "투두",
    "todo",
    "to-do",
    "캘린더",
    "calendar",
    "플래너",
    "타임테이블",
    "시간표",
)


@dataclass(slots=True)
class RuleDecision:
    activity_class: str
    sample_weight: str          # "1.0" | "0.2" | "0.0"
    uncertain_reason: str       # "" | "GATE_OFFLINE_5M" | "U1~U4"
    needs_ai_review: bool       # True이면 Step 3~4 초압축 AI 배치 판독 대상
    candidate_hints: list[str]  # AI 참고용 상위 후보 클래스 코드
    rule_tag: str               # 디버그/요약용 규칙 출처 태그


def _f(row: dict[str, str], key: str, default: float = 0.0) -> float:
    v = row.get(key, "")
    if v is None or v == "":
        return default
    try:
        return float(v)
    except (ValueError, TypeError):
        return default


def _i(row: dict[str, str], key: str, default: int = 0) -> int:
    v = row.get(key, "")
    if v is None or v == "":
        return default
    try:
        return int(float(v))
    except (ValueError, TypeError):
        return default


def _has_any(text: str, patterns: tuple[str, ...]) -> bool:
    if not text:
        return False
    tl = text.lower()
    return any(p in tl for p in patterns)


def _has_mixed_video_and_reading_domains(all_domains_str: str) -> bool:
    """단일 브라우저 세그먼트 안에 영상 도메인(>=4초)과 비영상 문서/뉴스 도메인(>=4초)이 동시에 섞여 있는지 확인합니다."""
    if ";" not in all_domains_str:
        return False
    has_vid = False
    has_non_vid = False
    for part in all_domains_str.split(";"):
        m = re.match(r"^([^\(]+)\(([0-9.]+)s\)$", part.strip())
        if not m:
            continue
        dom_path, dur_s = m.group(1).lower(), float(m.group(2))
        if dur_s < 4.0:
            continue
        if any(vd in dom_path for vd in VIDEO_STREAM_DOMAINS + LECTURE_DEDICATED_DOMAINS):
            has_vid = True
        else:
            has_non_vid = True
    return has_vid and has_non_vid


def _match_flexible_gap_label(gap_lbl: str) -> tuple[str, str, str] | None:
    """문항 번호나 정확한 문구에 의존하지 않고 무입력 구간 응답의 핵심 의미어만으로 Gold 라벨을 판별합니다."""
    gl = (gap_lbl or "").strip().lower()
    if not gl:
        return None
    if any(k in gl for k in ("모름", "기억", "몰라", "forgot", "unknown")):
        return ("D8", "0.0", "U1_USER_FORGOT")
    if any(k in gl for k in ("고민", "사고", "생각", "필기", "노트", "공책", "수식", "종이")):
        return ("C8", "1.0", "")
    if any(k in gl for k in ("멍", "폰", "스마트폰", "자리", "비움", "화장실", "딴짓", "졸")):
        return ("D8", "1.0", "")
    if any(k in gl for k in ("빌드", "대기", "렌더", "로딩", "생성", "컴파일")):
        return ("R2", "1.0", "")
    if any(k in gl for k in ("강의", "수업", "인강", "시청", "세미나")):
        return ("C7", "1.0", "")
    if any(k in gl for k in ("정독", "독서", "논문", "읽", "리서치", "검색", "탐색")):
        return ("C6", "1.0", "")
    return None


def _extract_window_intent_codes(win_intent_str: str) -> list[str]:
    if not win_intent_str:
        return []
    prefix = win_intent_str.split(":", 1)[0].strip()
    codes = [
        normalize_legacy_class_code(c)
        for c in prefix.split("|")
        if normalize_legacy_class_code(c) in VALID_CLASS_SET
    ]
    return codes


def _safe_json_obj(raw: str) -> dict[str, Any]:
    if not raw or not raw.strip():
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _parse_pre_fatigue_level(pre_d: dict[str, Any]) -> tuple[int, str]:
    """사전 설문 컨디션 -> (1=맑음, 2=보통, 3=졸림, 4=이미 지침·과부하, 0=미응답)."""
    for k, v in pre_d.items():
        kl = k.lower()
        if any(tok in kl for tok in ("cond", "fatigue", "energy", "q4", "컨디션", "피로")):
            txt = str(v or "").strip()
            if not txt:
                continue
            if any(w in txt for w in ("과부하", "이미 지침", "극심", "방전")):
                return (4, "과부하")
            if any(w in txt for w in ("졸림", "수면", "피곤")):
                return (3, "졸림")
            if "보통" in txt:
                return (2, "보통")
            if any(w in txt for w in ("맑음", "생생", "좋음", "최상")):
                return (1, "맑음")
    return (0, "")


def _parse_post_fatigue_level(post_d: dict[str, Any]) -> tuple[int, str]:
    """사후 설문 피로도 -> (1=생생, 2=적당히 지침, 3=방전, 0=미응답)."""
    for k, v in post_d.items():
        kl = k.lower()
        if any(tok in kl for tok in ("fatigue", "q8", "피로", "tired")):
            txt = str(v or "").strip()
            if not txt:
                continue
            if any(w in txt for w in ("방전", "극심", "탈진", "매우")):
                return (3, "방전")
            if any(w in txt for w in ("적당히", "지침", "보통", "살짝")):
                return (2, "적당히지침")
            if any(w in txt for w in ("생생", "맑음", "거뜬")):
                return (1, "생생")
    return (0, "")


def _parse_focus_score_from_text(txt: str) -> tuple[int, str]:
    t = (txt or "").strip()
    if not t:
        return (0, "")
    if any(w in t for w in ("초몰입", "5.")):
        return (5, "초몰입")
    if any(w in t for w in ("안정적", "4.")):
        return (4, "안정적집중")
    if any(w in t for w in ("반반", "산만", "3.")):
        return (3, "반반·산만")
    if any(w in t for w in ("억지", "저조", "2.")):
        return (2, "억지버팀")
    if any(w in t for w in ("실패", "비공부", "딴짓", "1.")):
        return (1, "집중실패")
    return (0, "")


def extract_row_indirect_state(row: dict[str, str]) -> dict[str, Any]:
    """
    [사후 귀찮음 편향 방어용 간접 상태 추론기]
    행의 `teacher_pre_survey_json` / `teacher_post_survey_json`과 시각(`seg_start_sec~seg_end_sec`)에서
      1) 시작 전 피로도(`pre_fatigue_lvl`: 1~4)
      2) 종료 후 피로도(`post_fatigue_lvl`: 1~3)
      3) 해당 시각이 속한 20분 단위 집중도 슬롯(`slot_20m_score`: 1~5, 실시간 팝업 여부 포함)
    을 추출해 사후 직접 응답(`gap_lbl`/`win_intent`) 교차검증 및 경계 구간 간접 추론에 활용합니다.
    """
    pre_d = _safe_json_obj(row.get("teacher_pre_survey_json", ""))
    post_d = _safe_json_obj(row.get("teacher_post_survey_json", ""))

    pre_lvl, pre_lbl = _parse_pre_fatigue_level(pre_d)
    post_lvl, post_lbl = _parse_post_fatigue_level(post_d)

    t0 = _f(row, "seg_start_sec", 0.0)
    t1 = _f(row, "seg_end_sec", t0)
    mid_min = 0.5 * (t0 + t1) / 60.0

    slot_score = 0
    slot_lbl = ""
    slot_from_live_popup = False
    is_pure_dist = bool(post_d.get("is_pure_distraction_skip", False))

    ft = post_d.get("focus_timeline")
    if isinstance(ft, dict):
        if ft.get("mode") == "pure_distraction_skip":
            is_pure_dist = True
            slot_score, slot_lbl = 1, "계획휴식·딴짓"
        else:
            slots = ft.get("slots_20m")
            if isinstance(slots, list) and slots:
                matched_sl = None
                for sl in slots:
                    if not isinstance(sl, dict):
                        continue
                    s_min = float(sl.get("start_min", 0.0) or 0.0)
                    e_min = float(sl.get("end_min", 0.0) or 0.0)
                    if s_min <= mid_min <= e_min + 0.05:
                        matched_sl = sl
                        break
                if matched_sl is None:
                    # 구간 경계 살짝 밖이면 가장 가까운 슬롯 선택
                    matched_sl = min(
                        (sl for sl in slots if isinstance(sl, dict)),
                        key=lambda sl: abs(
                            0.5 * (float(sl.get("start_min", 0.0) or 0.0) + float(sl.get("end_min", 0.0) or 0.0))
                            - mid_min
                        ),
                        default=None,
                    )
                if matched_sl is not None:
                    sc_raw = int(matched_sl.get("score_5pt") or 0)
                    sh_raw = str(matched_sl.get("selected_short") or matched_sl.get("final_short") or "")
                    if sc_raw > 0:
                        slot_score = sc_raw
                        slot_lbl = sh_raw or _parse_focus_score_from_text(f"{sc_raw}.")[1]
                    else:
                        slot_score, slot_lbl = _parse_focus_score_from_text(sh_raw)
                    slot_from_live_popup = bool(
                        matched_sl.get("initial_popup_short") and not matched_sl.get("modified_in_post_survey")
                    )

            if slot_score == 0 and ft.get("avg_score_5pt"):
                try:
                    slot_score = max(1, min(5, int(round(float(ft["avg_score_5pt"])))))
                    slot_lbl = _parse_focus_score_from_text(f"{slot_score}.")[1]
                except Exception:
                    pass

    if slot_score == 0:
        for k, v in post_d.items():
            if any(tok in k.lower() for tok in ("focus", "q5", "집중")):
                sc, lb = _parse_focus_score_from_text(str(v or ""))
                if sc > 0:
                    slot_score, slot_lbl = sc, lb
                    break

    high_fatigue = (pre_lvl >= 3) or (post_lvl >= 3)
    drowsy_drift_risk = is_pure_dist or (slot_score in (1, 2)) or (slot_score == 3 and high_fatigue)
    deep_focus_support = (not is_pure_dist) and (slot_score >= 4) and not (pre_lvl >= 3 and post_lvl == 3)

    return {
        "pre_fatigue_lvl": pre_lvl,
        "pre_fatigue_lbl": pre_lbl,
        "post_fatigue_lvl": post_lvl,
        "post_fatigue_lbl": post_lbl,
        "slot_20m_score": slot_score,
        "slot_20m_lbl": slot_lbl,
        "slot_from_live_popup": slot_from_live_popup,
        "is_pure_distraction": is_pure_dist,
        "high_fatigue": high_fatigue,
        "drowsy_drift_risk": drowsy_drift_risk,
        "deep_focus_support": deep_focus_support,
    }


def label_single_row_by_rules(
    row: dict[str, str],
    recent_ai_send_across_rows: bool = False,
) -> RuleDecision:
    """단일 가변 행(4~30초 Segment)에 대해 Step 0 ~ Step 2 정밀 규칙 판독을 수행합니다."""
    # -----------------------------------------------------------------
    # Step 0: 앞단 5분+ 완전 오프라인 예외 게이트
    # -----------------------------------------------------------------
    if _i(row, "gate_long_offline_idle", 0) == 1:
        c, w, r = validate_label_decision("D8", 0.0, "GATE_OFFLINE_5M")
        return RuleDecision(c, w, r, False, ["D8"], "step0_offline_gate")

    app_group = (row.get("app_group_tag") or "UNKNOWN").strip().upper()
    app_id = (row.get("app_id") or "").strip().lower()
    app_name_low = (row.get("app_name") or "").strip().lower()
    doc_ext = (row.get("teacher_doc_ext") or "").strip().lower()
    dom = (row.get("teacher_url_domain") or "").strip().lower()
    path1 = (row.get("teacher_url_path_depth1") or "").strip().lower()
    all_doms = (row.get("teacher_all_domains_in_seg") or "").strip()
    title = (row.get("teacher_sanitized_title") or "").strip()
    gap_lbl = (row.get("teacher_gap_label") or row.get("q6_gap_label") or "").strip()
    win_intent = (row.get("teacher_window_intent") or "").strip()

    dur = _f(row, "segment_duration_sec", 10.0)
    act_ratio = _f(row, "active_sec_ratio", 0.0)
    kpm = _f(row, "kpm", 0.0)
    act_kpm = _f(row, "active_only_kpm", 0.0)
    del_burst = _f(row, "del_burst_per_min", 0.0)
    chars_enter = _f(row, "chars_per_enter", 0.0)
    post_enter_sd = _i(row, "post_enter_scroll_drag_flag", 0)
    kor_ratio = _f(row, "korean_key_ratio", 0.0)
    code_sym = _f(row, "code_sym_ratio", 0.0)
    copy_pm = _f(row, "primary_copy_per_min", 0.0)
    paste_pm = _f(row, "primary_paste_per_min", 0.0)
    save_pm = _f(row, "primary_save_per_min", 0.0)
    sc_key_pm = _f(row, "primary_shortcut_per_min", 0.0)

    mouse_path_pm = _f(row, "mouse_path_px_per_min", 0.0)
    jitter = _f(row, "stroke_jitter_ratio", 0.0)
    click_pm = _f(row, "pure_click_per_min", 0.0)
    drag_pm = _f(row, "phys_drag_per_min", 0.0)
    sc_dn_pm = _f(row, "active_down_scroll_px_per_min", 0.0)
    sc_up_pm = _f(row, "active_up_scroll_px_per_min", 0.0)
    tot_act_sc_pm = sc_dn_pm + sc_up_pm
    ib_dwell = _f(row, "ibeam_dwell_sec_ratio", 0.0)
    z_sweep = _f(row, "text_z_sweep_per_min", 0.0)
    tab_moves_pm = _f(row, "estimated_page_tab_moves_per_min", 0.0)
    win_sw_pm = _f(row, "window_switches_per_min", 0.0)
    is_hopping = _i(row, "is_window_hopping_segment", 0)

    sel_len = _i(row, "max_selected_text_len", 0)
    doc_edited = _i(row, "is_doc_edited", 0)
    dyn_load = _i(row, "sys_dynamic_load_on", 0)
    video_on = _i(row, "video_decoder_on", 0)
    audio_on = _i(row, "audio_output_on", 0)
    media_on = _i(row, "media_audio_video_on", 0)
    localhost_on = _i(row, "localhost_port_on", 0)
    term_cpu = _f(row, "term_cpu_pct_max", 0.0)

    prev60_kpm = _f(row, "prev60_kpm", 0.0)
    prev60_click_pm = _f(row, "prev60_click_per_min", 0.0)
    prev60_work = _f(row, "prev60_work_app_ratio", 0.0)
    next60_work = _f(row, "next60_work_app_ratio", 0.0)
    sec_since_work = _f(row, "sec_since_work_app", 0.0)
    sec_since_ai_send = _f(row, "sec_since_ai_app_send", 1800.0)
    prev15_work = _f(row, "prev_15m_work_active_ratio", -1.0)
    cont_media_idle = _f(row, "continuous_media_no_input_sec", 0.0)
    media_alt_10m = _i(row, "media_typing_alternation_10m", 0)
    ret_5m = row.get("return_to_work_within_5m", "")
    ret_10m = row.get("return_to_work_within_10m", "")
    conv_paste_5m = row.get("converged_paste_within_5m", "")
    tot_idle = _f(row, "total_idle_run_sec", 0.0)
    res_3s = row.get("resume_3s_immediate", "")
    post_idle_mfirst = row.get("post_idle_mouse_first_flag", "")
    post_idle_mjitter = _f(row, "post_idle_mouse_jitter", 0.0)
    post_idle_left = row.get("post_idle_left_work_app", "")
    prev5_max_kpm = _f(row, "prev_5m_max_kpm", 0.0)
    next5_max_kpm = _f(row, "next_5m_max_kpm", 0.0)
    slope_5m = _f(row, "hold_kpm_slope_5m", 0.0)
    sc_interval_ms = _f(row, "scroll_interval_median_ms", 0.0)

    is_shortform_ctx = (
        "/shorts" in path1
        or "/reels" in path1
        or "tiktok.com" in dom
        or _has_any(title, ("#shorts", "쇼츠", "릴스"))
    )
    is_ai_wait_ctx = recent_ai_send_across_rows or (0.0 < sec_since_ai_send <= 150.0)
    is_ai_wait_candidate = (
        kpm < 3.0
        and tot_act_sc_pm < 60.0
        and drag_pm < 1.0
        and tot_idle <= 300.0
        and is_ai_wait_ctx
    )
    # 완성된 긴 결과물을 줄 드래그(drag_pm>=4)·블록선택·복사하거나 Z자 스윕·집중 스크롤로 정독하는 구간은 C4/X4로 보존
    is_active_answer_deep_read = (
        copy_pm > 0.0
        or sel_len >= 15
        or drag_pm >= 4.0
        or z_sweep >= 1.0
        or (ib_dwell >= 22.0 and tot_act_sc_pm >= 140.0 and is_hopping == 0 and win_sw_pm < 2.0)
        or (tot_act_sc_pm >= 280.0 and act_ratio >= 55.0 and is_hopping == 0 and win_sw_pm < 2.0)
    )
    # R2 확장 조건: AI 응답·빌드 대기 문맥에서 실질 키보드 입력(kpm < 5, 복붙·저장 없음) 없이
    # 마우스 살짝 이동·가벼운 스크롤·빈 곳 클릭·이 창 저 창 왕복하는 대기 거동 포섭
    is_ai_or_load_fidget_wait = (
        (is_ai_wait_ctx or dyn_load == 1)
        and kpm < 5.0
        and paste_pm == 0.0
        and save_pm == 0.0
        and (not is_active_answer_deep_read)
        and tot_idle <= 300.0
        and (tot_idle >= 10.0 or act_ratio < 60.0 or is_hopping == 1 or win_sw_pm >= 2.0)
    )

    # -----------------------------------------------------------------
    # 간접 인지·피로 상태 추출 (시작 전 피로도 + 종료 피로도 + 해당 시각 20분 집중도 슬롯)
    # -----------------------------------------------------------------
    st_ctx = extract_row_indirect_state(row)
    phys_strong_c8 = res_3s == "1" and post_idle_mfirst == "0" and post_idle_left == "0"
    phys_strong_d8 = post_idle_mfirst == "1" and (post_idle_left == "1" or post_idle_mjitter >= 0.22)

    # -----------------------------------------------------------------
    # Step 1 (물리 우선 원칙): 사후 설문(teacher_gap_label) 선행 강제 확정 폐지!
    # ※ 사용자가 "🤷 모름/기억안남"을 체크했더라도 물리 데이터(즉각 타건 복귀 C8,
    #    마우스 배회·이탈 D8, 연산·AI 대기 R2, 영상 시청 등)가 확실하면 절대 0.0으로
    #    버리지 않고 물리 단서 1순위로 확정합니다.
    # ※ 사후 설문(gap_match)은 물리 단서가 중립/애매해 sample_weight=0.2로 떨어질 때만
    #    보완 용도 및 2차 AI 라벨러 참고 힌트(gapHint)로 동작합니다.
    # -----------------------------------------------------------------
    gap_match = _match_flexible_gap_label(gap_lbl)

    # -----------------------------------------------------------------
    # Step 2-A0: 5분 초과(>300초) 장기 무입력이면서 비디오 ON 또는 연산 부하 ON으로 오프라인 게이트를 통과한 구간
    # -----------------------------------------------------------------
    if tot_idle > 300.0 and act_ratio < 10.0 and kpm < 2.0 and tot_act_sc_pm < 30.0:
        if dyn_load == 1:
            return RuleDecision("R2", "1.0", "", False, ["R2", "D6"], "step2_long_idle_dyn_load_wait")
        if video_on == 1:
            if media_alt_10m >= 2 or _has_any(dom, LECTURE_DEDICATED_DOMAINS):
                return RuleDecision("C7", "1.0", "", False, ["C7", "D6"], "step2_long_idle_video_lecture")
            return RuleDecision("D6", "1.0", "", False, ["D6", "C7"], "step2_long_idle_video_watch")

    # -----------------------------------------------------------------
    # Step 2-A: 중기 무입력 (30초~5분: 30s <= tot_idle <= 300s, 입력 거의 0; 30초 미만은 아래 본업/대기 행에 흡수)
    # ※ 판정 순서: ① 물리 복귀 거동·시스템 부하·비디오(1순위) -> ② 물리 중립(0.2)일 때만 사후 설문·간접상태 보완 & 2차 AI 힌트
    # -----------------------------------------------------------------
    if 30.0 <= tot_idle <= 300.0 and act_ratio < 12.0 and kpm < 2.0 and tot_act_sc_pm < 30.0:
        # 1순위(물리/시스템): AI 앱/웹/IDE 클릭·Enter 전송 직후 대기 및 시스템 연산 대기 -> R2
        if (
            dyn_load == 1
            or is_ai_wait_candidate
            or (app_group == "AI_APP" and (prev60_kpm >= 8.0 or prev60_click_pm >= 1.0))
            or (app_group in ("TERMINAL", "IDE") and term_cpu >= 3.0)
        ):
            return RuleDecision("R2", "1.0", "", False, ["R2", "C8"], "step2_idle_system_ai_wait")
        if app_group in WORK_GROUPS:
            # 1순위(물리): 즉각 타건 복귀(C8) / 마우스 우선 이탈(D8) — 사후 "모름"과 무관하게 우선 확정
            if phys_strong_c8:
                if st_ctx["is_pure_distraction"] or (st_ctx["slot_20m_score"] == 1 and st_ctx["high_fatigue"]):
                    return RuleDecision("C8", "0.2", "U2_LABEL_CONFLICT", True, ["C8", "D8"], "step2_idle_c8_state_conflict")
                return RuleDecision("C8", "1.0", "", False, ["C8", "D8"], "step2_idle_c8_thinking")
            if phys_strong_d8:
                return RuleDecision("D8", "1.0", "", False, ["D8", "C8"], "step2_idle_d8_away")

            # 2순위(물리 단서 중립 -> 0.2 영역): 사후 설문(gap_match)을 보완·2차 AI 힌트로 활용 ("모름"도 0.0 강제 제외 금지)
            if gap_match is not None:
                gc, gw, _gr = validate_label_decision(*gap_match)
                if gw != "0.0":
                    if gc in ("C6", "C7") and video_on == 0 and not _has_any(dom, LECTURE_DEDICATED_DOMAINS):
                        gc = "X4" if app_group == "IDE" else ("C4" if app_group == "AI_APP" else "C6")
                    if gc in ("C8", "C6", "C7", "R2", "X4", "C4"):
                        if st_ctx["is_pure_distraction"] or (st_ctx["slot_20m_score"] in (1, 2) and gc != "R2"):
                            return RuleDecision("D8", "0.2", "U2_LABEL_CONFLICT", True, ["D8", gc], "step3_idle_gap_conflict_needs_ai")
                        if st_ctx["deep_focus_support"]:
                            return RuleDecision(gc, "1.0", "", False, [gc, "D8"], "step3_idle_gap_state_agree_confirm")
                        return RuleDecision(gc, "0.2", "U3_BOUNDARY_TIE", True, [gc, "D8"], "step3_idle_gap_hint_needs_ai")
                    if gc == "D8":
                        if st_ctx["drowsy_drift_risk"]:
                            return RuleDecision("D8", "1.0", "", False, ["D8", "C8"], "step3_idle_gap_d8_state_agree_confirm")
                        return RuleDecision("D8", "0.2", "U3_BOUNDARY_TIE", True, ["D8", "C8"], "step3_idle_gap_d8_hint_needs_ai")

            # 물리 단서 중립 & 사후 설문 없음(또는 "모름"): 간접 상태로 후보 방향만 잡아 2차 AI에 위임 (0.0 강제 제외 금지)
            if st_ctx["drowsy_drift_risk"]:
                return RuleDecision("D8", "0.2", "U3_BOUNDARY_TIE", True, ["D8", "C8"], "step3_idle_indirect_d8_bias")
            if st_ctx["deep_focus_support"]:
                return RuleDecision("C8", "0.2", "U3_BOUNDARY_TIE", True, ["C8", "D8"], "step3_idle_indirect_c8_bias")
            return RuleDecision("C8", "0.2", "U3_BOUNDARY_TIE", True, ["C8", "D8"], "step3_ambig_idle_c8_d8")
        if video_on == 1:
            # 비디오 디코더 ON(순수 오디오 BGM 제외) + 비작업창(브라우저/OTT 등) 무입력 -> 영상 보기(D2/C7/D6)
            if is_shortform_ctx and cont_media_idle <= 180.0:
                return RuleDecision("D2", "1.0", "", False, ["D2", "D6"], "step2_idle_shortform_media")
            if media_alt_10m >= 2 or _has_any(dom, LECTURE_DEDICATED_DOMAINS):
                return RuleDecision("C7", "1.0", "", False, ["C7", "D6"], "step2_idle_lecture_media")
            if cont_media_idle >= 30.0 or _has_any(dom, VIDEO_STREAM_DOMAINS) or app_group == "OTT":
                return RuleDecision("D6", "1.0", "", False, ["D6", "C7"], "step2_idle_ent_media")
        if app_group == "BROWSER" and video_on == 0 and (
            _has_any(dom, ACADEMIC_TECH_DOMAINS + CODE_REPO_DOMAINS) or prev15_work >= 50.0
        ):
            if gap_match is not None:
                gc, gw, _gr = validate_label_decision(*gap_match)
                if gw != "0.0" and gc in ("C8", "D8", "C6", "R2"):
                    return RuleDecision(gc, "0.2", "U3_BOUNDARY_TIE", True, [gc, "D8", "C8"], "step3_browser_work_idle_gap_hint")
            return RuleDecision("C8", "0.2", "U3_BOUNDARY_TIE", True, ["C8", "D8", "C6"], "step3_browser_work_idle_c8_d8")
        return RuleDecision("D8", "1.0", "", False, ["D8"], "step2_idle_nonwork_d8")

    # 3회 연속 ≤3초 미복귀 창 전환 행 (D7 삭제 -> AI/빌드 대기 중 창 왕복은 R2, 작업 준비 전환은 R1, 비수렴 서핑은 D3)
    if is_hopping == 1:
        if kpm < 5.0 and (dyn_load == 1 or is_ai_wait_ctx):
            if dyn_load == 1 or (0.0 < sec_since_ai_send <= 120.0):
                return RuleDecision("R2", "1.0", "", False, ["R2", "R1"], "step2_hopping_ai_wait")
            return RuleDecision("R2", "0.2", "U3_BOUNDARY_TIE", True, ["R2", "R1", "D3"], "step3_hopping_ai_wait_or_prep")
        if ret_5m == "1" and (prev15_work >= 35.0 or conv_paste_5m == "1"):
            return RuleDecision("R1", "0.2", "U3_BOUNDARY_TIE", True, ["R1", "R2", "D3"], "step3_hopping_prep_or_wait")
        return RuleDecision("D3", "0.2", "U3_BOUNDARY_TIE", True, ["D3", "R1"], "step3_hopping_surfing")

    # -----------------------------------------------------------------
    # Step 2-B: 활성창 그룹별 × 도메인 × 물리 × 미래수렴 정밀 규칙
    # -----------------------------------------------------------------

    # 1) IDE (VSCode, Cursor, Antigravity, PyCharm 등)
    if app_group == "IDE":
        is_ai_ide = any(k in f"{app_id} {app_name_low}" for k in ("antigravity", "cursor", "windsurf"))
        if kpm < 5.0 and (
            (act_ratio < 18.0 and (dyn_load == 1 or is_ai_wait_candidate or is_ai_wait_ctx))
            or (dyn_load == 1 and not is_active_answer_deep_read and tot_act_sc_pm < 100.0)
        ):
            return RuleDecision("R2", "1.0", "", False, ["R2"], "step2_ide_wait")
        if is_ai_or_load_fidget_wait and doc_edited == 0 and tot_act_sc_pm < 120.0:
            return RuleDecision("R2", "0.2", "U3_BOUNDARY_TIE", True, ["R2", "X4", "R1"], "step3_ide_wait_fidget_or_review")
        if kpm >= 40.0 and kor_ratio <= 55.0 and (code_sym >= 1.0 or act_kpm >= 70.0):
            return RuleDecision("X1", "1.0", "", False, ["X1", "C1"], "step2_ide_continuous_coding")
        if is_ai_ide and kpm >= 15.0 and kor_ratio > 55.0 and doc_ext not in (".md", ".txt", ".tex"):
            return RuleDecision("C4", "1.0", "", False, ["C4"], "step2_ai_ide_natural_prompt")
        if kpm >= 35.0 and kor_ratio > 60.0:
            # 일반 IDE 내 한글 연속 타이핑: AI 에이전트 프롬프트(C4) vs 마크다운 문서(C1) -> 2차 AI가 창/문맥으로 판별
            return RuleDecision("C4", "0.2", "U3_BOUNDARY_TIE", True, ["C4", "C1", "X1"], "step3_ide_korean_prompt_or_doc")
        if kpm < 8.0 and (tot_act_sc_pm >= 120.0 or drag_pm >= 1.5 or sel_len > 0 or ib_dwell >= 25.0):
            return RuleDecision("X4", "1.0", "", False, ["X4", "C6"], "step2_ide_code_review")
        if (copy_pm + paste_pm >= 2.5 or tab_moves_pm >= 3.5) and 4.0 <= kpm < 65.0:
            return RuleDecision("X2", "1.0", "", False, ["X2", "X1"], "step2_ide_assembly_coding")
        if (localhost_on == 1 or term_cpu >= 3.0 or win_sw_pm >= 3.5) and 2.0 <= kpm < 45.0 and kor_ratio <= 60.0:
            return RuleDecision("X3", "1.0", "", False, ["X3", "X2"], "step2_ide_debug")
        if del_burst >= 2.0 and 8.0 <= kpm < 45.0 and kor_ratio <= 60.0:
            return RuleDecision("C2", "1.0", "", False, ["C2", "X1"], "step2_ide_deep_edit")
        if act_ratio < 20.0 and doc_edited == 0 and save_pm == 0.0:
            if is_ai_wait_ctx or dyn_load == 1:
                return RuleDecision("R2", "0.2", "U3_BOUNDARY_TIE", True, ["R2", "X4"], "step3_ide_wait_fidget")
            return RuleDecision("X4", "0.2", "U3_BOUNDARY_TIE", True, ["X4", "R1", "D8"], "step3_ide_low_density")
        return RuleDecision("C4" if kor_ratio > 60.0 else "X2", "0.2", "U3_BOUNDARY_TIE", True, ["C4", "X2", "X3"], "step3_ide_ambig")

    # 2) TERMINAL
    if app_group == "TERMINAL":
        if kpm < 5.0 and (dyn_load == 1 or term_cpu >= 3.0 or is_ai_wait_candidate):
            return RuleDecision("R2", "1.0", "", False, ["R2", "X3"], "step2_term_build_wait")
        if kpm >= 10.0 or win_sw_pm >= 2.0 or (ret_5m == "1" and next5_max_kpm >= 40.0):
            return RuleDecision("X3", "1.0", "", False, ["X3", "R1"], "step2_term_exec_verify")
        if dur <= 15.0 and kpm == 0.0 and ret_5m == "1":
            return RuleDecision("R1", "1.0", "", False, ["R1", "X3"], "step2_term_launch_prep")
        return RuleDecision("X3", "0.2", "U3_BOUNDARY_TIE", True, ["X3", "R1", "R2"], "step3_term_ambig")

    # 3) DOC (Notion, Obsidian, 메모, Tot, Word, 한글 등)
    if app_group == "DOC":
        if is_ai_wait_candidate and act_ratio < 20.0:
            return RuleDecision("R2", "1.0", "", False, ["R2", "C4"], "step2_doc_ai_cross_app_wait")
        if is_ai_or_load_fidget_wait and doc_edited == 0 and act_ratio < 40.0 and click_pm < 8.0:
            return RuleDecision("R2", "0.2", "U3_BOUNDARY_TIE", True, ["R2", "R1", "C6"], "step3_doc_ai_fidget_wait")
        if kpm >= 55.0:
            if del_burst >= 6.0 and kpm < 110.0:
                return RuleDecision("C2", "1.0", "", False, ["C2", "C1"], "step2_doc_deep_editing")
            return RuleDecision("C1", "1.0", "", False, ["C1"], "step2_doc_fast_writing")
        if paste_pm >= 2.0 and kpm >= 25.0:
            return RuleDecision("C1", "1.0", "", False, ["C1", "C2"], "step2_doc_paste_writing")
        if 12.0 <= kpm < 55.0 and (
            del_burst >= 1.5 or slope_5m >= 0.15 or prev5_max_kpm >= 65.0 or next5_max_kpm >= 65.0
        ):
            return RuleDecision("C2", "1.0", "", False, ["C2", "C1"], "step2_doc_deep_editing")
        if kpm < 15.0 and sel_len == 0 and (
            _has_any(title, PREP_TITLE_KEYWORDS) or click_pm >= 8.0 or drag_pm >= 3.0
        ):
            return RuleDecision("R1", "1.0", "", False, ["R1", "C2"], "step2_doc_workspace_prep")
        if kpm < 5.0 and (tot_act_sc_pm >= 120.0 or ib_dwell >= 25.0 or z_sweep >= 1.0):
            return RuleDecision("C6", "1.0", "", False, ["C6", "C2"], "step2_doc_reading")
        if 20.0 <= kpm < 55.0:
            return RuleDecision("C1", "0.2", "U3_BOUNDARY_TIE", True, ["C1", "C2"], "step3_doc_mid_kpm")
        return RuleDecision("C2", "0.2", "U3_BOUNDARY_TIE", True, ["C2", "R1", "C6"], "step3_doc_low_density")

    # 4) SLIDE (PPT, Keynote, Figma, Canva, Excel)
    if app_group == "SLIDE":
        if click_pm >= 3.5 or drag_pm >= 1.5 or sc_key_pm >= 2.0 or kpm >= 15.0:
            return RuleDecision("C3", "1.0", "", False, ["C3"], "step2_slide_making")
        return RuleDecision("C3", "0.2", "U3_BOUNDARY_TIE", True, ["C3", "C6", "R1"], "step3_slide_passive")

    # 5) PDF (Preview, Acrobat, GoodNotes, Zotero)
    if app_group == "PDF":
        if kpm >= 25.0:
            return RuleDecision("C1", "0.2", "U3_BOUNDARY_TIE", True, ["C1", "C6"], "step3_pdf_heavy_note")
        if tot_act_sc_pm >= 60.0 or drag_pm >= 1.0 or ib_dwell >= 15.0 or z_sweep >= 0.5 or act_ratio >= 12.0:
            return RuleDecision("C6", "1.0", "", False, ["C6"], "step2_pdf_deep_reading")
        return RuleDecision("C6", "0.2", "U3_BOUNDARY_TIE", True, ["C6", "C8", "D8"], "step3_pdf_still_reading")

    # 6) AI_APP (ChatGPT, Claude 전용 데스크톱 앱)
    if app_group == "AI_APP":
        if kpm < 5.0 and (not is_active_answer_deep_read) and (
            is_ai_wait_candidate
            or prev60_kpm >= 8.0
            or (prev60_click_pm >= 1.0 and tot_idle >= 18.0)
            or dyn_load == 1
            or is_ai_or_load_fidget_wait
        ):
            if tot_idle >= 18.0 or (act_ratio < 35.0 and tot_act_sc_pm < 100.0):
                return RuleDecision("R2", "1.0", "", False, ["R2", "C4"], "step2_ai_app_wait")
            return RuleDecision("R2", "0.2", "U3_BOUNDARY_TIE", True, ["R2", "C4"], "step3_ai_app_fidget_wait_or_read")
        return RuleDecision("C4", "1.0", "", False, ["C4"], "step2_ai_app_collab")

    # 7) MESSENGER (카카오톡, 디스코드, 슬랙, 팀즈 등)
    if app_group == "MESSENGER":
        if conv_paste_5m == "1":
            return RuleDecision("C6", "1.0", "", False, ["C6", "D1"], "step2_messenger_work_paste")
        if any(w in app_id for w in ("slack", "teams")) and kpm < 35.0 and click_pm >= 4.0:
            return RuleDecision("R1", "0.2", "U3_BOUNDARY_TIE", True, ["R1", "D1"], "step3_work_messenger")
        return RuleDecision("D1", "1.0", "", False, ["D1"], "step2_personal_chat")

    # 8) OTT (IINA, VLC, QuickTime, PotPlayer, Spotify, Apple Music 등)
    if app_group == "OTT":
        is_music_app = any(m in app_id for m in ("spotify", "apple.music", "melon"))
        if is_music_app or video_on == 0:
            # 비디오 디코더가 꺼진 순수 음악 앱(Spotify 등) 선곡·조작 후 본업 복귀 시 작업 준비(R1) 판별
            if ret_5m == "1" and (click_pm >= 1.5 or kpm >= 3.0 or dur <= 30.0):
                return RuleDecision("R1", "1.0", "", False, ["R1"], "step2_ott_music_bgm_prep")
            return RuleDecision("R1", "0.2", "U3_BOUNDARY_TIE", True, ["R1", "D8", "D6"], "step3_ott_no_video_ambig")
        if media_alt_10m >= 2:
            return RuleDecision("C7", "1.0", "", False, ["C7", "D6"], "step2_ott_lecture")
        return RuleDecision("D6", "1.0", "", False, ["D6"], "step2_ott_entertainment")

    # 9) SYSTEM (Finder, 탐색기, 시스템 설정, 캘린더, 수집기 설정 등)
    if app_group == "SYSTEM":
        is_dev_diag_app = any(
            k in app_id for k in ("activitymonitor", "taskmgr", "python", "console")
        )
        is_collector_popup = _has_any(title, ("공부시간 측정", "데이터 수집", "설문"))
        if (
            is_dev_diag_app
            and not is_collector_popup
            and (
                prev60_work >= 25.0
                or next60_work >= 25.0
                or localhost_on == 1
                or term_cpu >= 3.0
                or dyn_load == 1
            )
        ):
            return RuleDecision("X3", "0.2", "U3_BOUNDARY_TIE", True, ["X3", "R1"], "step3_system_dev_debug_or_prep")
        if kpm < 5.0 and (is_ai_wait_candidate or (is_ai_or_load_fidget_wait and click_pm < 6.0)):
            return RuleDecision("R2", "0.2", "U3_BOUNDARY_TIE", True, ["R2", "R1"], "step3_system_ai_wait_or_prep")
        if click_pm >= 2.0 or drag_pm >= 1.0 or win_sw_pm >= 2.0 or kpm >= 5.0:
            return RuleDecision("R1", "1.0", "", False, ["R1"], "step2_system_prep")
        return RuleDecision("R1", "0.2", "U3_BOUNDARY_TIE", True, ["R1", "R2"], "step3_system_idle")

    # 10) BROWSER (Safari, Chrome, Arc, Edge, Whale 등)
    if app_group == "BROWSER":
        # 한 세그먼트 안에 영상 시청과 문서/뉴스 탐색·정독이 섞인 복합 전환 구간은 AI 검토(+0.2 완충)로 배정
        if _has_mixed_video_and_reading_domains(all_doms):
            best_mix = "C6" if (conv_paste_5m == "1" or ret_10m == "1") else "D3"
            alt_mix = "D6" if best_mix == "C6" else "C6"
            return RuleDecision(
                best_mix, "0.2", "U3_BOUNDARY_TIE", True, [best_mix, alt_mix, "C7"], "step3_browser_mixed_domains"
            )

        # (a) 웹툰
        if _has_any(dom, WEBTOON_DOMAINS) and kpm < 5.0:
            return RuleDecision("D5", "1.0", "", False, ["D5"], "step2_browser_webtoon")

        # (b) 숏폼 (유튜브 쇼츠 / 인스타 릴스 / 틱톡 — 짧은 스크롤 후 15초~3분 무입력 정지 반복, 비디오 ON 필수)
        if is_shortform_ctx and kpm < 15.0 and (video_on == 1 or cont_media_idle <= 180.0):
            return RuleDecision("D2", "1.0", "", False, ["D2"], "step2_browser_shortform")

        # (c) 웹 AI 서비스 (ChatGPT, Claude, Gemini, Perplexity 등)
        if _has_any(dom, AI_DOMAINS):
            if kpm < 5.0 and (not is_active_answer_deep_read) and (
                is_ai_wait_candidate
                or prev60_kpm >= 8.0
                or (prev60_click_pm >= 1.0 and tot_idle >= 18.0)
                or is_ai_or_load_fidget_wait
            ):
                if tot_idle >= 18.0 or (act_ratio < 35.0 and tot_act_sc_pm < 100.0):
                    return RuleDecision("R2", "1.0", "", False, ["R2", "C4"], "step2_browser_ai_wait")
                return RuleDecision("R2", "0.2", "U3_BOUNDARY_TIE", True, ["R2", "C4"], "step3_browser_ai_fidget_wait_or_read")
            return RuleDecision("C4", "1.0", "", False, ["C4"], "step2_browser_ai_collab")

        # (d) GitHub / GitLab / Colab
        if _has_any(dom, CODE_REPO_DOMAINS):
            if "colab.research" in dom or "kaggle.com" in dom:
                if kpm >= 20.0:
                    return RuleDecision("X1", "1.0", "", False, ["X1", "X2"], "step2_browser_notebook_code")
                if dyn_load == 1 and kpm < 5.0:
                    return RuleDecision("R2", "1.0", "", False, ["R2", "X3"], "step2_browser_notebook_wait")
                return RuleDecision("X3", "1.0", "", False, ["X3", "X4"], "step2_browser_notebook_verify")
            if kpm < 12.0:
                return RuleDecision("X4", "1.0", "", False, ["X4", "C6"], "step2_browser_code_pr_review")
            return RuleDecision("X2", "1.0", "", False, ["X2", "C4"], "step2_browser_repo_edit")

        # (e) 전용 인강 플랫폼
        if _has_any(dom, LECTURE_DEDICATED_DOMAINS):
            if video_on == 1 or cont_media_idle >= 10.0:
                return RuleDecision("C7", "1.0", "", False, ["C7"], "step2_browser_dedicated_lecture")
            return RuleDecision("C6", "0.2", "U3_BOUNDARY_TIE", True, ["C6", "C7", "R1"], "step3_lecture_site_nav")

        # (f) 범용 영상 플랫폼 (YouTube, Netflix, 치지직 등; 단 music.youtube.com 순수 BGM 선곡 예외)
        if "music.youtube.com" in dom and video_on == 0:
            if ret_5m == "1":
                return RuleDecision("R1", "1.0", "", False, ["R1"], "step2_browser_ytmusic_bgm_prep")
            return RuleDecision("D3", "0.2", "U3_BOUNDARY_TIE", True, ["R1", "D3"], "step3_browser_ytmusic_browse")
        if _has_any(dom, VIDEO_STREAM_DOMAINS):
            if video_on == 1 and media_alt_10m >= 2:
                return RuleDecision("C7", "1.0", "", False, ["C7", "D6"], "step2_browser_youtube_lecture_alt")
            if (
                video_on == 1
                and kpm < 5.0
                and 15.0 <= cont_media_idle <= 180.0
                and 12_000.0 <= sc_interval_median_safe(sc_interval_ms) <= 180_000.0
                and sc_dn_pm > 0.0
            ):
                return RuleDecision("D2", "0.2", "U3_BOUNDARY_TIE", True, ["D2", "D6"], "step3_browser_periodic_shortform")
            if video_on == 1 and (cont_media_idle >= 30.0 or ret_10m == "0"):
                return RuleDecision("D6", "1.0", "", False, ["D6", "C7"], "step2_browser_ent_video")
            return RuleDecision("D6", "0.2", "U3_BOUNDARY_TIE", True, ["D6", "C7", "D3"], "step3_browser_video_browse")

        # (g) SNS (인스타, X, 스레드, 페이스북)
        if _has_any(dom, SNS_DOMAINS):
            if kpm >= 25.0 and (chars_enter <= 25.0 or post_enter_sd == 0):
                return RuleDecision("D1", "1.0", "", False, ["D1", "D4"], "step2_browser_sns_dm")
            return RuleDecision("D4", "1.0", "", False, ["D4", "D2"], "step2_browser_sns_feed")

        # (h) 학술 논문 · 공식 기술 문서 (구 C5 리서치 + C6 정독 -> C6 자료 탐색·문서 정독 통합)
        if _has_any(dom, ACADEMIC_TECH_DOMAINS):
            return RuleDecision("C6", "1.0", "", False, ["C6"], "step2_browser_tech_research_reading")

        # (i) 커뮤니티 · 쇼핑 · 위키
        if _has_any(dom, CASUAL_COMM_SHOP_DOMAINS):
            if conv_paste_5m == "1" and ret_5m == "1":
                return RuleDecision("C6", "1.0", "", False, ["C6", "D3"], "step2_browser_comm_converged_research")
            if any(shop in dom for shop in ("coupang", "musinsa", "29cm", "oliveyoung", "zigzag", "a-bly", "kurly", "ssg.com", "11st", "gmarket", "aliexpress", "shopping.naver")):
                return RuleDecision("D3", "1.0", "", False, ["D3"], "step2_browser_shopping_d3")
            if sec_since_work >= 900.0 or ret_10m == "0":
                return RuleDecision("D3", "1.0", "", False, ["D3"], "step2_browser_casual_surfing")
            # 쇼핑 외 커뮤니티/위키 단기 방문은 2차 AI가 제목 보고 C6 vs D3 판별
            return RuleDecision("D3", "0.2", "U3_BOUNDARY_TIE", True, ["D3", "C6"], "step3_browser_short_comm")

        # (j) 일반 웹페이지 (검색, 블로그, 뉴스, 레딧 등)
        if conv_paste_5m == "1" and ret_5m == "1":
            return RuleDecision("C6", "1.0", "", False, ["C6"], "step2_browser_paste_converged_research")
        if is_ai_or_load_fidget_wait and dur <= 45.0 and win_sw_pm >= 1.5 and copy_pm == 0.0:
            return RuleDecision("R2", "0.2", "U3_BOUNDARY_TIE", True, ["R2", "C6", "D3"], "step3_browser_ai_wait_tab_flip")
        if kpm < 5.0 and mouse_path_pm < 80.0 and sc_dn_pm >= 250.0 and video_on == 0 and ib_dwell < 5.0:
            return RuleDecision("D5", "0.2", "U3_BOUNDARY_TIE", True, ["D5", "D3", "C6"], "step3_browser_webtoon_like")
        if ret_10m == "0" and sec_since_work >= 600.0:
            return RuleDecision("D3", "1.0", "", False, ["D3"], "step2_browser_unconverged_surfing")

        cand_gen = "C6" if ret_10m == "1" else "D3"
        alt_gen = "D3" if cand_gen == "C6" else "C6"
        return RuleDecision(cand_gen, "0.2", "U3_BOUNDARY_TIE", True, [cand_gen, alt_gen], "step3_browser_title_review_needed")

    # 11) 미등록 앱 (UNKNOWN)
    if kpm >= 45.0:
        guess = "C1"
    elif video_on == 1 and kpm < 3.0:
        guess = "D6"
    elif (
        prev60_work >= 30.0
        or next60_work >= 30.0
        or localhost_on == 1
        or term_cpu >= 3.0
        or dyn_load == 1
    ):
        guess = "X3"
    else:
        guess = "R1"
    return RuleDecision(guess, "0.2", "U4_NOVEL_PATTERN", True, [guess, "R1", "D3"], "step4_unknown_app")


def sc_interval_median_safe(val_ms: float) -> float:
    return val_ms if val_ms > 0.0 else 0.0


def same_dwell_long(row: dict[str, str]) -> bool:
    return _f(row, "same_app_dwell_sec", 0.0) >= 45.0


def label_session_rows_by_rules(rows: list[dict[str, str]]) -> list[RuleDecision]:
    """
    세션(또는 전체 마스터 표) 행 리스트 전체에 대해 Step 0~2 정밀 규칙 판정을 수행합니다.
    AI 앱/웹/AI 통합 IDE에서 프롬프트 전송 직후 무입력 대기하거나, 키보드 입력 없이
    가벼운 마우스·스크롤·클릭·타 창 왕복을 하며 대기하는 R2(AI·작업 처리 대기) 문맥을 시간순 추적합니다.
    """
    decisions: list[RuleDecision] = []
    cur_sid: str | None = None
    last_ai_send_end_sec: float | None = None

    for r in rows:
        sid = r.get("session_id", "")
        if sid != cur_sid:
            cur_sid = sid
            last_ai_send_end_sec = None

        t0 = _f(r, "seg_start_sec", 0.0)
        t1 = _f(r, "seg_end_sec", 0.0)
        app_group = (r.get("app_group_tag") or "UNKNOWN").strip().upper()
        app_id = (r.get("app_id") or "").strip().lower()
        app_name_low = (r.get("app_name") or "").strip().lower()
        doc_ext = (r.get("teacher_doc_ext") or "").strip().lower()
        dom = (r.get("teacher_url_domain") or "").strip().lower()

        kpm = _f(r, "kpm", 0.0)
        kor_ratio = _f(r, "korean_key_ratio", 0.0)
        enter_pm = _f(r, "enter_per_min", 0.0)
        click_pm = _f(r, "pure_click_per_min", 0.0)
        paste_pm = _f(r, "primary_paste_per_min", 0.0)
        save_pm = _f(r, "primary_save_per_min", 0.0)

        is_ai_ide_prompt = (
            app_group == "IDE"
            and any(k in f"{app_id} {app_name_low}" for k in ("antigravity", "cursor", "windsurf"))
            and kpm >= 15.0
            and kor_ratio > 55.0
            and doc_ext not in (".md", ".txt", ".tex")
        )
        is_ai_loc = (
            (app_group == "AI_APP")
            or (app_group == "BROWSER" and _has_any(dom, AI_DOMAINS))
            or is_ai_ide_prompt
        )

        recent_ai_wait = (
            last_ai_send_end_sec is not None
            and 0.0 <= (t0 - last_ai_send_end_sec) <= 150.0
        )
        dec = label_single_row_by_rules(r, recent_ai_send_across_rows=recent_ai_wait)
        decisions.append(dec)

        copy_pm = _f(r, "primary_copy_per_min", 0.0)
        drag_pm = _f(r, "phys_drag_per_min", 0.0)
        z_sweep = _f(r, "text_z_sweep_per_min", 0.0)
        sel_len = _i(r, "max_selected_text_len", 0)
        answered_deep_read = copy_pm > 0.0 or sel_len >= 15 or drag_pm >= 4.0 or z_sweep >= 1.0

        # AI 창/AI IDE에서 실제 프롬프트 입력·전송 발생 시 전송 시각 갱신
        # (단순 여백 클릭·드래그 읽기는 전송 시각을 리셋하지 않으며, 답변 본격 정독 시작 또는 타 창 실질 타이핑 시 대기 종료)
        if is_ai_loc and (enter_pm > 0.0 or kpm >= 6.0 or paste_pm > 0.0):
            last_ai_send_end_sec = t1
        elif is_ai_loc and answered_deep_read and kpm < 5.0:
            last_ai_send_end_sec = None
        elif (not is_ai_loc) and (kpm >= 8.0 or paste_pm >= 1.0 or save_pm >= 1.0):
            last_ai_send_end_sec = None

    return decisions

#!/usr/bin/env python3
"""
================================================================================
🩺 [첫 연결테스트 원시 CSV 전수 진단기] verify_setup_test_raw.py
================================================================================
참여자(Mac / Windows)가 수행한 3단계 첫 연결테스트 원시 데이터 폴더(또는 .zip / .zip.enc)를 받아
4개 원시 CSV(99컬럼) + 0_session_meta.json + 전처리(127컬럼) + 1차 규칙 라벨링까지
빠짐없이 정상 동작하는지 15개 항목으로 자동 점검합니다.

[3단계 표준 연결테스트 기준]
  - 1단계: 브라우저에서 유튜브 영상 소리 켜고 10초 이상 재생
  - 2단계: 영상을 끄지 않고 새 탭에서 뉴스 기사 검색·드래그 복사 후 AI에게 요약 시키기
  - 3단계: AI 요약본을 메모장에 붙여넣고 한글 "안녕하세요" / 영어 "Hello" 직접 타이핑

[실행 예시]
  # 1) 간단 연결테스트 (기본 3단계, 15항목)
  python3 "src/pipeline/verify_setup_test_raw.py" "<원시_세션_폴더_또는_zip.enc_경로>"

  # 2) 심화 19단계 테스트 (항목당 40초 · 22종 클래스 + 피처 이상 점검 + 1차/2차 AI 라벨링 통합 출력)
  python3 "src/pipeline/verify_setup_test_raw.py" --mode full "<원시_세션_폴더_또는_zip.enc_경로>"

  # 3) 심화 테스트 + 2차 AI 라벨링까지 Gemini API로 즉시 실행 (GEMINI_API_KEY 필요)
  python3 "src/pipeline/verify_setup_test_raw.py" --mode full --call-gemini-api "<경로>"

  # 4) 심화 테스트 + 이미 생성된 2차 AI 판독 JSON 병합 비교
  python3 "src/pipeline/verify_setup_test_raw.py" --mode full --ai-json "<ai_decisions.json>" "<경로>"
================================================================================
"""

from __future__ import annotations

import argparse
from collections import Counter
import csv
import json
import os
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

from crypto_tools import decrypt_archive_to_raw_dir
from labeler.class_schema import ACTIVITY_CLASSES_22, CLASS_INFO_MAP
from labeler.compact_prompt_packer import (
    build_compact_prompt_markdown,
    call_gemini_api_for_prompt,
    load_ai_decisions_file,
    load_ai_notes_and_confidence_file,
)
from labeler.label_pipeline import run_labeling_on_rows
from labeler.rule_labeler import AI_DOMAINS, WORK_GROUPS, label_session_rows_by_rules
from pipeline.paths_config import AI_LABELED_DIR, DEFAULT_PRIVATE_PEM, PREPROCESSED_DIR
from raw_v2_preprocessor import process_single_session
from schema_v2 import (
    KEYBOARD_COLUMNS,
    MOUSE_COLUMNS,
    SYSTEM_TELEMETRY_COLUMNS,
    WINDOW_CONTEXT_COLUMNS,
)


def _read_csv_with_header(path: str) -> tuple[list[str], list[dict[str, str]]]:
    if not os.path.isfile(path):
        return ([], [])
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        headers = list(reader.fieldnames or [])
        rows = list(reader)
    return (headers, rows)


def _find_session_dirs(root_path: str) -> list[str]:
    if os.path.isfile(root_path):
        parent = os.path.dirname(os.path.abspath(root_path))
        if os.path.isfile(os.path.join(parent, "1_keyboard_events.csv")):
            return [parent]
        return []
    found: list[str] = []
    for cur_root, subdirs, files in os.walk(root_path):
        subdirs.sort()
        if "1_keyboard_events.csv" in files and "4_system_telemetry.csv" in files:
            subdirs[:] = []
            found.append(cur_root)
    return sorted(found)


def _f(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (ValueError, TypeError):
        return default


def _i(v: Any, default: int = 0) -> int:
    try:
        return int(float(v))
    except (ValueError, TypeError):
        return default


def diagnose_single_session_dir(session_dir: str) -> dict[str, Any]:
    session_name = os.path.basename(os.path.abspath(session_dir))
    meta_path = os.path.join(session_dir, "0_session_meta.json")
    kb_path = os.path.join(session_dir, "1_keyboard_events.csv")
    ms_path = os.path.join(session_dir, "2_mouse_events.csv")
    wn_path = os.path.join(session_dir, "3_window_context.csv")
    tl_path = os.path.join(session_dir, "4_system_telemetry.csv")

    meta: dict[str, Any] = {}
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as mf:
                meta = json.load(mf)
        except Exception:
            meta = {}

    kb_h, kb_rows = _read_csv_with_header(kb_path)
    ms_h, ms_rows = _read_csv_with_header(ms_path)
    wn_h, wn_rows = _read_csv_with_header(wn_path)
    tl_h, tl_rows = _read_csv_with_header(tl_path)

    os_plat = str(meta.get("os_platform") or meta.get("platform") or "unknown")
    nick = str(meta.get("subject_nickname") or "unknown")
    dur_sec = _f(meta.get("duration_sec") or meta.get("active_duration_sec"), 0.0)
    if dur_sec <= 0.0 and tl_rows:
        t0 = _i(tl_rows[0].get("epoch_ms"), 0)
        t1 = _i(tl_rows[-1].get("epoch_ms"), 0)
        if t1 > t0:
            dur_sec = (t1 - t0) / 1000.0

    results: list[tuple[str, str, str, str]] = []  # (등급: PASS/WARN/FAIL, 항목명, 실측값, 조치 가이드)

    def add(status: str, title: str, detail: str, hint: str = "") -> None:
        results.append((status, title, detail, hint))

    # -----------------------------------------------------------------
    # [그룹 0] 파일 존재 · 99컬럼 스키마 일치 · 메타데이터
    # -----------------------------------------------------------------
    schema_checks = [
        ("1_keyboard_events.csv", kb_h, KEYBOARD_COLUMNS, len(kb_rows)),
        ("2_mouse_events.csv", ms_h, MOUSE_COLUMNS, len(ms_rows)),
        ("3_window_context.csv", wn_h, WINDOW_CONTEXT_COLUMNS, len(wn_rows)),
        ("4_system_telemetry.csv", tl_h, SYSTEM_TELEMETRY_COLUMNS, len(tl_rows)),
    ]
    schema_mismatches = []
    empty_files = []
    for fname, actual_h, expected_h, rcnt in schema_checks:
        if actual_h != expected_h:
            schema_mismatches.append(f"{fname}({len(actual_h)}/{len(expected_h)}컬럼)")
        if rcnt == 0:
            empty_files.append(fname)

    if not schema_mismatches and not empty_files:
        add(
            "PASS",
            "01. 4대 원시 CSV 99컬럼 스키마 & 행 적재",
            f"키보드={len(kb_rows)}, 마우스={len(ms_rows)}, 창={len(wn_rows)}, 텔레메트리={len(tl_rows)}행",
        )
    else:
        add(
            "FAIL",
            "01. 4대 원시 CSV 99컬럼 스키마 & 행 적재",
            f"스키마불일치={schema_mismatches or '없음'}, 빈파일={empty_files or '없음'}",
            "Mac은 손쉬운 사용/입력 모니터링 권한, Windows는 백신 차단 여부를 확인하세요.",
        )

    prof = meta.get("initial_profile_10q") or {}
    chk = meta.get("setup_checklist") or {}
    if meta and prof:
        add(
            "PASS",
            "02. 0_session_meta.json & 초기 10문항 프로필",
            f"OS={os_plat}, 닉네임={nick}, 길이={dur_sec:.1f}초, 프로필키={len(prof)}개, 체크={chk}",
        )
    else:
        add(
            "WARN" if meta else "FAIL",
            "02. 0_session_meta.json & 초기 10문항 프로필",
            f"meta존재={bool(meta)}, 프로필키={len(prof)}개",
            "0_session_meta.json 누락 또는 초기 10문항 설문이 저장되지 않았습니다.",
        )

    # -----------------------------------------------------------------
    # [선행] 전처리(127컬럼) + 1차 규칙 라벨링 선실행 (Top 30 핵심 피처 동시 검증용)
    # -----------------------------------------------------------------
    seg_rows: list[dict[str, str]] = []
    rule_decs: list[Any] = []
    pipeline_exc: Exception | None = None
    try:
        seg_rows = process_single_session(session_dir)
        rule_decs = label_session_rows_by_rules(seg_rows)
    except Exception as exc:
        pipeline_exc = exc

    # -----------------------------------------------------------------
    # [그룹 1] 1단계 점검 — URL 도메인+1단계 경로 정밀 추출 · 오디오 · 비디오 · BGM
    # -----------------------------------------------------------------
    domains = Counter((r.get("url_domain") or "").strip().lower() for r in wn_rows if (r.get("url_domain") or "").strip())
    dom_paths: Counter[str] = Counter()
    title_domain_mismatches: list[str] = []
    for r in wn_rows:
        d = (r.get("url_domain") or "").strip().lower()
        p1 = (r.get("url_path_depth1") or "").strip().lower()
        ttl = (r.get("sanitized_title") or "").strip()
        ttl_l = ttl.lower()
        if d:
            dp = f"{d}{p1}" if (p1 and p1 != "/") else d
            dom_paths[dp] += 1
        # 창 제목 vs 도메인 뭉개짐(불일치) 자동 감지
        if "gemini" in ttl_l and d in ("google.com", "www.google.com") and p1 in ("", "/", "/search"):
            title_domain_mismatches.append(f"제목='Gemini'인데 도메인={d}{p1}")
        elif any(k in ttl_l for k in ("slides", "프레젠테이션", "google docs", "google 문서")) and d in ("google.com", "www.google.com") and p1 in ("", "/", "/search"):
            title_domain_mismatches.append(f"제목='{ttl[:24]}'인데 도메인={d}{p1}")
        elif ("shorts" in ttl_l or "#shorts" in ttl_l) and "youtube" in d and p1 != "/shorts":
            title_domain_mismatches.append(f"제목='Shorts'인데 경로={d}{p1 or '/'}")
    mismatch_uniq = sorted(set(title_domain_mismatches))

    non_empty_titles = sum(1 for r in wn_rows if (r.get("sanitized_title") or "").strip())
    has_yt_dom = any("youtube" in d or "youtu.be" in d for d in domains)
    has_yt_title = any(
        "youtube" in (r.get("sanitized_title") or "").lower() or "유튜브" in (r.get("sanitized_title") or "")
        for r in wn_rows
    )
    tour_hits: list[str] = []
    tour_misses: list[str] = []
    for label, pred in (
        ("유튜브", any("youtube" in dp or "youtu.be" in dp for dp in dom_paths)),
        ("쇼츠(/shorts)", any("/shorts" in dp for dp in dom_paths)),
        ("검색(/search)", any("/search" in dp or "search.naver" in dp for dp in dom_paths)),
        ("AI도메인", any(any(ad in d for ad in AI_DOMAINS) for d in domains)),
    ):
        (tour_hits if pred else tour_misses).append(label)

    if has_yt_dom and not mismatch_uniq:
        add(
            "PASS" if len(tour_hits) >= 2 else "WARN",
            "03. [1단계] 브라우저 URL 도메인+1단계 경로 정밀 추출",
            f"도메인/경로={dict(dom_paths.most_common(6))}, 투어탐지={tour_hits}, 미탐지={tour_misses or '없음'}, 유효제목={non_empty_titles}/{len(wn_rows)}행",
            "유튜브(/watch·/shorts)·구글검색(/search)·AI도메인(gemini/chatgpt 등)이 모두 분리되는지 확인하세요." if len(tour_hits) < 2 else "",
        )
    elif has_yt_dom and mismatch_uniq:
        add(
            "WARN",
            "03. [1단계] 브라우저 URL 도메인+1단계 경로 정밀 추출",
            f"도메인 뭉개짐 감지={mismatch_uniq[:3]} | 도메인/경로={dict(dom_paths.most_common(6))}",
            "창 제목과 url_domain이 불일치합니다(구버전 수집기 TITLE_DOMAIN_HINTS 버그 또는 UIA 주소창 읽기 실패).",
        )
    elif has_yt_title:
        add(
            "WARN",
            "03. [1단계] 브라우저 URL 도메인+1단계 경로 정밀 추출",
            f"창 제목에 유튜브는 잡혔으나 url_domain이 비어 있음 (도메인={dict(domains)})",
            "Mac은 Safari/Chrome '자동화(AppleEvents)' 권한 허용, Windows는 기본 브라우저 주소창 UIAutomation 확인 필요.",
        )
    else:
        add(
            "FAIL",
            "03. [1단계] 브라우저 URL 도메인+1단계 경로 정밀 추출",
            f"유튜브 도메인·제목 미감지 (도메인={dict(domains)}, 유효제목={non_empty_titles}/{len(wn_rows)})",
            "유튜브 재생 누락 또는 브라우저 자동화/접근성 권한 거부 상태입니다.",
        )

    audio_on_cnt = sum(1 for r in tl_rows if _i(r.get("is_audio_output_active"), 0) == 1)
    video_on_cnt = sum(1 for r in tl_rows if _i(r.get("gpu_video_decoder_active"), 0) == 1)
    bgm_only_cnt = sum(
        1
        for r in tl_rows
        if _i(r.get("is_audio_output_active"), 0) == 1 and _i(r.get("gpu_video_decoder_active"), 0) == 0
    )

    if audio_on_cnt >= 8:
        add("PASS", "04. [1단계] 오디오 출력 감지 (is_audio_output_active)", f"오디오 ON = {audio_on_cnt}/{len(tl_rows)}초")
    elif audio_on_cnt > 0:
        add(
            "WARN",
            "04. [1단계] 오디오 출력 감지 (is_audio_output_active)",
            f"오디오 ON = {audio_on_cnt}초 (권장 10초보다 짧음)",
            "유튜브를 음소거했거나 10초 미만으로 너무 짧게 틀었을 수 있습니다.",
        )
    else:
        add(
            "FAIL",
            "04. [1단계] 오디오 출력 감지 (is_audio_output_active)",
            "오디오 ON = 0초",
            "무음/일시정지 상태로 진행했거나 오디오 엔드포인트 감지가 실패했습니다.",
        )

    if video_on_cnt >= 5:
        add(
            "PASS",
            "05. [1단계] 전면 영상 디코더 감지 (gpu_video_decoder_active)",
            f"비디오 ON = {video_on_cnt}/{len(tl_rows)}초",
        )
    elif video_on_cnt > 0:
        add(
            "WARN",
            "05. [1단계] 전면 영상 디코더 감지 (gpu_video_decoder_active)",
            f"비디오 ON = {video_on_cnt}초 (짧게 감지됨)",
            "유튜브 화면을 띄워둔 시간이 짧았거나 웹 플레이어 음소거 상태였을 수 있습니다.",
        )
    else:
        add(
            "FAIL",
            "05. [1단계] 전면 영상 디코더 감지 (gpu_video_decoder_active)",
            "비디오 ON = 0초 (항상 0)",
            "구버전 Mac 수집기(패치 전)로 수집되었거나 웹 음소거 상태, 또는 Windows 도메인 매칭 실패입니다.",
        )

    # -----------------------------------------------------------------
    # [그룹 2] 2단계 점검 — 백그라운드 BGM · 스크롤/클릭홀드 · 드래그선택글자(독립) · 커서 · 단축키 · AI
    # -----------------------------------------------------------------
    if video_on_cnt > 0 and bgm_only_cnt >= 5:
        add(
            "PASS",
            "06. [2단계] 유튜브 백그라운드 탭 전환 시 BGM 분리 (audio=1 & video=0)",
            f"전면영상(video=1)={video_on_cnt}초 ↔ 백그라운드BGM(audio=1,video=0)={bgm_only_cnt}초 분리 성공!",
        )
    elif audio_on_cnt > 0 and bgm_only_cnt == 0 and video_on_cnt > 0:
        add(
            "WARN",
            "06. [2단계] 유튜브 백그라운드 탭 전환 시 BGM 분리 (audio=1 & video=0)",
            f"video=1({video_on_cnt}초)만 있고 audio=1&video=0 구간이 0초",
            "유튜브를 별도 창으로 띄워 계속 화면에 노출했거나, 2단계 시작 전에 영상을 껐을 수 있습니다.",
        )
    else:
        add(
            "WARN",
            "06. [2단계] 유튜브 백그라운드 탭 전환 시 BGM 분리 (audio=1 & video=0)",
            f"video=1({video_on_cnt}초), audio=1&video=0({bgm_only_cnt}초)",
            "05번(전면 비디오 감지)이 먼저 정상이어야 정확한 분리 판정이 가능합니다.",
        )

    scroll_cnt = sum(
        1
        for r in ms_rows
        if abs(_f(r.get("scroll_px_dy"), 0.0)) > 0 or abs(_f(r.get("scroll_line_dy"), 0.0)) > 0
    )
    cursor_shapes = Counter((r.get("cursor_shape") or "").strip() for r in ms_rows if (r.get("cursor_shape") or "").strip())
    non_arrow_shapes = {k: v for k, v in cursor_shapes.items() if k and k != "Arrow"}
    drag_events = sum(1 for r in ms_rows if "drag" in (r.get("event_type") or "").lower())

    max_down_scroll = max((_f(r.get("active_down_scroll_px_per_min"), 0.0) for r in seg_rows), default=0.0)
    max_scroll_iv = max((_f(r.get("scroll_interval_median_ms"), 0.0) for r in seg_rows), default=0.0)
    max_click_hold = max((_f(r.get("click_hold_mean_ms"), 0.0) for r in seg_rows), default=0.0)

    if scroll_cnt > 0 and max_down_scroll > 0 and max_scroll_iv > 0 and max_click_hold > 0 and drag_events > 0:
        add(
            "PASS",
            "07A. [2단계] 연속 스크롤 · 클릭 홀드 · 물리 드래그 이벤트",
            f"스크롤={scroll_cnt}건(아래최대={max_down_scroll:.0f}px/m, 간격={max_scroll_iv:.0f}ms), 클릭홀드={max_click_hold:.0f}ms, 드래그={drag_events}건",
        )
    elif scroll_cnt > 0 and max_click_hold > 0:
        add(
            "WARN",
            "07A. [2단계] 연속 스크롤 · 클릭 홀드 · 물리 드래그 이벤트",
            f"스크롤={scroll_cnt}건(아래최대={max_down_scroll:.0f}px/m, 간격={max_scroll_iv:.0f}ms), 클릭홀드={max_click_hold:.0f}ms, 드래그={drag_events}건",
            "뉴스 기사를 아래로 3~5회 연속 스크롤하고 문장을 마우스로 드래그했는지 확인하세요.",
        )
    else:
        add(
            "FAIL",
            "07A. [2단계] 연속 스크롤 · 클릭 홀드 · 물리 드래그 이벤트",
            f"스크롤={scroll_cnt}건, 아래최대={max_down_scroll:.0f}px/m, 클릭홀드={max_click_hold:.0f}ms, 드래그={drag_events}건",
            "마우스 스크롤 또는 mouse_down↔mouse_up 클릭 쌍 수집이 누락되었습니다.",
        )

    # 07B: 드래그 선택 글자 길이(selected_text_char_len) 독립 검증
    sel_valid_vals: list[int] = []
    sel_nan_cnt = 0
    for r in wn_rows:
        raw_s = str(r.get("selected_text_char_len") or "").strip().lower()
        if raw_s in ("", "nan", "none"):
            sel_nan_cnt += 1
        else:
            sel_valid_vals.append(_i(raw_s, 0))
    max_sel_len = max(sel_valid_vals, default=0)
    pos_sel_cnt = sum(1 for v in sel_valid_vals if v > 0)

    if max_sel_len > 0:
        add(
            "PASS",
            "07B. [2단계] 드래그 선택 글자 길이 (selected_text_char_len)",
            f"최대선택글자={max_sel_len}자 (양수행={pos_sel_cnt}건, 유효행={len(sel_valid_vals)}건, NaN/미지원={sel_nan_cnt}건)",
        )
    elif sel_valid_vals and drag_events > 0:
        add(
            "FAIL",
            "07B. [2단계] 드래그 선택 글자 길이 (selected_text_char_len)",
            f"최대선택글자=0자 (전부 0 고착! 유효행={len(sel_valid_vals)}건, 드래그={drag_events}건, NaN={sel_nan_cnt}건)",
            "드래그 이벤트는 잡혔으나 선택 글자 길이가 전부 0입니다. Mac은 손쉬운 사용 권한, Windows는 최신 UIA 수집기(.exe) 여부를 확인하세요.",
        )
    else:
        add(
            "WARN",
            "07B. [2단계] 드래그 선택 글자 길이 (selected_text_char_len)",
            f"최대선택글자=0자 (유효행={len(sel_valid_vals)}건, NaN/미지원={sel_nan_cnt}건, 드래그={drag_events}건)",
            "글자 드래그를 하지 않았거나, 현재 창이 선택 텍스트 UIA 읽기를 지원하지 않아 NaN 처리되었습니다.",
        )

    ibeam_cnt = sum(v for k, v in cursor_shapes.items() if "ibeam" in k.lower())
    hand_cnt = sum(v for k, v in cursor_shapes.items() if "pointing" in k.lower() or "hand" in k.lower())
    if not non_arrow_shapes and ms_rows:
        add(
            "WARN",
            "08. [2단계] 커서 형태 다양성 (IBeam & PointingHand)",
            f"Arrow만 감지됨 ({dict(cursor_shapes)})",
            "글자 위(IBeam)·링크 위(PointingHand) 커서 시그니처 매칭을 확인하세요.",
        )
    elif hand_cnt == 0 or ibeam_cnt == 0:
        add(
            "WARN",
            "08. [2단계] 커서 형태 다양성 (IBeam & PointingHand)",
            f"IBeam={ibeam_cnt}건, PointingHand={hand_cnt}건 (전체={dict(cursor_shapes)})",
            "뉴스 기사 링크 위(PointingHand)와 본문 텍스트 위(IBeam)에 커서를 올렸는지 확인하세요.",
        )
    else:
        add(
            "PASS",
            "08. [2단계] 커서 형태 다양성 (IBeam & PointingHand)",
            f"IBeam={ibeam_cnt}건, PointingHand={hand_cnt}건 (전체={dict(cursor_shapes)})",
        )

    key_tokens = Counter((r.get("key_token") or "").strip() for r in kb_rows if r.get("event_type") == "key_down")
    copy_cnt = sum(key_tokens[t] for t in ("Primary_C", "Cmd_C", "Primary_X", "Cmd_X"))
    paste_cnt = sum(key_tokens[t] for t in ("Primary_V", "Cmd_V"))
    save_cnt = sum(key_tokens[t] for t in ("Primary_S", "Cmd_S"))
    undo_cnt = sum(key_tokens[t] for t in ("Primary_Z", "Cmd_Z"))
    max_del_burst = max((_f(r.get("del_burst_per_min"), 0.0) for r in seg_rows), default=0.0)
    clip_seqs = [_i(r.get("clipboard_change_seq"), 0) for r in tl_rows if (r.get("clipboard_change_seq") or "") != ""]
    clip_changes = sum(1 for i in range(1, len(clip_seqs)) if clip_seqs[i] != clip_seqs[i - 1])

    if (copy_cnt > 0 or clip_changes > 0) and paste_cnt > 0 and (save_cnt > 0 or undo_cnt > 0 or max_del_burst > 0):
        add(
            "PASS",
            "09. [2~3단계] 복붙 · 저장(S) · 되돌리기(Z) · 삭제버스트 & 클립보드",
            f"복사={copy_cnt}, 붙여넣기={paste_cnt}, 저장(S)={save_cnt}, 되돌리기(Z)={undo_cnt}, 삭제버스트최대={max_del_burst:.1f}/m, 클립보드변화={clip_changes}회",
        )
    elif (copy_cnt > 0 or clip_changes > 0) and paste_cnt > 0:
        add(
            "WARN",
            "09. [2~3단계] 복붙 · 저장(S) · 되돌리기(Z) · 삭제버스트 & 클립보드",
            f"복사={copy_cnt}, 붙여넣기={paste_cnt}, 클립보드변화={clip_changes}회 | 저장(S)={save_cnt}, 되돌리기(Z)={undo_cnt}, 삭제버스트={max_del_burst:.1f}/m",
            "복붙은 정상이나 메모장에서 Backspace 3연속·Ctrl/Cmd+Z·Ctrl/Cmd+S 편집 루틴이 누락되었습니다.",
        )
    elif clip_changes > 0 or copy_cnt > 0 or paste_cnt > 0:
        add(
            "WARN",
            "09. [2~3단계] 복붙 · 저장(S) · 되돌리기(Z) · 삭제버스트 & 클립보드",
            f"복사={copy_cnt}, 붙여넣기={paste_cnt}, 저장={save_cnt}, 되돌리기={undo_cnt}, 클립보드변화={clip_changes}회",
            "우클릭 메뉴/웹 복사 버튼을 썼으면 복사키는 0일 수 있습니다 (클립보드 변화가 >0이면 정상).",
        )
    else:
        add(
            "FAIL",
            "09. [2~3단계] 복붙 · 저장(S) · 되돌리기(Z) · 삭제버스트 & 클립보드",
            "복사=0, 붙여넣기=0, 저장=0, 되돌리기=0, 클립보드변화=0",
            "복붙 단계를 건너뛰었거나 조합키(mod_mask)/클립보드 시퀀스 수집 오류입니다.",
        )

    has_ai_dom = any(
        any(ad in (r.get("url_domain") or "").lower() for ad in AI_DOMAINS)
        or any(k in (r.get("app_name") or "").lower() for k in ("chatgpt", "claude", "cursor", "antigravity", "gemini"))
        or any(k in (r.get("onscreen_zstack_json") or "").lower() for k in ("geminimacos", "openai.chat", "claude"))
        for r in wn_rows
    )
    has_ai_title_only = any(
        any(k in (r.get("sanitized_title") or "").lower() for k in ("chatgpt", "claude", "gemini", "perplexity", "뤼튼"))
        for r in wn_rows
    )
    if has_ai_dom:
        add("PASS", "10. [2단계] AI 서비스(도메인/앱) 전환 감지", "AI 도메인/전용 앱 컨텍스트 정상 확인됨")
    elif has_ai_title_only:
        add(
            "WARN",
            "10. [2단계] AI 서비스(도메인/앱) 전환 감지",
            f"창 제목에만 AI가 감지되고 url_domain은 미매칭 (도메인={dict(domains.most_common(5))})",
            "AI 웹페이지의 도메인 추출이 google.com/search 등으로 뭉개졌을 가능성이 높습니다.",
        )
    else:
        add(
            "WARN",
            "10. [2단계] AI 서비스(도메인/앱) 전환 감지",
            "AI 도메인/창 제목 미감지",
            "참여자가 AI 요약 단계를 생략했거나 미등록 AI 도메인을 사용했을 수 있습니다.",
        )

    # -----------------------------------------------------------------
    # [그룹 3] 3단계 점검 — 한/영 IME · 키보드 쌍/권한폴백/타이밍 · 시스템 텔레메트리 · 미디어/유휴
    # -----------------------------------------------------------------
    apps_seen = Counter((r.get("app_name") or "").strip() for r in wn_rows if (r.get("app_name") or "").strip())
    ime_counts = Counter(
        (r.get("ime_language") or "").strip()
        for r in kb_rows
        if r.get("event_type") == "key_down" and (r.get("key_token") or "") == "ALPHA"
    )
    kor_alpha = sum(v for k, v in ime_counts.items() if "korean" in k.lower() or "hangul" in k.lower())
    eng_alpha = sum(v for k, v in ime_counts.items() if "english" in k.lower() or "abc" in k.lower() or k.lower() == "en")

    if kor_alpha >= 4 and eng_alpha >= 3:
        add(
            "PASS",
            '11. [3단계] 한/영 IME 양방향 전환 감지 (한글 + 영문 문장)',
            f"한글 글자타수={kor_alpha}타, 영문 글자타수={eng_alpha}타 (전체 IME={dict(ime_counts)})",
        )
    elif kor_alpha > 0 and eng_alpha > 0:
        add(
            "WARN",
            '11. [3단계] 한/영 IME 양방향 전환 감지 (한글 + 영문 문장)',
            f"한글={kor_alpha}타, 영문={eng_alpha}타로 타수가 다소 적음 (전체={dict(ime_counts)})",
            "한글 또는 영어를 복붙으로 대체했는지 확인하세요.",
        )
    else:
        add(
            "FAIL",
            '11. [3단계] 한/영 IME 양방향 전환 감지 (한글 + 영문 문장)',
            f"한쪽 언어만 찍힘! 한글={kor_alpha}타, 영문={eng_alpha}타 (전체={dict(ime_counts)})",
            "한/영 중 하나를 안 쳤거나, OS 입력기(IME) 상태 갱신 버그입니다.",
        )

    n_down = sum(1 for r in kb_rows if r.get("event_type") == "key_down")
    n_up = sum(1 for r in kb_rows if r.get("event_type") == "key_up")
    n_sec_in = sum(1 for r in kb_rows if _i(r.get("is_secure_input"), 0) == 1)
    if n_down >= 10 and n_up >= int(n_down * 0.7):
        add(
            "PASS",
            "12. [3단계] 키보드 key_down ↔ key_up 쌍 매칭 & 보안잠금 유무",
            f"key_down={n_down}건, key_up={n_up}건, 보안입력(Hands-Off)={n_sec_in}건",
        )
    else:
        add(
            "FAIL",
            "12. [3단계] 키보드 key_down ↔ key_up 쌍 매칭 & 보안잠금 유무",
            f"key_down={n_down}건, key_up={n_up}건, 보안입력={n_sec_in}건",
            "key_up 누락 시 Hold Time=0이 됩니다. 비밀번호 창 활성화(SecureInput 고착) 또는 후킹 권한을 확인하세요.",
        )

    # 13. 키보드 권한 폴백(hand_zone) · 타이밍(flight/rollover) · 스페이스바
    kb_down_rows = [r for r in kb_rows if r.get("event_type") == "key_down"]
    hand_zones = Counter((r.get("hand_zone") or "").strip() for r in kb_down_rows)
    other_zone_ratio = (hand_zones.get("Other", 0) / len(kb_down_rows)) if kb_down_rows else 0.0
    max_flight_mean = max((_f(r.get("flight_mean_ms"), 0.0) for r in seg_rows), default=0.0)
    max_flight_std = max((_f(r.get("flight_std_ms"), 0.0) for r in seg_rows), default=0.0)
    max_rollover = max((_f(r.get("rollover_ratio"), 0.0) for r in seg_rows), default=0.0)
    max_space_pm = max((_f(r.get("space_per_min"), 0.0) for r in seg_rows), default=0.0)

    if len(kb_down_rows) >= 10 and other_zone_ratio >= 0.80:
        add(
            "FAIL",
            "13. [3단계] 키보드 권한 폴백(hand_zone) · 타이밍(flight) · 스페이스바",
            f"hand_zone Other={other_zone_ratio*100:.0f}%({dict(hand_zones)}) | flight={max_flight_mean:.0f}±{max_flight_std:.0f}ms, rollover={max_rollover:.2f}, space={max_space_pm:.1f}/m",
            "입력 모니터링 권한 미허용으로 키코드가 Other로 폴백되고 있습니다!",
        )
    elif max_flight_mean > 0 and max_flight_std > 0 and max_space_pm > 0:
        add(
            "PASS",
            "13. [3단계] 키보드 권한 폴백(hand_zone) · 타이밍(flight) · 스페이스바",
            f"hand_zone={dict(hand_zones)} | flight={max_flight_mean:.0f}±{max_flight_std:.0f}ms, rollover={max_rollover:.2f}, space={max_space_pm:.1f}/m",
        )
    else:
        add(
            "WARN",
            "13. [3단계] 키보드 권한 폴백(hand_zone) · 타이밍(flight) · 스페이스바",
            f"hand_zone={dict(hand_zones)} | flight={max_flight_mean:.0f}±{max_flight_std:.0f}ms, rollover={max_rollover:.2f}, space={max_space_pm:.1f}/m",
            "띄어쓰기가 포함된 연속 문장을 타이핑했는지 확인하세요 (space_per_min 또는 flight_std=0).",
        )

    # 14. 시스템 텔레메트리 4대장(front_cpu/sys_cpu/ram/gpu) & 전체화면(is_fullscreen)
    max_front_cpu = max((_f(r.get("front_cpu_pct_mean"), 0.0) for r in seg_rows), default=0.0)
    max_sys_cpu = max((_f(r.get("sys_cpu_pct_mean"), 0.0) for r in seg_rows), default=0.0)
    max_ram_pct = max((_f(r.get("ram_used_pct_mean"), 0.0) for r in seg_rows), default=0.0)
    max_gpu_pct = max((_f(r.get("gpu_util_pct_mean"), 0.0) for r in seg_rows), default=0.0)
    fs_cnt = sum(1 for r in wn_rows if _i(r.get("is_fullscreen"), 0) == 1)

    zero_core_tel = [
        name for name, val in (("front_cpu", max_front_cpu), ("sys_cpu", max_sys_cpu), ("ram_pct", max_ram_pct)) if val <= 0.0
    ]
    if zero_core_tel:
        add(
            "FAIL",
            "14. [시스템] CPU·RAM·GPU 텔레메트리 & 전체화면 감지",
            f"핵심 0 고착={zero_core_tel} | front_cpu={max_front_cpu:.1f}%, sys_cpu={max_sys_cpu:.1f}%, ram={max_ram_pct:.1f}%, gpu={max_gpu_pct:.1f}%, 전체화면={fs_cnt}행",
            "4_system_telemetry.csv의 CPU/RAM 수집이 0으로 고착되어 있습니다.",
        )
    elif max_gpu_pct <= 0.0:
        add(
            "WARN",
            "14. [시스템] CPU·RAM·GPU 텔레메트리 & 전체화면 감지",
            f"front_cpu={max_front_cpu:.1f}%, sys_cpu={max_sys_cpu:.1f}%, ram={max_ram_pct:.1f}%, gpu=0.0%(고착!), 전체화면={fs_cnt}행",
            "유튜브 재생 중에도 gpu_util_pct가 0입니다(Windows PDH GPU 카운터 또는 macOS IOAccelerator 확인).",
        )
    else:
        add(
            "PASS" if fs_cnt > 0 else "WARN",
            "14. [시스템] CPU·RAM·GPU 텔레메트리 & 전체화면 감지",
            f"front_cpu={max_front_cpu:.1f}%, sys_cpu={max_sys_cpu:.1f}%, ram={max_ram_pct:.1f}%, gpu={max_gpu_pct:.1f}%, 전체화면={fs_cnt}행",
            "유튜브 시청 중 전체화면(F 키) 5초 전환 테스트가 누락되었습니다(시스템 리소스는 정상)." if fs_cnt == 0 else "",
        )

    # 15. 미디어 연속 무입력 시청 · 일시정지/재생 토글 · 단기 유휴 누적
    max_cont_media = max((_f(r.get("continuous_media_no_input_sec"), 0.0) for r in seg_rows), default=0.0)
    max_media_toggle = max((_i(r.get("media_toggle_cnt_5m"), 0) for r in seg_rows), default=0)
    max_idle_run = max((_f(r.get("total_idle_run_sec"), 0.0) for r in seg_rows), default=0.0)

    if max_cont_media >= 8.0 and max_media_toggle >= 1 and max_idle_run >= 8.0:
        add(
            "PASS",
            "15. [1단계] 미디어 손떼고 시청 · 일시정지 토글 · 유휴 누적",
            f"연속미디어무입력={max_cont_media:.1f}초, 미디어토글={max_media_toggle}회, 최대무입력={max_idle_run:.1f}초",
        )
    else:
        add(
            "WARN",
            "15. [1단계] 미디어 손떼고 시청 · 일시정지 토글 · 유휴 누적",
            f"연속미디어무입력={max_cont_media:.1f}초, 미디어토글={max_media_toggle}회, 최대무입력={max_idle_run:.1f}초",
            "유튜브 재생 중 손 떼고 12초 이상 시청 및 1회 일시정지→재생을 수행했는지 확인하세요.",
        )

    # -----------------------------------------------------------------
    # [그룹 4] 전처리(127컬럼) + 1차 규칙 라벨링 시뮬레이션 검증
    # -----------------------------------------------------------------
    if pipeline_exc is None:
        cls_dist = Counter(d.activity_class for d in rule_decs)
        grp_dist = Counter(r.get("app_group_tag", "") for r in seg_rows)
        has_work_grp = any(g in WORK_GROUPS for g in grp_dist)
        holds_pos = [
            _f(r.get("hold_mean_ms"), 0.0)
            for r in seg_rows
            if _f(r.get("hold_mean_ms"), 0.0) > 0.0
        ]
        conv_ok = any(
            r.get("return_to_work_within_5m") == "1" or r.get("converged_paste_within_5m") == "1"
            for r in seg_rows
        )

        add(
            "PASS" if len(seg_rows) >= 2 else "WARN",
            "16. [파이프라인] 가변 세그먼트 전처리 (127컬럼 생성)",
            f"생성 세그먼트={len(seg_rows)}행, 창그룹={dict(grp_dist)}, 평균Hold유효행={len(holds_pos)}행",
        )
        if has_work_grp and conv_ok:
            add(
                "PASS",
                "17. [파이프라인] 메모/작업창 인식 & 미래 본업 복붙 수렴",
                f"활성 앱 목록={dict(apps_seen)}, 본업복귀/복붙수렴=성공",
            )
        else:
            add(
                "WARN",
                "17. [파이프라인] 메모/작업창 인식 & 미래 본업 복붙 수렴",
                f"활성 앱={dict(apps_seen)}, 작업창인식={has_work_grp}, 복붙수렴={conv_ok}",
                "사용한 메모 앱이 app_group_tag='DOC'에 등록되어 있는지 확인하세요.",
            )
        add(
            "PASS" if len(cls_dist) >= 2 else "WARN",
            "18. [파이프라인] 1차 규칙 라벨링 클래스 분포",
            f"판정 클래스={dict(cls_dist)} (미확정 AI검토대상={sum(1 for d in rule_decs if d.needs_ai_review)}/{len(rule_decs)}행)",
        )
    else:
        add(
            "FAIL",
            "16~18. [파이프라인] 전처리 및 1차 라벨링 실행 오류",
            f"{type(pipeline_exc).__name__}: {pipeline_exc}",
            "원시 CSV 타임스탬프/컬럼 파싱 중 예외가 발생했습니다.",
        )

    # 수동 검수용 증적 샘플표 (도메인/앱 전환 및 선택글자>0 대표 행 최대 12건)
    evidence_samples: list[dict[str, str]] = []
    if wn_rows:
        t0_ep = _i(wn_rows[0].get("epoch_ms"), 0)
        seen_sig: set[tuple[str, str, str, bool]] = set()
        for r in wn_rows:
            app_n = (r.get("app_name") or "").strip()
            dom = (r.get("url_domain") or "").strip().lower()
            p1 = (r.get("url_path_depth1") or "").strip()
            dp = f"{dom}{p1}" if (dom and p1 and p1 != "/") else dom
            ttl = (r.get("sanitized_title") or "").strip()
            raw_sel = str(r.get("selected_text_char_len") or "").strip()
            sel_disp = "NaN" if raw_sel.lower() in ("", "nan", "none") else raw_sel
            sel_pos_flag = sel_disp not in ("0", "NaN")
            fs_disp = "Y" if _i(r.get("is_fullscreen"), 0) == 1 else "-"
            sig = (app_n, dp, ttl[:20], sel_pos_flag)
            if sig in seen_sig:
                continue
            seen_sig.add(sig)
            rel_s = max(0.0, (_i(r.get("epoch_ms"), t0_ep) - t0_ep) / 1000.0)
            evidence_samples.append({
                "sec": f"{rel_s:5.0f}s",
                "app": app_n[:14],
                "dom_path": (dp or "-")[:28],
                "title": (ttl or "-")[:26],
                "sel": sel_disp,
                "fs": fs_disp,
            })
            if len(evidence_samples) >= 12:
                break

    counts = Counter(r[0] for r in results)
    return {
        "session_name": session_name,
        "session_dir": session_dir,
        "os_platform": os_plat,
        "nickname": nick,
        "duration_sec": dur_sec,
        "summary_counts": dict(counts),
        "results": results,
        "evidence_samples": evidence_samples,
    }


def print_report(rep: dict[str, Any]) -> None:
    icon_map = {"PASS": "✅ PASS", "WARN": "⚠️ WARN", "FAIL": "❌ FAIL"}
    print("=" * 92)
    print(
        f"🩺 연결테스트 진단 리포트: {rep['session_name']}\n"
        f"   닉네임={rep['nickname']} | OS={rep['os_platform']} | 길이={rep['duration_sec']:.1f}초 | "
        f"결과={rep['summary_counts']}"
    )
    print("=" * 92)
    for status, title, detail, hint in rep["results"]:
        print(f"{icon_map.get(status, status)} | {title}")
        print(f"         ↳ 실측: {detail}")
        if hint and status != "PASS":
            print(f"         💡 조치: {hint}")
    samples = rep.get("evidence_samples") or []
    if samples:
        print("-" * 92)
        print("🔎 [수동 검수용 창/URL/선택글자 증적 샘플] (최대 12건)")
        print(f"  {'시간':>6} | {'활성앱':<14} | {'url_domain+경로':<28} | {'선택글자':>6} | {'FS':<2} | {'창제목(일부)'}")
        print("  " + "-" * 88)
        for s in samples:
            print(
                f"  {s['sec']:>6} | {s['app']:<14} | {s['dom_path']:<28} | {s['sel']:>6} | {s['fs']:<2} | {s['title']}"
            )
    print("-" * 92)
    n_fail = rep["summary_counts"].get("FAIL", 0)
    n_warn = rep["summary_counts"].get("WARN", 0)
    if n_fail == 0 and n_warn == 0:
        print("🎉 최종 판정: [완벽 통과] 모든 센서·권한·BGM분리·한영전환·전처리·라벨링이 100% 정상입니다!")
    elif n_fail == 0:
        print(f"🟡 최종 판정: [조건부 통과 (경고 {n_warn}건)] 치명적 수집 불능은 없으나 위 ⚠️ 항목을 확인하세요.")
    else:
        print(f"🔴 최종 판정: [재테스트 필요 (실패 {n_fail}건, 경고 {n_warn}건)] ❌ 항목 해결 후 재수집이 필요합니다.")
    print("=" * 92)


def _audit_feature_anomalies(
    kb_rows: list[dict[str, str]],
    ms_rows: list[dict[str, str]],
    wn_rows: list[dict[str, str]],
    tl_rows: list[dict[str, str]],
    seg_rows: list[dict[str, str]],
) -> list[tuple[str, str, str]]:
    """원시 99컬럼 및 전처리 127컬럼에서 수집 누락·고착·이상치 피처를 자동 탐지합니다."""
    anomalies: list[tuple[str, str, str]] = []

    # 1) 키보드 피처 점검
    kb_down = [r for r in kb_rows if r.get("event_type") == "key_down"]
    kb_up = [r for r in kb_rows if r.get("event_type") == "key_up"]
    if not kb_down:
        anomalies.append(("FAIL", "1_keyboard_events (전체)", "key_down 이벤트가 0건입니다 (입력 모니터링 권한 확인)."))
    else:
        zones = Counter((r.get("hand_zone") or "").strip() for r in kb_down)
        if len(kb_down) >= 10 and zones.get("Other", 0) >= int(len(kb_down) * 0.8):
            anomalies.append((
                "FAIL",
                "hand_zone / key_token (키보드 폴백 의심)",
                f"key_down {len(kb_down)}건 중 Other={zones.get('Other', 0)}건 → 입력 모니터링 미허용 폴백 모드 가능성 높음!",
            ))
        toks = Counter((r.get("key_token") or "").strip() for r in kb_down)
        if toks.get("Primary_Other", 0) >= 2 and sum(toks[k] for k in ("Primary_C", "Primary_V", "Primary_S", "Primary_Z")) == 0:
            anomalies.append((
                "FAIL",
                "key_token (Cmd/Ctrl 단축키)",
                f"Primary_Other={toks['Primary_Other']}건인데 Primary_C/V/S/Z=0건 → 조합키 키코드 인식 실패(권한 폴백).",
            ))
        if len(kb_up) < int(len(kb_down) * 0.7):
            anomalies.append((
                "WARN",
                "key_up (Hold Time 계산 기반)",
                f"key_down={len(kb_down)} 대비 key_up={len(kb_up)}건으로 누락 비율이 높습니다.",
            ))
        imes = Counter((r.get("ime_language") or "").strip() for r in kb_down if (r.get("key_token") or "") == "ALPHA")
        if len(imes) <= 1 and len(kb_down) >= 15:
            anomalies.append((
                "WARN",
                "ime_language (한/영 전환)",
                f"단일 언어만 감지됨 ({dict(imes)}). 한/영 모두 타이핑했다면 IME 갱신 오류 확인 필요.",
            ))

    # 2) 마우스 피처 점검
    if not ms_rows:
        anomalies.append(("FAIL", "2_mouse_events (전체)", "마우스 이벤트가 0건입니다."))
    else:
        ev_types = Counter((r.get("event_type") or "").strip() for r in ms_rows)
        scroll_cnt = sum(
            1 for r in ms_rows
            if abs(_f(r.get("scroll_px_dy"), 0.0)) > 0 or abs(_f(r.get("scroll_line_dy"), 0.0)) > 0
        )
        if scroll_cnt == 0:
            anomalies.append(("FAIL", "scroll_px_dy / scroll_line_dy", "스크롤 이벤트가 0건입니다 (권한 또는 스크롤 훅 누락)."))
        click_cnt = sum(ev_types[k] for k in ("left_down", "left_up", "right_down", "right_up"))
        if click_cnt == 0:
            anomalies.append(("FAIL", "left_down / left_up (클릭)", "마우스 클릭 이벤트가 0건입니다 (전역 CGEventTap 차단 의심)."))
        drag_cnt = sum(v for k, v in ev_types.items() if "drag" in k)
        if drag_cnt == 0:
            anomalies.append(("WARN", "left_drag (물리/글자 드래그)", "드래그 이벤트가 0건입니다."))
        shapes = Counter((r.get("cursor_shape") or "").strip() for r in ms_rows)
        if len(shapes) <= 1 and "Arrow" in shapes:
            anomalies.append(("WARN", "cursor_shape (IBeam/PointingHand)", f"Arrow만 감지됨 ({dict(shapes)})."))
        nonzero_delta = sum(1 for r in ms_rows if abs(_f(r.get("raw_dx"), 0.0)) > 0 or abs(_f(r.get("raw_dy"), 0.0)) > 0)
        if nonzero_delta == 0:
            anomalies.append(("WARN", "raw_dx / raw_dy", "하드웨어 마우스 델타가 모두 0입니다."))

    # 3) 활성창·UI 문맥 피처 점검
    if not wn_rows:
        anomalies.append(("FAIL", "3_window_context (전체)", "창 문맥 행이 0건입니다."))
    else:
        roles_nonempty = sum(1 for r in wn_rows if (r.get("focused_ui_role") or "").strip())
        sel_pos = sum(1 for r in wn_rows if _i(r.get("selected_text_char_len"), 0) > 0)
        sb_valid = sum(1 for r in wn_rows if _f(r.get("ui_scrollbar_pos_pct"), -1.0) >= 0.0)
        if roles_nonempty == 0 and sel_pos == 0 and sb_valid == 0:
            anomalies.append((
                "FAIL",
                "focused_ui_role / selected_text_char_len / ui_scrollbar_pos_pct",
                "UI 접근성 피처가 전부 비어 있음 → macOS '손쉬운 사용' 권한 누락/무효화 상태입니다!",
            ))
        elif sel_pos == 0:
            anomalies.append(("WARN", "selected_text_char_len", "글자 드래그 선택 길이가 항상 0입니다."))
        titles_ok = sum(1 for r in wn_rows if (r.get("sanitized_title") or "").strip())
        if titles_ok < int(len(wn_rows) * 0.5):
            anomalies.append(("WARN", "sanitized_title", f"유효 창 제목 비율 낮음 ({titles_ok}/{len(wn_rows)}행)."))

    # 4) 시스템 텔레메트리 피처 점검
    if not tl_rows:
        anomalies.append(("FAIL", "4_system_telemetry (전체)", "시스템 텔레메트리 행이 0건입니다."))
    else:
        aud_on = sum(1 for r in tl_rows if _i(r.get("is_audio_output_active"), 0) == 1)
        vid_on = sum(1 for r in tl_rows if _i(r.get("gpu_video_decoder_active"), 0) == 1)
        if aud_on == 0:
            anomalies.append(("FAIL", "is_audio_output_active", "오디오 출력 감지가 항상 0입니다."))
        if vid_on == 0:
            anomalies.append((
                "FAIL",
                "gpu_video_decoder_active",
                f"비디오 디코더 감지가 항상 0입니다 (audio=1은 {aud_on}행). 구버전 앱 또는 OS 어서션 누락 의심.",
            ))
        clip_seqs = [_i(r.get("clipboard_change_seq"), 0) for r in tl_rows if (r.get("clipboard_change_seq") or "") != ""]
        clip_diff = sum(1 for idx in range(1, len(clip_seqs)) if clip_seqs[idx] != clip_seqs[idx - 1])
        if clip_diff == 0:
            anomalies.append(("WARN", "clipboard_change_seq", "클립보드 시퀀스 변화가 0회입니다."))
        cpu_pos = sum(1 for r in tl_rows if _f(r.get("sys_cpu_user_pct"), 0.0) > 0)
        if cpu_pos == 0:
            anomalies.append(("WARN", "sys_cpu_user_pct", "시스템 CPU 사용률이 항상 0입니다."))

    # 5) 전처리 127컬럼 이상치(NaN / Inf / 폭주) 점검
    bad_nan_cols: Counter[str] = Counter()
    spike_cols: Counter[str] = Counter()
    for r in seg_rows:
        for k, v in r.items():
            if v is None:
                continue
            sv = str(v).strip().lower()
            if sv in ("nan", "inf", "-inf", "none"):
                bad_nan_cols[k] += 1
            elif k.endswith("_per_min"):
                fv = _f(sv, 0.0)
                if fv > 50000.0 and "px" not in k and "bytes" not in k and "kb" not in k:
                    spike_cols[k] += 1
    if bad_nan_cols:
        anomalies.append(("FAIL", "전처리 NaN/Inf 컬럼", f"비정상 값 감지: {dict(bad_nan_cols.most_common(10))}"))
    if spike_cols:
        anomalies.append(("WARN", "전처리 _per_min 폭주", f"초고속 이상치 감지: {dict(spike_cols.most_common(5))}"))

    return anomalies


def _find_existing_ai_labeled_csv(session_dir: str, session_name: str) -> str:
    """세션 폴더 또는 data/3_전처리_완료, data/4_ai_라벨링_완료에서 기존 2차 AI 완료 CSV를 탐색합니다."""
    cand_direct = os.path.join(session_dir, "labeled_segments_final.csv")
    if os.path.isfile(cand_direct):
        return cand_direct
    for root_dir in (AI_LABELED_DIR, PREPROCESSED_DIR):
        if not os.path.isdir(root_dir):
            continue
        for cur, _, files in os.walk(root_dir):
            if os.path.basename(cur) == session_name and "labeled_segments_final.csv" in files:
                return os.path.join(cur, "labeled_segments_final.csv")
    return ""


def diagnose_full_7step_session(
    session_dir: str,
    ai_json_path: str = "",
    call_gemini_api: bool = False,
    gemini_model: str = "gemini-2.5-flash",
) -> dict[str, Any]:
    """19단계 심화 테스트(항목당 40초 · 약 14분 · 최대 22종) 전용 전수 진단 + 1차/2차 AI 라벨링 통합 분석."""
    base = diagnose_single_session_dir(session_dir)
    _, kb_rows = _read_csv_with_header(os.path.join(session_dir, "1_keyboard_events.csv"))
    _, ms_rows = _read_csv_with_header(os.path.join(session_dir, "2_mouse_events.csv"))
    _, wn_rows = _read_csv_with_header(os.path.join(session_dir, "3_window_context.csv"))
    _, tl_rows = _read_csv_with_header(os.path.join(session_dir, "4_system_telemetry.csv"))

    seg_rows = process_single_session(session_dir)
    anomalies = _audit_feature_anomalies(kb_rows, ms_rows, wn_rows, tl_rows, seg_rows)

    # 1차 규칙 + 2차 AI 라벨링 통합 실행
    ai_mode_desc = "미실행 (1차 규칙만 수행)"
    prompt_saved_path = ""
    stage1_rows: list[dict[str, str]] = []
    final_rows: list[dict[str, str]] = []
    ai_notes_map: dict[tuple[str, str], str] = {}
    stats: dict[str, Any] = {}

    ai_ran = False
    existing_ai_csv = "" if (ai_json_path or call_gemini_api) else _find_existing_ai_labeled_csv(session_dir, base["session_name"])
    if existing_ai_csv:
        _, existing_rows = _read_csv_with_header(existing_ai_csv)
        stage1_rows, _, _, _, _, stats = run_labeling_on_rows(seg_rows)
        final_rows = existing_rows
        ai_ran = True
        ai_mode_desc = f"기존 2차 AI 완료 CSV 자동 로드 ({existing_ai_csv})"
    else:
        stage1_rows, final_rows, _, prompt_md, ai_notes_map, stats = run_labeling_on_rows(
            seg_rows,
            ai_decisions_path=ai_json_path,
            call_gemini_api=call_gemini_api,
            gemini_model=gemini_model,
        )
        if ai_json_path and os.path.isfile(ai_json_path):
            ai_ran = True
            ai_mode_desc = f"지정 AI JSON 병합 완료 ({ai_json_path})"
        elif call_gemini_api:
            ai_ran = True
            ai_mode_desc = f"Gemini API 실시간 2차 판독 완료 (model={gemini_model})"
        elif prompt_md:
            tmp_prompt_dir = os.path.join(PREPROCESSED_DIR, "_정밀테스트_프롬프트")
            os.makedirs(tmp_prompt_dir, exist_ok=True)
            prompt_saved_path = os.path.join(tmp_prompt_dir, f"{base['session_name']}_ai_prompt.md")
            with open(prompt_saved_path, "w", encoding="utf-8") as pf:
                pf.write(prompt_md)
            ambig_n = stats.get("rule_ambiguous", 0)
            ai_mode_desc = f"2차 AI 미실행 (미확정 {ambig_n}행 프롬프트 생성됨)"

    # 19단계 심화 테스트 시나리오별 커버리지 체크 (항목당 40초)
    s1_classes = Counter(r.get("stage1_rule_class", "") for r in stage1_rows)
    s2_classes = Counter(r.get("activity_class", "") for r in final_rows)
    all_detected = set(s1_classes.keys()) | set(s2_classes.keys())

    bgm_sep_ok = any(
        _i(r.get("is_audio_output_active"), 0) == 1 and _i(r.get("gpu_video_decoder_active"), 0) == 0
        for r in tl_rows
    )
    save_key_ok = any(
        (r.get("key_token") or "").strip() in ("Primary_S", "Cmd_S")
        for r in kb_rows
        if r.get("event_type") == "key_down"
    )

    # 단계별 기대 클래스 매핑 (20종 공식 스키마: C6 통합, R2 대기, D7 삭제)
    step_specs: list[tuple[str, list[str], bool, str]] = [
        ("01. 작업준비 (40s)", ["R1"], False, "폴더·창 정리"),
        ("02. 인강시청+필기 (40s)", ["C7"], False, "강의 재생+필기"),
        ("03. BGM 틀기 (40s)", [], False, "audio=1 & video=0 분리"),
        ("04. 자료탐색·정독 (40s)", ["C6"], False, "검색·탭 이동·긴 글 정독+복사"),
        ("05. AI 요약요청·대기 (40s)", ["C4", "R2"], True, "AI 질의(C4)·처리 대기(R2)"),
        ("06. 메모장+고민/멍때림", ["C1", "C8", "D8"], False, "타이핑(C1)·30초고민(C8)·30초멍때림(D8)"),
        ("07. 카톡 나와의대화 (40s)", ["D1"], False, "메신저 3문장"),
        ("08. 쇼핑 하기 (40s)", ["D3"], False, "쇼핑몰 탐색"),
        ("09. SNS 구경 (40s)", ["D4"], False, "SNS 피드"),
        ("10. 웹툰 보기 (40s)", ["D5"], False, "웹툰 정주행"),
        ("11. 쇼츠 보기 (40s)", ["D2"], False, "쇼츠 주기 스크롤"),
        ("12. 일반영상 보기 (40s)", ["D6"], False, "일반 영상 연속 시청"),
        ("13. VSC md 읽기 (40s)", ["X4", "C6"], True, "VS Code .md 읽기"),
        ("14. VSC 영문코드 타이핑", ["X1"], False, "영문 코드 연속 타이핑"),
        ("15. 변수명수정+Cmd+S", ["X2"], False, "코드 수정+저장"),
        ("16. 터미널 cd 실행 (40s)", ["X3"], False, "터미널 명령 실행"),
        ("17. 파워포인트 도형클릭", ["C3"], False, "PPT 도형 조작"),
    ]
    step_checks: list[tuple[str, str, list[str], list[str]]] = []
    for title, expected, match_any, desc in step_specs:
        if title.startswith("03."):
            if bgm_sep_ok:
                step_checks.append(("PASS", title, ["BGM분리(A=1,V=0)"], []))
            else:
                step_checks.append(("FAIL", title, [], ["BGM분리(A=1,V=0)"]))
            continue
        hit = [c for c in expected if c in all_detected]
        miss = [c for c in expected if c not in all_detected]
        if title.startswith("16."):
            if save_key_ok:
                hit = hit + ["Cmd+S"]
            else:
                miss = miss + ["Cmd+S"]
        if match_any:
            status = "PASS" if hit else "FAIL"
            miss_out = [] if hit else miss
        else:
            status = "PASS" if not miss else ("WARN" if hit else "FAIL")
            miss_out = miss
        step_checks.append((status, title, hit, miss_out))

    # 세그먼트별 1차 vs 2차 비교 행 생성
    timeline_rows: list[dict[str, Any]] = []
    for idx, s1 in enumerate(stage1_rows):
        s2 = final_rows[idx] if idx < len(final_rows) else {}
        c1 = s1.get("stage1_rule_class", "")
        w1 = s1.get("stage1_rule_weight", "")
        c2 = s2.get("activity_class", c1)
        w2 = s2.get("sample_weight", w1)
        src = s2.get("label_source", "rule_only")
        changed = (c1 != c2) or (str(w1) != str(w2))
        timeline_rows.append({
            "idx": s1.get("segment_idx", str(idx)),
            "start": _f(s1.get("seg_start_sec"), 0.0),
            "end": _f(s1.get("seg_end_sec"), 0.0),
            "dur": _f(s1.get("segment_duration_sec"), 0.0),
            "grp": s1.get("app_group_tag", ""),
            "app": s1.get("app_name", ""),
            "dom": s1.get("teacher_url_domain", ""),
            "c1": c1,
            "w1": w1,
            "c2": c2,
            "w2": w2,
            "src": src,
            "changed": changed,
            "needs_ai": s1.get("stage1_needs_ai", "0") == "1",
            "ai_ran": ai_ran,
            "kpm": _f(s1.get("kpm"), 0.0),
            "aud": _i(s1.get("audio_output_on"), 0),
            "vid": _i(s1.get("video_decoder_on"), 0),
            "scrl": _f(s1.get("active_down_scroll_px_per_min"), 0.0),
        })

    base.update({
        "mode": "full",
        "anomalies": anomalies,
        "step_checks": step_checks,
        "s1_classes": dict(s1_classes),
        "s2_classes": dict(s2_classes),
        "all_detected_classes": sorted(all_detected),
        "missing_classes": [c for c in ACTIVITY_CLASSES_22 if c not in all_detected],
        "ai_mode_desc": ai_mode_desc,
        "prompt_saved_path": prompt_saved_path,
        "labeling_stats": stats,
        "timeline_rows": timeline_rows,
    })
    return base


def print_full_report(rep: dict[str, Any]) -> None:
    """--mode full 정밀 테스트 통합 터미널 리포트를 출력합니다."""
    icon_map = {"PASS": "✅ PASS", "WARN": "⚠️ WARN", "FAIL": "❌ FAIL"}
    print_report(rep)

    # 1. 피처 수집 누락·이상치 리포트
    anomalies = rep.get("anomalies", [])
    print("\n" + "=" * 92)
    print(f"🔍 [정밀 피처 이상 점검] 감지된 이상/누락 피처: {len(anomalies)}건")
    print("=" * 92)
    if not anomalies:
        print("🎉 모든 핵심 키보드·마우스·UI·오디오/비디오·전처리 피처에 누락이나 이상이 없습니다!")
    else:
        for st, feat, msg in anomalies:
            print(f"  {icon_map.get(st, st)} | {feat}")
            print(f"           ↳ {msg}")

    # 2. 19단계 심화 테스트 시나리오별 클래스 커버리지
    print("\n" + "=" * 92)
    det = rep.get("all_detected_classes", [])
    miss_all = rep.get("missing_classes", [])
    print(f"🎯 [19단계 심화 테스트 클래스 커버리지] 탐지: {len(det)}/22종")
    print("=" * 92)
    for st, title, hit, miss in rep.get("step_checks", []):
        print(f"  {icon_map.get(st, st)} | {title:<26} | 탐지={hit or '없음'} | 미탐지={miss or '없음'}")
    print(f"  • 미탐지 클래스({len(miss_all)}종): {', '.join(miss_all) if miss_all else '없음 (22종 전체 커버!)'}")

    # 3. 1차 규칙 라벨링 vs 2차 AI 라벨링 분포 비교
    s1_cls = rep.get("s1_classes", {})
    s2_cls = rep.get("s2_classes", {})
    print("\n" + "=" * 92)
    print(f"🤖 [1차 규칙 라벨링 vs 2차 AI 라벨링 결과] 상태: {rep.get('ai_mode_desc', '')}")
    print("=" * 92)
    all_c = sorted(set(s1_cls.keys()) | set(s2_cls.keys()))
    print(f"  {'클래스':<6} {'활동명':<22} {'1차 규칙(행)':>10} {'2차 최종(행)':>10} {'변화':>8}")
    print("  " + "-" * 64)
    for c in all_c:
        n1 = s1_cls.get(c, 0)
        n2 = s2_cls.get(c, 0)
        diff = n2 - n1
        diff_str = f"{diff:+d}" if diff != 0 else "-"
        kname = (CLASS_INFO_MAP.get(c, (c, c, ""))[1])[:20]
        print(f"  {c:<6} {kname:<22} {n1:>10} {n2:>10} {diff_str:>8}")

    # 4. 세그먼트별 상세 타임라인
    tl = rep.get("timeline_rows", [])
    print("\n" + "=" * 92)
    print(f"📜 [세그먼트별 1차 → 2차 라벨링 타임라인] (총 {len(tl)}행)")
    print("=" * 92)
    print(f"  {'#':>3} {'구간(초)':<11} {'창그룹(앱)':<20} {'1차(w)':<10} {'→ 2차(w)':<11} {'A/V':<4} {'KPM':>5} {'Scrl':>6} {'비고'}")
    print("  " + "-" * 88)
    for row in tl:
        span = f"{int(row['start']):>4}-{int(row['end']):<4}s"
        app_tag = f"{row['grp']}({row['app'][:9]})"
        c1_str = f"{row['c1']}({row['w1']})"
        c2_str = f"{row['c2']}({row['w2']})" if row.get("ai_ran") else "(미실행)"
        av = f"{row['aud']}/{row['vid']}"
        note = "🟣AI변경" if row["changed"] else ("🟡AI검토대상" if row["needs_ai"] else "🟢확정")
        if row["dom"]:
            note += f" {row['dom'][:18]}"
        print(
            f"  {str(row['idx']):>3} {span:<11} {app_tag:<20} {c1_str:<10} → {c2_str:<9} {av:<4} "
            f"{row['kpm']:>5.0f} {row['scrl']:>6.0f} {note}"
        )

    if rep.get("prompt_saved_path"):
        print("-" * 92)
        print(f"📝 2차 AI 미확정 프롬프트 저장됨: {rep['prompt_saved_path']}")
        print("   💡 바로 2차 AI까지 돌리려면: --mode full --call-gemini-api (GEMINI_API_KEY 설정 시)")
        print("      또는 위 프롬프트를 AI에 넣어 받은 JSON으로 --mode full --ai-json <json경로> 실행")
    print("=" * 92)


def main() -> None:
    parser = argparse.ArgumentParser(description="연결테스트 및 19단계 심화테스트 원시 CSV 자동 진단기")
    parser.add_argument("target", help="진단할 원시 세션 폴더, 상위 폴더, 또는 .zip / .zip.enc 파일 경로")
    parser.add_argument(
        "--mode",
        choices=("quick", "full"),
        default="quick",
        help="quick=기본 3단계 15항목 진단(기본값), full=19단계 심화 테스트(항목당 40초·22종·피처이상·1차/2차 라벨링 통합 출력)",
    )
    parser.add_argument("--ai-json", default="", help="(--mode full) 2차 AI 판독 JSON 파일 경로")
    parser.add_argument(
        "--call-gemini-api",
        action="store_true",
        help="(--mode full) GEMINI_API_KEY로 2차 AI 라벨링까지 터미널에서 즉시 실행",
    )
    parser.add_argument("--gemini-model", default="gemini-2.5-flash", help="(--call-gemini-api) 사용할 Gemini 모델명")
    args = parser.parse_args()

    target = os.path.abspath(args.target)
    if not os.path.exists(target):
        raise SystemExit(f"경로를 찾을 수 없습니다: {target}")

    with tempfile.TemporaryDirectory(prefix="verify_setup_") as tmp_dir:
        scan_root = target
        if os.path.isfile(target) and target.endswith(".zip.enc"):
            out_sdir = os.path.join(tmp_dir, "decrypted_session")
            decrypt_archive_to_raw_dir(
                target,
                output_raw_root=out_sdir,
                private_pem_path=DEFAULT_PRIVATE_PEM,
            )
            scan_root = tmp_dir
        elif os.path.isfile(target) and target.endswith(".zip"):
            with zipfile.ZipFile(target, "r") as zf:
                zf.extractall(tmp_dir)
            enc_files = [
                os.path.join(r, fn)
                for r, _, fns in os.walk(tmp_dir)
                for fn in fns
                if fn.endswith(".zip.enc")
            ]
            if enc_files:
                for idx, ep in enumerate(sorted(enc_files)):
                    decrypt_archive_to_raw_dir(
                        ep,
                        output_raw_root=os.path.join(tmp_dir, f"dec_{idx}"),
                        private_pem_path=DEFAULT_PRIVATE_PEM,
                    )
            scan_root = tmp_dir

        sdirs = _find_session_dirs(scan_root)
        if not sdirs:
            raise SystemExit(f"원시 4-CSV(1_keyboard_events.csv 등)가 포함된 세션 폴더를 찾지 못했습니다: {target}")

        for sd in sdirs:
            if args.mode == "full":
                rep = diagnose_full_7step_session(
                    sd,
                    ai_json_path=args.ai_json,
                    call_gemini_api=args.call_gemini_api,
                    gemini_model=args.gemini_model,
                )
                print_full_report(rep)
            else:
                rep = diagnose_single_session_dir(sd)
                print_report(rep)


if __name__ == "__main__":
    main()

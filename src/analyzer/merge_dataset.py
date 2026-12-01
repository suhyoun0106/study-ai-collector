#!/usr/bin/env python3
"""
원본 raw CSV 파일 중 짧은 테스트용 3개 파일을 제외한 본 실험 15개 세션을
하나의 통합 CSV(맥락/시간 메타데이터 + 핵심 물리 피처)로 결합하고,
session_notes.csv 역시 통합 행 범위(통합_시작_행 ~ 통합_종료_행) 및 세션_ID에 맞게
재구성하여 data/processed/ 아래에 저장합니다.
"""

import csv
import os

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
RAW_DIR = os.path.join(PROJECT_ROOT, "data", "raw")
PROCESSED_DIR = os.path.join(PROJECT_ROOT, "data", "processed")

RAW_NOTES_PATH = os.path.join(RAW_DIR, "session_notes.csv")
MERGED_DATA_FILENAME = "merged_15_sessions_14features.csv"
MERGED_NOTES_FILENAME = "merged_15_session_notes.csv"

MERGED_DATA_PATH = os.path.join(PROCESSED_DIR, MERGED_DATA_FILENAME)
MERGED_NOTES_PATH = os.path.join(PROCESSED_DIR, MERGED_NOTES_FILENAME)

# 제외할 짧은 테스트용 CSV 3개 (0.4분, 1.0분, 3.0분)
EXCLUDED_TEST_FILES = {
    "raw_20261123_185037_5분_테스트.csv",
    "raw_20261123_190408_tot_입력_확인_테스트.csv",
    "raw_20261123_191021_왔다갔다_테스트_tot_-_사파리.csv",
}

# 라벨링 시 맥락·시간·세션 매칭 정보를 잃지 않기 위한 메타데이터 컬럼
CONTEXT_META_COLS = [
    "전체_순번",
    "세션_ID",
    "세션내_순번",
    "사전_목적",
    "날짜",
    "시작_시간",
    "종료_시간",
    "세션_경과_분",
    "체류_시간(초)",
    "활성_앱(active_app)",
    "서비스_구분(YouTube/Netflix등)",
    "창_탭_제목(window_title)",
    "도메인(domain)",
    "사파리_URL",
]

# 핵심 키보드·마우스 물리 피처 14개 (체류_시간(초)과 함께 상위 분기 + 세부 분기 수행)
# Enter_횟수와 방향키_횟수는 의미 손실 방지를 위해 합치지 않고 각각 보존
CORE_14_HID_FEATURES = [
    "실제_활동_비율(%)",
    "최장_무입력_공백(초)",
    "타자속도(KPM)",
    "키_간격_Flight_표준편차(ms)",
    "오타수정_비율(%)",
    "Enter_횟수",
    "방향키_횟수",
    "단축키_조합(Cmd/Ctrl+키)",
    "순수_단발클릭_횟수",
    "클릭_유지시간_평균(ms)",
    "좌드래그_이동거리(px)",
    "휠_스크롤_이벤트",
    "궤적_직선성(Straightness)",
    "방향_급전환_흔들림(Jitter)",
]


def clean_single_line(text: str) -> str:
    """셀 내부 줄바꿈이 있어도 추가 정보 손실 없이 한 줄로 깔끔하게 결합합니다."""
    if not text:
        return ""
    lines = [line.strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    lines = [line for line in lines if line]
    return " / ".join(lines)


def load_and_fix_session_notes(notes_path: str) -> list[dict]:
    """
    raw/session_notes.csv를 읽어 짧은 테스트 3개를 제외하고,
    컬럼 밀림(10개 필드 행) 및 줄바꿈을 정보 손실 없이 보정합니다.
    """
    with open(notes_path, encoding="utf-8-sig", newline="") as f:
        raw_rows = list(csv.reader(f))

    header = raw_rows[0]
    cleaned_sessions = []

    for row in raw_rows[1:]:
        if not row:
            continue

        # 7번째 행(19:16:08 세션)처럼 메모 컬럼 1개가 누락되어 총 10개 필드로 밀린 경우 보정
        if len(row) == 10 and row[8].startswith("raw_") and row[8].endswith(".csv"):
            date_s, start_s, end_s, dur_m, row_cnt, topic, focus, distract, csv_fname, csv_fpath = row
            behavior_note = "미입력 (집중풀림_이탈_구간 메모 참조)"
        elif len(row) >= 11:
            date_s, start_s, end_s, dur_m, row_cnt, topic, focus, distract, behavior_note, csv_fname, csv_fpath = row[:11]
        else:
            raise ValueError(f"예상치 못한 session_notes 행 형식입니다 (열 개수 {len(row)}): {row}")

        csv_fname = os.path.basename(csv_fname.strip())
        if csv_fname in EXCLUDED_TEST_FILES:
            continue

        cleaned_sessions.append(
            {
                "날짜": date_s.strip(),
                "시작_시간": start_s.strip(),
                "종료_시간": end_s.strip(),
                "총_측정_시간(분)": dur_m.strip(),
                "기록된_구간_수": int(row_cnt.strip()),
                "사전_목적(1h_목적)": clean_single_line(topic),
                "체감_집중도": clean_single_line(focus),
                "집중풀림_이탈_구간": clean_single_line(distract),
                "작업내용_및_동작_특이사항": clean_single_line(behavior_note),
                "원본_CSV_파일명": csv_fname,
                "원본_CSV_경로": csv_fpath.strip(),
            }
        )

    return cleaned_sessions


def main() -> None:
    os.makedirs(PROCESSED_DIR, exist_ok=True)
    sessions = load_and_fix_session_notes(RAW_NOTES_PATH)

    merged_rows = []
    updated_notes = []
    global_seq = 1

    for idx, sess in enumerate(sessions, 1):
        session_id = f"S{idx:02d}"
        raw_csv_path = os.path.join(RAW_DIR, sess["원본_CSV_파일명"])
        if not os.path.exists(raw_csv_path):
            raise FileNotFoundError(f"원본 CSV 파일을 찾을 수 없습니다: {raw_csv_path}")

        with open(raw_csv_path, encoding="utf-8-sig", newline="") as fp:
            reader = csv.DictReader(fp)
            file_rows = list(reader)

        start_global_seq = global_seq
        cum_seconds = 0.0

        for r in file_rows:
            dur_sec = float(r["체류_시간(초)"])
            elapsed_min = round(cum_seconds / 60.0, 2)
            cum_seconds += dur_sec

            left_clicks = int(float(r["좌클릭_횟수"]))
            left_drags = int(float(r["좌클릭_드래그_완료횟수"]))
            pure_single_clicks = max(0, left_clicks - left_drags)

            out_row = {
                # 1) 세션·시간·맥락 메타데이터
                "전체_순번": global_seq,
                "세션_ID": session_id,
                "세션내_순번": int(r["순번"]),
                "사전_목적": sess["사전_목적(1h_목적)"],
                "날짜": r["날짜"],
                "시작_시간": r["시작_시간"],
                "종료_시간": r["종료_시간"],
                "세션_경과_분": f"{elapsed_min:.2f}",
                "체류_시간(초)": r["체류_시간(초)"],
                "활성_앱(active_app)": r["활성_앱(active_app)"],
                "서비스_구분(YouTube/Netflix등)": r["서비스_구분(YouTube/Netflix등)"],
                "창_탭_제목(window_title)": r["창_탭_제목(window_title)"],
                "도메인(domain)": r["도메인(domain)"],
                "사파리_URL": r["사파리_URL"],
                # 2) 핵심 물리 피처 14개
                "실제_활동_비율(%)": r["실제_활동_비율(%)"],
                "최장_무입력_공백(초)": r["최장_무입력_공백(초)"],
                "타자속도(KPM)": r["타자속도(KPM)"],
                "키_간격_Flight_표준편차(ms)": r["키_간격_Flight_표준편차(ms)"],
                "오타수정_비율(%)": r["오타수정_비율(%)"],
                "Enter_횟수": r["Enter_횟수"],
                "방향키_횟수": r["방향키_횟수"],
                "단축키_조합(Cmd/Ctrl+키)": r["단축키_조합(Cmd/Ctrl+키)"],
                "순수_단발클릭_횟수": pure_single_clicks,
                "클릭_유지시간_평균(ms)": r["클릭_유지시간_평균(ms)"],
                "좌드래그_이동거리(px)": r["좌드래그_이동거리(px)"],
                "휠_스크롤_이벤트": r["휠_스크롤_이벤트"],
                "궤적_직선성(Straightness)": r["궤적_직선성(Straightness)"],
                "방향_급전환_흔들림(Jitter)": r["방향_급전환_흔들림(Jitter)"],
            }
            merged_rows.append(out_row)
            global_seq += 1

        end_global_seq = global_seq - 1
        actual_row_cnt = len(file_rows)
        actual_min = round(cum_seconds / 60.0, 1)

        updated_notes.append(
            {
                "세션_ID": session_id,
                "통합_시작_행": start_global_seq,
                "통합_종료_행": end_global_seq,
                "총_구간_수(행)": actual_row_cnt,
                "날짜": sess["날짜"],
                "시작_시간": sess["시작_시간"],
                "종료_시간": sess["종료_시간"],
                "총_측정_시간(분)": f"{actual_min:.1f}",
                "사전_목적(1h_목적)": sess["사전_목적(1h_목적)"],
                "체감_집중도": sess["체감_집중도"],
                "집중풀림_이탈_구간": sess["집중풀림_이탈_구간"],
                "작업내용_및_동작_특이사항": sess["작업내용_및_동작_특이사항"],
                "원본_CSV_파일명": sess["원본_CSV_파일명"],
                "통합_CSV_파일명": MERGED_DATA_FILENAME,
                "통합_CSV_경로": MERGED_DATA_PATH,
            }
        )

    # 1) 통합 데이터 CSV 저장 (UTF-8 with BOM으로 Excel/Numbers 한글 호환 보장)
    all_data_cols = CONTEXT_META_COLS + CORE_14_HID_FEATURES
    with open(MERGED_DATA_PATH, "w", encoding="utf-8-sig", newline="") as f_out:
        writer = csv.DictWriter(f_out, fieldnames=all_data_cols)
        writer.writeheader()
        writer.writerows(merged_rows)

    # 2) 통합 세션 회고 노트 CSV 저장
    notes_cols = [
        "세션_ID",
        "통합_시작_행",
        "통합_종료_행",
        "총_구간_수(행)",
        "날짜",
        "시작_시간",
        "종료_시간",
        "총_측정_시간(분)",
        "사전_목적(1h_목적)",
        "체감_집중도",
        "집중풀림_이탈_구간",
        "작업내용_및_동작_특이사항",
        "원본_CSV_파일명",
        "통합_CSV_파일명",
        "통합_CSV_경로",
    ]
    with open(MERGED_NOTES_PATH, "w", encoding="utf-8-sig", newline="") as f_notes:
        writer = csv.DictWriter(f_notes, fieldnames=notes_cols)
        writer.writeheader()
        writer.writerows(updated_notes)

    print(f"[완료] 통합 세션 수: {len(updated_notes)}개")
    print(f"[완료] 통합 데이터 행 수: {len(merged_rows)}행, 컬럼 수: {len(all_data_cols)}개")
    print(f"  - 통합 데이터 파일: {MERGED_DATA_PATH}")
    print(f"  - 통합 세션 노트  : {MERGED_NOTES_PATH}")


if __name__ == "__main__":
    main()

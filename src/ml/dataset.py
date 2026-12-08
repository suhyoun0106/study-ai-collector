"""
통합 CSV 로더, V1 클래스 필터링 및 데이터 누수(Leakage) 차단 전처리 모듈 (dataset.py)

핵심 원칙:
  1) `sample_weight <= 0.0` 행(장기 오프라인 게이트·기억안남 자리표시자)은 학습·검증에서 모두 제거합니다.
  2) `V1_EXCLUDE_CLASSES`(`X1`, `X2`, `X3`, `C3`)는 원본 CSV를 수정하지 않고 메모리에서만 제외합니다.
  3) `teacher_*`, `stage1_*`, `session_id`, `app_id`, `app_name`, `activity_class`, `sample_weight` 등
     금지 컬럼이 단 1개라도 피처 목록에 포함되면 즉시 `AssertionError`를 발생시킵니다.
  4) 수치형 피처의 `NaN`(`audio_output_on`, `prev60_*`, `next60_*` 등)은 절대 0으로 채우지 않고 그대로 보존합니다.
  5) 범주형 피처 `app_group_tag`만 결측/미등록 값을 `"UNKNOWN"`으로 통일한 뒤 고정 정수 카테고리 코드로 변환합니다.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from typing import Any

import numpy as np
import pandas as pd

from ml.config import (
    ACTIVITY_CLASSES_22,
    APP_GROUP_TAGS,
    CATEGORICAL_FEATURES,
    FEAT_CAT8_FUTURE_CONTEXT,
    FORBIDDEN_EXACT_COLUMNS,
    FORBIDDEN_PREFIXES,
    TrainConfig,
    get_class_ko_name,
)


@dataclass
class PreparedDataset:
    """학습 및 교차검증에 바로 투입 가능한 정제 데이터셋 컨테이너."""

    X: pd.DataFrame                   # (N, F) 피처 행렬 — 수치형 float32(NaN 보존) + 범주형 int32
    y: np.ndarray                     # (N,) 0..K-1 정수 인코딩 타겟
    sample_weights: np.ndarray        # (N,) CSV 원본 sample_weight (1.0 또는 0.2)
    session_ids: np.ndarray           # (N,) StratifiedGroupKFold 그룹 키
    meta_df: pd.DataFrame             # (N, meta_cols) 추론·오답 분석용 식별자 사본
    feature_names: list[str]          # 길이 F (Final=105, Live=86)
    categorical_features: list[str]   # ["app_group_tag"]
    categorical_indices: list[int]    # [1]
    class_names: list[str]            # 길이 K (공식 ACTIVITY_CLASSES_22 순서 유지)
    label_to_idx: dict[str, int]
    idx_to_label: dict[int, str]
    app_group_vocab: list[str]        # 고정 APP_GROUP_TAGS 순서
    filter_summary: dict[str, Any]    # 필터링 전후 행 수 통계


def verify_zero_leakage(feature_names: list[str] | tuple[str, ...], model_mode: str) -> None:
    """피처 리스트에 누수·식별자·타겟 컬럼이 섞이지 않았는지 강제 검증합니다."""
    leaked: list[str] = []
    for col in feature_names:
        if col in FORBIDDEN_EXACT_COLUMNS:
            leaked.append(f"{col} (금지 식별자/타겟)")
        elif any(col.startswith(pfx) for pfx in FORBIDDEN_PREFIXES):
            leaked.append(f"{col} (금지 접두사 teacher_/stage1_)")
        elif model_mode == "live" and col in FEAT_CAT8_FUTURE_CONTEXT:
            leaked.append(f"{col} (Live 모드에서 미래 참조 금지)")

    if leaked:
        raise AssertionError(
            f"[치명적 데이터 누수 감지] 학습 피처에 금지 컬럼이 포함되었습니다: {leaked}"
        )


def encode_feature_dataframe(
    raw_df: pd.DataFrame,
    feature_names: list[str] | tuple[str, ...],
    app_group_vocab: list[str] | tuple[str, ...] = APP_GROUP_TAGS,
) -> tuple[pd.DataFrame, list[str], list[int]]:
    """
    원본 DataFrame에서 지정된 피처만 안전하게 추출하고,
    수치형 결측치(NaN)는 그대로 보존하며 `app_group_tag`만 고정 정수 코드로 인코딩합니다.
    """
    missing_cols = [c for c in feature_names if c not in raw_df.columns]
    if missing_cols:
        raise KeyError(
            f"입력 CSV에 필수 피처 컬럼({len(missing_cols)}개)이 없습니다: {missing_cols[:10]}"
        )

    vocab_list = list(app_group_vocab)
    if "UNKNOWN" not in vocab_list:
        vocab_list.append("UNKNOWN")
    unknown_code = vocab_list.index("UNKNOWN")
    tag_to_code = {tag: idx for idx, tag in enumerate(vocab_list)}

    out_cols: dict[str, pd.Series] = {}
    cat_cols: list[str] = []
    cat_indices: list[int] = []

    for idx, col in enumerate(feature_names):
        if col in CATEGORICAL_FEATURES:
            s_str = (
                raw_df[col]
                .fillna("UNKNOWN")
                .astype(str)
                .str.strip()
                .str.upper()
                .replace({"": "UNKNOWN", "NAN": "UNKNOWN", "NONE": "UNKNOWN"})
            )
            codes = s_str.map(lambda v: tag_to_code.get(v, unknown_code)).astype(np.int32)
            out_cols[col] = codes
            cat_cols.append(col)
            cat_indices.append(idx)
        else:
            # 절대 .fillna(0) 호출 금지! 빈칸·결측치는 np.nan으로 보존하여 트리 분기가 학습하도록 유지
            out_cols[col] = pd.to_numeric(raw_df[col], errors="coerce").astype(np.float32)

    X = pd.DataFrame(out_cols, index=raw_df.index)
    return X, cat_cols, cat_indices


def apply_app_group_dropout(
    X_train: pd.DataFrame,
    dropout_rate: float,
    app_group_vocab: list[str] | tuple[str, ...],
    rng: np.random.Generator,
) -> pd.DataFrame:
    """
    학습 Fold 내부 전용: 일정 비율(예: 5~10%)의 `app_group_tag`를 `"UNKNOWN"`으로 마스킹하여
    모델이 창 태그에만 의존하지 않고 순수 키보드·마우스·문맥 물리 피처 자립도를 높이도록 유도합니다.
    """
    if dropout_rate <= 0.0 or "app_group_tag" not in X_train.columns:
        return X_train

    X_aug = X_train.copy()
    unknown_code = list(app_group_vocab).index("UNKNOWN")
    mask = rng.random(len(X_aug)) < dropout_rate
    X_aug.loc[mask, "app_group_tag"] = np.int32(unknown_code)
    return X_aug


def load_training_dataset(
    cfg: TrainConfig,
    include_participant_roles: list[str] | None = None,
) -> PreparedDataset:
    """
    `TrainConfig` 기준으로 통합 CSV를 읽고 필터링·누수검증·인코딩을 수행합니다.

    Args:
        cfg: 학습 설정 객체 (`model_mode="final"` 기본)
        include_participant_roles: 향후 타 직업군 확장 시 `teacher_profile_json`의 `q1_role` 부분일치 필터 훅
    """
    if not os.path.exists(cfg.csv_path):
        raise FileNotFoundError(f"학습용 통합 CSV를 찾을 수 없습니다: {cfg.csv_path}")

    feature_names = list(cfg.feature_names)
    verify_zero_leakage(feature_names, cfg.model_mode)

    df = pd.read_csv(cfg.csv_path, encoding="utf-8-sig", low_memory=False)
    total_raw_rows = len(df)

    for req_col in ("session_id", "activity_class", "sample_weight"):
        if req_col not in df.columns:
            raise KeyError(f"통합 CSV에 필수 기준 컬럼 {req_col!r}이 없습니다.")

    # 1) 향후 다직군 확장용 참여자 직군 필터 (선택)
    role_filtered_out = 0
    if include_participant_roles and "teacher_profile_json" in df.columns:
        def _match_role(raw_json: Any) -> bool:
            if not isinstance(raw_json, str) or not raw_json.strip():
                return True
            try:
                role_str = str(json.loads(raw_json).get("q1_role", ""))
                return any(r in role_str for r in include_participant_roles)
            except Exception:
                return True

        role_mask = df["teacher_profile_json"].map(_match_role)
        role_filtered_out = int((~role_mask).sum())
        df = df[role_mask].copy()

    # 2) sample_weight <= 0.0 제외 (장기 자리이탈 게이트 / 사후설문 기억안남 자리표시자)
    weights_num = pd.to_numeric(df["sample_weight"], errors="coerce").fillna(0.0)
    zero_weight_mask = weights_num <= 0.0
    dropped_zero_weight = int(zero_weight_mask.sum())
    df = df[~zero_weight_mask].copy()
    weights_num = weights_num[~zero_weight_mask]

    # 3) 버전 1 제외 클래스 필터링 (원본 CSV 불변, 메모리에서만 제외; 구 코드 C5/C9/D7 방어적 정규화)
    _legacy_remap = {"C5": "C6", "C9": "R2", "D7": "R1"}
    df["activity_class"] = (
        df["activity_class"]
        .astype(str)
        .str.strip()
        .str.upper()
        .map(lambda c: _legacy_remap.get(c, c))
    )
    exclude_set = {c.strip().upper() for c in cfg.exclude_classes if c.strip()}
    excl_mask = df["activity_class"].isin(exclude_set)
    dropped_excluded_classes = int(excl_mask.sum())
    excluded_breakdown = df.loc[excl_mask, "activity_class"].value_counts().to_dict()

    df = df[~excl_mask].reset_index(drop=True)
    sample_weights = pd.to_numeric(df["sample_weight"], errors="coerce").fillna(1.0).to_numpy(dtype=np.float32)

    if len(df) == 0:
        raise ValueError("필터링 후 남은 학습 데이터가 0행입니다. 제외 클래스 설정을 확인하세요.")

    # 4) 공식 ACTIVITY_CLASSES_22 순서를 보존하여 활성 클래스 인덱스(0..K-1) 생성
    present_set = set(df["activity_class"].unique())
    ordered_classes = [c for c in ACTIVITY_CLASSES_22 if c in present_set]
    for extra_c in sorted(present_set - set(ordered_classes)):
        ordered_classes.append(extra_c)

    label_to_idx = {c: i for i, c in enumerate(ordered_classes)}
    idx_to_label = {i: c for i, c in enumerate(ordered_classes)}
    y = df["activity_class"].map(label_to_idx).to_numpy(dtype=np.int32)
    session_ids = df["session_id"].astype(str).to_numpy()

    # 5) 피처 인코딩 (NaN 보존 + app_group_tag 정수화)
    X, cat_cols, cat_indices = encode_feature_dataframe(
        df, feature_names=feature_names, app_group_vocab=APP_GROUP_TAGS
    )
    verify_zero_leakage(list(X.columns), cfg.model_mode)

    # 추론/오답노트 추적용 최소 메타 사본
    keep_meta_cols = [
        c for c in (
            "session_id", "segment_idx", "seg_start_sec", "seg_end_sec",
            "app_name", "app_group_tag", "activity_class", "sample_weight", "uncertain_reason",
        )
        if c in df.columns
    ]
    meta_df = df[keep_meta_cols].copy()

    # 클래스별 행 수 및 세션 수 점검
    per_class_stats: list[dict[str, Any]] = []
    for cls_code in ordered_classes:
        sub = df[df["activity_class"] == cls_code]
        per_class_stats.append({
            "class": cls_code,
            "class_ko": get_class_ko_name(cls_code),
            "rows": int(len(sub)),
            "sessions": int(sub["session_id"].nunique()),
            "pct": round(100.0 * len(sub) / len(df), 2),
        })

    nan_audio_cnt = int(X["audio_output_on"].isna().sum()) if "audio_output_on" in X.columns else 0

    filter_summary = {
        "csv_path": cfg.csv_path,
        "model_mode": cfg.model_mode,
        "total_raw_rows": total_raw_rows,
        "dropped_role_rows": role_filtered_out,
        "dropped_zero_weight_rows": dropped_zero_weight,
        "dropped_excluded_class_rows": dropped_excluded_classes,
        "excluded_class_breakdown": {k: int(v) for k, v in excluded_breakdown.items()},
        "active_rows": int(len(df)),
        "active_sessions": int(df["session_id"].nunique()),
        "num_features": len(feature_names),
        "num_active_classes": len(ordered_classes),
        "preserved_audio_nan_rows": nan_audio_cnt,
        "per_class_stats": per_class_stats,
    }

    return PreparedDataset(
        X=X,
        y=y,
        sample_weights=sample_weights,
        session_ids=session_ids,
        meta_df=meta_df,
        feature_names=feature_names,
        categorical_features=cat_cols,
        categorical_indices=cat_indices,
        class_names=ordered_classes,
        label_to_idx=label_to_idx,
        idx_to_label=idx_to_label,
        app_group_vocab=list(APP_GROUP_TAGS),
        filter_summary=filter_summary,
    )

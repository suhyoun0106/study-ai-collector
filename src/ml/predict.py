#!/usr/bin/env python3
"""
================================================================================
🔮 Focus Analysis API — 저장된 5-Fold 앙상블 추론기 (predict.py)
================================================================================

역할:
  `train_ensemble.py`가 생성한 `models/v1_final/` (또는 `models/v1_live/`) 아티팩트를 읽어
  전처리된 세그먼트 CSV(예: `preprocessed_segments_final.csv`)의 활동 클래스와
  `docs/04_집중도_분석.md` 채점기가 바로 사용할 수 있는 `Top-3 확률` 및 `대분류 확률 합`을 산출합니다.

추론 순서:
  1) `meta_bundle.json`의 정확한 피처 순서(Final 105개 / Live 86개) 및 `app_group_vocab` 로드
  2) 누수/식별자 컬럼 자동 무시, 수치형 `NaN` 원본 보존
  3) 각 모델별 5개 Fold 모델 예측 확률 평균 -> 다중 모델 가중 블렌딩 -> 후처리 계수 `m_c` 적용 및 재정규화
  4) `pred_activity_class`, `top1..3_class/prob`, `prob_study/prep/distract`, 22종 전체 확률 컬럼 출력

실행 예시:
  python3 src/ml/predict.py \
    --model-dir models/v1_final \
    --input "data/3_전처리_완료/컴퓨터·SW·AI_[한수현]/<세션폴더>/preprocessed_segments_final.csv" \
    --output "pred_result_final.csv"
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

import numpy as np
import pandas as pd

ML_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.abspath(os.path.join(ML_DIR, ".."))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from ml.config import (
    ACTIVITY_CLASSES_22,
    DISTRACT_CLASSES,
    PREP_CLASSES,
    STUDY_CLASSES,
    get_class_ko_name,
    get_default_output_dir,
)
from ml.dataset import encode_feature_dataframe, verify_zero_leakage
from ml.imbalance import apply_class_multipliers, apply_temporal_smoothing, blend_probabilities
from ml.models import get_model_file_path, predict_single_saved_model


class EnsemblePredictor:
    """저장된 버전 1 앙상블 번들을 로드하여 DataFrame 또는 CSV를 추론하는 클래스."""

    def __init__(self, model_dir: str) -> None:
        self.model_dir = os.path.abspath(model_dir)
        bundle_path = os.path.join(self.model_dir, "meta_bundle.json")

        # 상위 폴더(예: models/v1_final)가 전달된 경우, 내부의 가장 최신 시간대 실행 폴더를 자동 선택
        if not os.path.exists(bundle_path) and os.path.isdir(self.model_dir):
            cand_dirs = sorted(
                (
                    os.path.join(self.model_dir, d)
                    for d in os.listdir(self.model_dir)
                    if os.path.isfile(os.path.join(self.model_dir, d, "meta_bundle.json"))
                ),
                reverse=True,
            )
            if cand_dirs:
                self.model_dir = cand_dirs[0]
                bundle_path = os.path.join(self.model_dir, "meta_bundle.json")

        if not os.path.exists(bundle_path):
            raise FileNotFoundError(
                f"모델 메타 번들 파일이 없습니다: {bundle_path}\n"
                f"먼저 `python3 src/ml/train_ensemble.py --mode final`을 실행해 모델을 학습시켜 주세요."
            )

        with open(bundle_path, "r", encoding="utf-8") as f:
            self.bundle: dict[str, Any] = json.load(f)

        self.model_mode: str = self.bundle["model_mode"]
        self.active_models: list[str] = list(self.bundle["active_models"])
        self.n_splits: int = int(self.bundle["n_splits"])
        self.feature_names: list[str] = list(self.bundle["feature_names"])
        self.categorical_features: list[str] = list(self.bundle["categorical_features"])
        self.app_group_vocab: list[str] = list(self.bundle["app_group_vocab"])
        self.class_names: list[str] = list(self.bundle["class_names"])
        self.ensemble_weights: dict[str, float] = dict(self.bundle["ensemble_weights"])
        self.temporal_smoothing_weight: float = float(
            self.bundle.get("temporal_smoothing_weight", 0.0) or 0.0
        )
        self.class_multipliers = np.asarray(
            self.bundle["class_multipliers_list"], dtype=np.float64
        )

        verify_zero_leakage(self.feature_names, self.model_mode)

        # 모든 Fold 모델 파일 존재 여부 사전 확인
        self.model_paths: dict[str, list[str]] = {}
        for m_name in self.active_models:
            paths: list[str] = []
            for fold_idx in range(self.n_splits):
                p = get_model_file_path(self.model_dir, m_name, fold_idx)
                if not os.path.exists(p):
                    raise FileNotFoundError(f"Fold 모델 파일이 누락되었습니다: {p}")
                paths.append(p)
            self.model_paths[m_name] = paths

    def predict_proba(self, raw_df: pd.DataFrame) -> np.ndarray:
        """입력 DataFrame에 대해 후처리 보정까지 완료된 (N, K) 활성 클래스 확률 행렬을 반환합니다."""
        X, _, _ = encode_feature_dataframe(
            raw_df,
            feature_names=self.feature_names,
            app_group_vocab=self.app_group_vocab,
        )

        probs_by_model: dict[str, np.ndarray] = {}
        for m_name, fold_paths in self.model_paths.items():
            fold_sum = np.zeros((len(X), len(self.class_names)), dtype=np.float64)
            for p in fold_paths:
                fold_sum += predict_single_saved_model(
                    model_name=m_name,
                    model_path=p,
                    X=X,
                    categorical_features=self.categorical_features,
                )
            probs_by_model[m_name] = fold_sum / float(len(fold_paths))

        blended = blend_probabilities(probs_by_model, self.ensemble_weights)
        if (
            self.temporal_smoothing_weight > 0.0
            and "session_id" in raw_df.columns
            and "segment_idx" in raw_df.columns
        ):
            sids = raw_df["session_id"].astype(str).to_numpy()
            segs = pd.to_numeric(raw_df["segment_idx"], errors="coerce").fillna(0).to_numpy(dtype=np.int64)
            apps = (
                raw_df["app_group_tag"].fillna("UNKNOWN").astype(str).to_numpy()
                if "app_group_tag" in raw_df.columns
                else None
            )
            blended = apply_temporal_smoothing(
                blended,
                session_ids=sids,
                segment_indices=segs,
                app_group_tags=apps,
                neighbor_weight=self.temporal_smoothing_weight,
                mode=self.model_mode,
            )
        calibrated = apply_class_multipliers(blended, self.class_multipliers)
        return calibrated

    def predict_dataframe(
        self,
        raw_df: pd.DataFrame,
        include_all_22_probs: bool = True,
    ) -> pd.DataFrame:
        """
        원본 세그먼트 식별자 + Top-3 예측 클래스/확률 + 대분류 확률 합(Study/Prep/Distract) DataFrame 생성.
        `gate_long_offline_idle == 1` 행은 예외 게이트 규칙에 따라 `D8`(장기 자리이탈)로 안전 표시합니다.
        """
        probs = self.predict_proba(raw_df)
        n_rows, n_cls = probs.shape
        top_k = min(3, n_cls)
        top_order = np.argsort(probs, axis=1)[:, ::-1]

        pred_idx = top_order[:, 0]
        pred_codes = [self.class_names[int(i)] for i in pred_idx]

        # 대분류별 확률 합계 산출 (docs/04_집중도_분석.md §2-2 연동)
        study_mask = np.array([c in STUDY_CLASSES for c in self.class_names], dtype=bool)
        prep_mask = np.array([c in PREP_CLASSES for c in self.class_names], dtype=bool)
        dist_mask = np.array([c in DISTRACT_CLASSES for c in self.class_names], dtype=bool)

        keep_id_cols = [
            c for c in (
                "session_id", "segment_idx", "seg_start_sec", "seg_end_sec",
                "segment_duration_sec", "app_name", "app_group_tag", "gate_long_offline_idle",
                "activity_class",
            )
            if c in raw_df.columns
        ]
        out_df = raw_df[keep_id_cols].copy()

        out_df["pred_activity_class"] = pred_codes
        out_df["pred_class_ko"] = [get_class_ko_name(c) for c in pred_codes]
        out_df["pred_confidence"] = np.round(probs[np.arange(n_rows), pred_idx], 4)

        for r in range(top_k):
            r_idx = top_order[:, r]
            out_df[f"top{r + 1}_class"] = [self.class_names[int(i)] for i in r_idx]
            out_df[f"top{r + 1}_prob"] = np.round(probs[np.arange(n_rows), r_idx], 4)

        out_df["prob_study"] = np.round(probs[:, study_mask].sum(axis=1), 4)
        out_df["prob_prep"] = np.round(probs[:, prep_mask].sum(axis=1), 4)
        out_df["prob_distract"] = np.round(probs[:, dist_mask].sum(axis=1), 4)

        # 5분 이상 장기 오프라인 게이트 발동 행 표시
        if "gate_long_offline_idle" in raw_df.columns:
            gate_on = pd.to_numeric(raw_df["gate_long_offline_idle"], errors="coerce").fillna(0) >= 1
            if gate_on.any():
                out_df.loc[gate_on, "pred_activity_class"] = "D8"
                out_df.loc[gate_on, "pred_class_ko"] = get_class_ko_name("D8")

        if include_all_22_probs:
            active_idx_map = {c: i for i, c in enumerate(self.class_names)}
            for cls_code in ACTIVITY_CLASSES_22:
                if cls_code in active_idx_map:
                    out_df[f"prob_{cls_code}"] = np.round(probs[:, active_idx_map[cls_code]], 4)
                else:
                    # V1 제외 클래스(X1, X2, X3, C3 등)는 0.0으로 고정해 22종 스키마 호환성 유지
                    out_df[f"prob_{cls_code}"] = 0.0

        return out_df


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Focus Analysis API — 버전 1 앙상블 추론기")
    parser.add_argument(
        "--model-dir",
        type=str,
        default=get_default_output_dir("final"),
        help="학습된 앙상블 아티팩트 폴더 경로 (기본: models/v1_final)",
    )
    parser.add_argument(
        "--input",
        type=str,
        required=True,
        help="추론할 세그먼트 CSV 경로 (preprocessed_segments_final.csv 등)",
    )
    parser.add_argument(
        "--output",
        type=str,
        default="",
        help="추론 결과 저장 CSV 경로 (미지정 시 입력 파일명 옆에 _pred.csv 생성)",
    )
    parser.add_argument(
        "--no-full-probs",
        action="store_true",
        help="22종 개별 확률 컬럼(prob_C1..prob_D8) 출력을 생략하고 Top-3만 저장합니다.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    predictor = EnsemblePredictor(args.model_dir)
    in_df = pd.read_csv(args.input, encoding="utf-8-sig", low_memory=False)
    pred_df = predictor.predict_dataframe(in_df, include_all_22_probs=not args.no_full_probs)

    out_path = args.output
    if not out_path:
        base, _ = os.path.splitext(args.input)
        out_path = f"{base}_pred_{predictor.model_mode}.csv"

    pred_df.to_csv(out_path, index=False, encoding="utf-8-sig")
    print(f"✅ 추론 완료 ({len(pred_df):,}행, 모드={predictor.model_mode.upper()}) -> {out_path}")
    top_counts = pred_df["pred_activity_class"].value_counts().to_dict()
    print(f"   예측 분포 요약: {top_counts}")


if __name__ == "__main__":
    main()

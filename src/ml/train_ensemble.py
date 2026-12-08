#!/usr/bin/env python3
"""
================================================================================
🚀 Focus Analysis API — 버전 1 앙상블 학습 실행기 (train_ensemble.py)
================================================================================

기본 동작 (`Final` 버전 + `LightGBM` 5-Fold 부스팅 앙상블):
  python3 src/ml/train_ensemble.py

주요 실행 옵션:
  # 1) Final 모드 LightGBM 5-Fold 앙상블 (기본값, 105개 피처 -> models/v1_final/)
  python3 src/ml/train_ensemble.py --mode final --models lgbm

  # 2) 추가 설치 없이 LightGBM 이종 앙상블 (표준 Leaf-wise + Extra-Trees 총 10개 부스터 결합)
  python3 src/ml/train_ensemble.py --mode final --models lgbm,lgbm_et

  # 3) 3대 부스팅 풀 앙상블 (xgboost, catboost 설치 시)
  python3 src/ml/train_ensemble.py --mode final --models lgbm,xgb,cat

  # 4) 실시간 Live 모드 (86개 피처 -> models/v1_live/)
  python3 src/ml/train_ensemble.py --mode live --models lgbm
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
import shutil
import sys
import time
from typing import Any

import numpy as np
import pandas as pd

ML_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.abspath(os.path.join(ML_DIR, ".."))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from ml.config import (
    DEFAULT_ACTIVE_MODELS,
    DEFAULT_ENSEMBLE_WEIGHTS,
    DEFAULT_MODEL_MODE,
    ENABLE_TEMPORAL_SMOOTHING,
    IMBALANCE_ALPHA,
    IS_EXPERIMENT_WORKSPACE,
    MAX_BLOCK_SEGMENTS,
    MIN_SPLIT_SESSION_SEGMENTS,
    N_SPLITS,
    PURGE_GAP_SEGMENTS,
    RANDOM_SEED,
    V1_EXCLUDE_CLASSES,
    TrainConfig,
)
from ml.dataset import apply_app_group_dropout, load_training_dataset
from ml.evaluate import (
    build_feature_importance_df,
    build_per_class_report,
    compute_overall_metrics,
    save_confusion_matrix_png,
    save_interactive_html_report,
)
from ml.imbalance import (
    apply_class_multipliers,
    apply_temporal_smoothing,
    blend_probabilities,
    compute_fold_sample_weights,
    optimize_class_multipliers,
    optimize_ensemble_weights,
    select_temporal_smoothing_weight,
)
from ml.models import (
    SUPPORTED_MODEL_NAMES,
    check_required_model_packages,
    train_single_fold_model,
)


def _get_model_params(cfg: TrainConfig, model_name: str) -> dict[str, Any]:
    if model_name == "lgbm":
        return cfg.lgbm_params
    if model_name == "lgbm_et":
        return cfg.lgbm_et_params
    if model_name == "xgb":
        return cfg.xgb_params
    if model_name == "cat":
        return cfg.cat_params
    raise ValueError(f"지원하지 않는 모델: {model_name!r}")


def build_session_time_blocks(
    session_ids: np.ndarray,
    segment_indices: np.ndarray,
    max_block_segments: int = MAX_BLOCK_SEGMENTS,
    min_split_segments: int = MIN_SPLIT_SESSION_SEGMENTS,
) -> np.ndarray:
    """30분 이상 긴 세션만 최대 20분(40세그먼트) 이하의 균등 블록으로 분할합니다."""
    block_ids = np.empty(len(session_ids), dtype=object)
    for s in np.unique(session_ids):
        rows = np.flatnonzero(session_ids == s)
        order = np.argsort(segment_indices[rows], kind="mergesort")
        ordered_rows = rows[order]
        n = len(ordered_rows)
        if n < min_split_segments:
            block_ids[ordered_rows] = f"{s}__b0"
        else:
            n_blocks = max(2, int(np.ceil(n / float(max_block_segments))))
            chunks = np.array_split(ordered_rows, n_blocks)
            for b_idx, ch in enumerate(chunks):
                block_ids[ch] = f"{s}__b{b_idx}"
    return block_ids


def apply_boundary_purge(
    tr_idx: np.ndarray,
    va_idx: np.ndarray,
    session_ids: np.ndarray,
    segment_indices: np.ndarray,
    purge_gap_segments: int = PURGE_GAP_SEGMENTS,
) -> tuple[np.ndarray, int]:
    """같은 세션 내 Val 블록과 인접한 Train 경계(±purge_gap_segments) 행을 Train에서 제거합니다."""
    if purge_gap_segments <= 0:
        return tr_idx, 0

    va_sess_segs: dict[str, np.ndarray] = {}
    for s in np.unique(session_ids[va_idx]):
        va_sess_segs[s] = segment_indices[va_idx[session_ids[va_idx] == s]]

    keep_mask = np.ones(len(tr_idx), dtype=bool)
    for i, row_i in enumerate(tr_idx):
        s = session_ids[row_i]
        if s in va_sess_segs:
            seg = segment_indices[row_i]
            if np.any(np.abs(va_sess_segs[s] - seg) <= purge_gap_segments):
                keep_mask[i] = False

    purged_tr = tr_idx[keep_mask]
    n_purged = int(len(tr_idx) - len(purged_tr))
    return purged_tr, n_purged


def build_balanced_group_splits(
    y: np.ndarray,
    session_ids: np.ndarray,
    num_classes: int,
    n_splits: int = 5,
    random_seed: int = 42,
    n_trials: int = 400,
) -> list[tuple[np.ndarray, np.ndarray]]:
    """
    세션 단위(Group) 무누수를 100% 지키면서, 특정 클래스(예: D2 쇼츠, D4 SNS)의 대형 세션들이
    한 폴드에 몰리지 않도록 200회 다중 시드 탐색으로 가장 균형 잡힌 K-Fold 분할을 생성합니다.

    최적화 기준:
      1) 모든 Fold의 Train 세트에 전체 클래스가 빠짐없이 포함될 것
      2) 단일 Fold가 한 클래스 데이터의 과반을 독식하지 않도록 최대 편중 비율 최소화
      3) 전체 클래스별·총 행 수별 Fold 간 분산(정규화 L2 불균형도) 최소화
    """
    unique_sessions = np.unique(session_ids)
    n_sess = len(unique_sessions)
    if n_sess < n_splits:
        raise ValueError(f"세션 수({n_sess})가 n_splits({n_splits})보다 적습니다.")

    sess_to_rows: list[np.ndarray] = []
    sess_cls_counts = np.zeros((n_sess, num_classes), dtype=np.float64)
    for i, s in enumerate(unique_sessions):
        rows = np.flatnonzero(session_ids == s)
        sess_to_rows.append(rows)
        sess_cls_counts[i] = np.bincount(y[rows], minlength=num_classes)

    total_cls_counts = sess_cls_counts.sum(axis=0)  # (K,)
    target_per_fold = total_cls_counts / float(n_splits)  # (K,)
    denom_cls = np.maximum(target_per_fold, 1.0)
    target_total = float(len(y)) / float(n_splits)

    # 희소 클래스일수록 배치 우선순위를 높게 부여
    inv_cls_freq = np.where(total_cls_counts > 0, 1.0 / np.sqrt(total_cls_counts), 0.0)
    base_priority = (sess_cls_counts * inv_cls_freq.reshape(1, -1)).sum(axis=1)

    rng = np.random.default_rng(random_seed)
    best_score: tuple[int, float, float] | None = None
    best_fold_assign: np.ndarray | None = None

    for trial in range(n_trials):
        if trial == 0:
            order = np.argsort(-base_priority)
        else:
            jitter = rng.uniform(0.75, 1.25, size=n_sess)
            order = np.argsort(-(base_priority * jitter))

        fold_cls = np.zeros((n_splits, num_classes), dtype=np.float64)
        fold_tot = np.zeros(n_splits, dtype=np.float64)
        assign = np.empty(n_sess, dtype=np.int32)

        for s_idx in order:
            v = sess_cls_counts[s_idx]
            s_tot = float(v.sum())

            # 각 폴드에 넣었을 때의 증가 비용 계산 (벡터화)
            cand_cls = fold_cls + v.reshape(1, -1)
            cand_tot = fold_tot + s_tot

            old_cls_err = np.sum(((fold_cls - target_per_fold) / denom_cls) ** 2, axis=1)
            new_cls_err = np.sum(((cand_cls - target_per_fold) / denom_cls) ** 2, axis=1)
            old_tot_err = ((fold_tot - target_total) / max(target_total, 1.0)) ** 2
            new_tot_err = ((cand_tot - target_total) / max(target_total, 1.0)) ** 2

            delta = (new_cls_err - old_cls_err) + 0.15 * (new_tot_err - old_tot_err)
            chosen_fold = int(np.argmin(delta))
            assign[s_idx] = chosen_fold
            fold_cls[chosen_fold] += v
            fold_tot[chosen_fold] += s_tot

        # 분할 품질 평가: (1) Train 누락 클래스 수, (2) 단일 폴드 최대 점유율, (3) 정규화 L2 불균형
        train_cls = total_cls_counts.reshape(1, -1) - fold_cls
        missing_train_cls = int(np.sum((total_cls_counts.reshape(1, -1) > 0) & (train_cls <= 0)))
        active_mask = total_cls_counts > 0
        max_share = float(np.max(fold_cls[:, active_mask] / total_cls_counts[active_mask]))
        l2_imbalance = float(
            np.mean(((fold_cls[:, active_mask] - target_per_fold[active_mask]) / denom_cls[active_mask]) ** 2)
            + 0.15 * np.mean(((fold_tot - target_total) / max(target_total, 1.0)) ** 2)
        )

        score = (missing_train_cls, round(max_share, 4), l2_imbalance)
        if best_score is None or score < best_score:
            best_score = score
            best_fold_assign = assign.copy()

    assert best_fold_assign is not None
    all_idx = np.arange(len(y))
    splits: list[tuple[np.ndarray, np.ndarray]] = []
    for f in range(n_splits):
        val_sess_indices = np.flatnonzero(best_fold_assign == f)
        va_idx = np.sort(np.concatenate([sess_to_rows[i] for i in val_sess_indices]))
        tr_mask = np.ones(len(y), dtype=bool)
        tr_mask[va_idx] = False
        tr_idx = all_idx[tr_mask]
        splits.append((tr_idx, va_idx))

    return splits


def _snapshot_ml_code(output_dir: str) -> str:
    """실행 시점의 ml/*.py 코드 스냅샷을 `<output_dir>/ml/`에 보관합니다."""
    dst_ml_dir = os.path.abspath(os.path.join(output_dir, "ml"))
    src_ml_dir = os.path.abspath(ML_DIR)
    if dst_ml_dir == src_ml_dir:
        return dst_ml_dir
    os.makedirs(dst_ml_dir, exist_ok=True)
    for fname in sorted(os.listdir(src_ml_dir)):
        if fname.endswith(".py"):
            shutil.copy2(os.path.join(src_ml_dir, fname), os.path.join(dst_ml_dir, fname))
    return dst_ml_dir


def run_training_pipeline(cfg: TrainConfig) -> dict[str, Any]:
    t0 = time.time()
    check_required_model_packages(cfg.active_models)
    os.makedirs(cfg.output_dir, exist_ok=True)
    ml_snapshot_dir = _snapshot_ml_code(cfg.output_dir)

    print("=" * 78)
    ws_tag = "실험 작업공간" if IS_EXPERIMENT_WORKSPACE else "기준선(src/ml) 실행"
    print(f"[1/6] 데이터셋 로드 및 무누수 검증 (모드: {cfg.model_mode.upper()} | {ws_tag})")
    print(f"  • 결과 저장 폴더  : {cfg.output_dir}")
    print(f"  • 코드 스냅샷 위치: {ml_snapshot_dir}")
    print("=" * 78)
    ds = load_training_dataset(cfg)
    fs = ds.filter_summary
    print(f"  • 입력 파일       : {fs['csv_path']}")
    print(f"  • 원본 전체 행    : {fs['total_raw_rows']:,}행")
    print(f"  • 제외된 행       : weight=0 ({fs['dropped_zero_weight_rows']}행), "
          f"V1 제외 클래스 ({fs['dropped_excluded_class_rows']}행 -> {fs['excluded_class_breakdown']})")
    print(f"  • 최종 학습 데이터: {fs['active_rows']:,}행 / {fs['active_sessions']}개 세션")
    print(f"  • 입력 피처 수    : {fs['num_features']}개 (범주형: {ds.categorical_features}, "
          f"오디오 NaN 보존: {fs['preserved_audio_nan_rows']:,}행)")
    print(f"  • 활성 클래스 수  : {fs['num_active_classes']}종 -> {', '.join(ds.class_names)}")

    low_sess_classes = [s for s in fs["per_class_stats"] if s["sessions"] < cfg.n_splits]
    if low_sess_classes:
        warn_txt = ", ".join(f"{s['class']}({s['sessions']}세션/{s['rows']}행)" for s in low_sess_classes)
        print(f"  ⚠️ 참고: 세션 수가 {cfg.n_splits}개 미만인 클래스가 있습니다 -> {warn_txt}")
        print("     (OOF 전체 합산 평가는 정상 수행되며, 추가 데이터 수집 시 여러 세션으로 나누어 수집하면 더욱 안정화됩니다.)")

    n_samples = len(ds.y)
    num_classes = len(ds.class_names)
    n_features = len(ds.feature_names)

    # 모델별 OOF 확률 행렬 및 피처 중요도 누적기 초기화
    oof_by_model: dict[str, np.ndarray] = {
        m: np.zeros((n_samples, num_classes), dtype=np.float64) for m in cfg.active_models
    }
    gain_by_model: dict[str, np.ndarray] = {
        m: np.zeros(n_features, dtype=np.float64) for m in cfg.active_models
    }
    split_by_model: dict[str, np.ndarray] = {
        m: np.zeros(n_features, dtype=np.float64) for m in cfg.active_models
    }
    fold_logs: list[dict[str, Any]] = []
    fold_assignments = np.full(n_samples, -1, dtype=np.int32)

    print("\n" + "=" * 78)
    print(
        f"[2/6] {cfg.n_splits}-Fold 20분 Purged 균형 블록 분할 학습 시작 "
        f"(모델: {', '.join(cfg.active_models)}, 불균형 alpha={cfg.imbalance_alpha}, "
        f"Purge=±{PURGE_GAP_SEGMENTS*30}초)"
    )
    print("=" * 78)

    seg_indices = pd.to_numeric(ds.meta_df["segment_idx"], errors="coerce").fillna(0).to_numpy(dtype=np.int64)
    block_ids = build_session_time_blocks(
        session_ids=ds.session_ids,
        segment_indices=seg_indices,
        max_block_segments=MAX_BLOCK_SEGMENTS,
        min_split_segments=MIN_SPLIT_SESSION_SEGMENTS,
    )
    n_blocks_total = int(len(np.unique(block_ids)))
    print(f"  • 세션 -> 20분 균등 블록 변환: {fs['active_sessions']}개 세션 -> {n_blocks_total}개 블록")

    raw_splits = build_balanced_group_splits(
        y=ds.y,
        session_ids=block_ids,
        num_classes=num_classes,
        n_splits=cfg.n_splits,
        random_seed=cfg.random_seed,
        n_trials=400,
    )
    splits: list[tuple[np.ndarray, np.ndarray]] = []
    purged_counts: list[int] = []
    for tr_raw, va_idx in raw_splits:
        tr_purged, n_purged = apply_boundary_purge(
            tr_idx=tr_raw,
            va_idx=va_idx,
            session_ids=ds.session_ids,
            segment_indices=seg_indices,
            purge_gap_segments=PURGE_GAP_SEGMENTS,
        )
        splits.append((tr_purged, va_idx))
        purged_counts.append(n_purged)
    print(f"  • 폴드별 경계 격리(Purge ±{PURGE_GAP_SEGMENTS*30}초) 제외 행 수: {purged_counts}")

    # 주요 집중·소수 클래스의 폴드별 분배 현황 사전 출력
    watch_classes = [c for c in ("C6", "C8", "R1", "R2", "D1", "D2", "D3", "D4", "D5") if c in ds.label_to_idx]
    if watch_classes:
        print("  [폴드별 주요 클래스 행 분배 확인]")
        for wc in watch_classes:
            ci = ds.label_to_idx[wc]
            per_f = [int(np.sum(ds.y[va_i] == ci)) for _, va_i in splits]
            print(f"    - {wc:3s} (총 {sum(per_f):3d}행) : {per_f}")

    rng = np.random.default_rng(cfg.random_seed)

    for fold_idx, (tr_idx, va_idx) in enumerate(splits):
        fold_assignments[va_idx] = fold_idx

        # 블록 누수 및 경계 Purge 0건 강제 검증
        tr_blocks = set(block_ids[tr_idx])
        va_blocks = set(block_ids[va_idx])
        assert tr_blocks.isdisjoint(va_blocks), f"Fold {fold_idx} 블록 누수 발생!"
        va_sessions = set(ds.session_ids[va_idx])

        X_train = ds.X.iloc[tr_idx].reset_index(drop=True)
        y_train = ds.y[tr_idx]
        w_csv_train = ds.sample_weights[tr_idx]

        X_val = ds.X.iloc[va_idx].reset_index(drop=True)
        y_val = ds.y[va_idx]

        # 선택적 app_group_tag 드롭아웃 (학습 세트에만 적용)
        if cfg.app_group_dropout_rate > 0.0:
            X_train = apply_app_group_dropout(
                X_train, cfg.app_group_dropout_rate, ds.app_group_vocab, rng
            )

        # 방법 1: Fold Train 내부에서만 완화된 클래스 가중치 계산
        w_train, cls_weight_map = compute_fold_sample_weights(
            y_train=y_train,
            csv_sample_weights=w_csv_train,
            num_classes=num_classes,
            alpha=cfg.imbalance_alpha,
            use_csv_sample_weight=cfg.use_csv_sample_weight,
        )

        missing_in_train = [
            ds.class_names[c] for c in range(num_classes) if np.sum(y_train == c) == 0
        ]
        if missing_in_train:
            print(f"  ⚠️ Fold {fold_idx} Train에 미등장 클래스 존재: {missing_in_train}")

        for m_name in cfg.active_models:
            res = train_single_fold_model(
                model_name=m_name,
                fold_idx=fold_idx,
                X_train=X_train,
                y_train=y_train,
                w_train=w_train,
                X_val=X_val,
                y_val=y_val,
                num_classes=num_classes,
                categorical_features=ds.categorical_features,
                params=_get_model_params(cfg, m_name),
                random_seed=cfg.random_seed,
                output_dir=cfg.output_dir,
            )
            oof_by_model[m_name][va_idx] = res.val_probs
            gain_by_model[m_name] += res.gain_importance / cfg.n_splits
            split_by_model[m_name] += res.split_importance / cfg.n_splits

            val_metrics = compute_overall_metrics(
                y_val, res.val_probs, ds.sample_weights[va_idx], ds.class_names
            )
            fold_logs.append({
                "fold": fold_idx,
                "model": m_name,
                "train_rows": int(len(tr_idx)),
                "val_rows": int(len(va_idx)),
                "val_sessions": int(len(va_sessions)),
                "best_iteration": res.best_iteration,
                "val_logloss": round(res.best_val_loss, 5),
                "val_macro_f1": val_metrics["macro_f1"],
                "val_weighted_f1": val_metrics["weighted_f1"],
            })
            print(
                f"  • Fold {fold_idx} [{m_name:7s}] | "
                f"val={len(va_idx):4d}행({len(va_sessions):2d}세션) | "
                f"best_iter={res.best_iteration:4d} | "
                f"val_logloss={res.best_val_loss:.4f} | "
                f"val_MacroF1={val_metrics['macro_f1']:.4f}"
            )

    # [3/6] 앙상블 블렌딩 비율 결정
    print("\n" + "=" * 78)
    print("[3/6] OOF 예측 확률 블렌딩 및 클래스 불균형 후처리 보정(m_c) 최적화")
    print("=" * 78)

    if cfg.auto_tune_ensemble_weights and len(cfg.active_models) >= 2:
        ensemble_weights = optimize_ensemble_weights(
            oof_by_model, ds.y, DEFAULT_ENSEMBLE_WEIGHTS
        )
    else:
        raw_w = {m: DEFAULT_ENSEMBLE_WEIGHTS.get(m, 1.0) for m in cfg.active_models}
        s_w = sum(raw_w.values()) or 1.0
        ensemble_weights = {m: round(v / s_w, 4) for m, v in raw_w.items()}

    oof_blended_raw = blend_probabilities(oof_by_model, ensemble_weights)

    # [3.5/6] 세션 내 시계열 확률 스무딩 (동일 세션 + 연속 세그먼트 + 동일 앱그룹)
    app_tags_arr = (
        ds.meta_df["app_group_tag"].fillna("UNKNOWN").astype(str).to_numpy()
        if "app_group_tag" in ds.meta_df.columns
        else None
    )
    if ENABLE_TEMPORAL_SMOOTHING:
        smooth_w, smooth_info = select_temporal_smoothing_weight(
            oof_probs=oof_blended_raw,
            y_true=ds.y,
            session_ids=ds.session_ids,
            segment_indices=seg_indices,
            app_group_tags=app_tags_arr,
            mode=cfg.model_mode,
        )
        oof_smoothed = apply_temporal_smoothing(
            oof_blended_raw,
            session_ids=ds.session_ids,
            segment_indices=seg_indices,
            app_group_tags=app_tags_arr,
            neighbor_weight=smooth_w,
            mode=cfg.model_mode,
        )
        print(
            f"  • 시계열 스무딩   : neighbor_weight={smooth_w:.2f} | "
            f"Macro-F1 {smooth_info['before_macro_f1']:.4f} -> {smooth_info['after_macro_f1']:.4f} "
            f"({smooth_info['gain_macro_f1']:+.4f}) | "
            f"LogLoss {smooth_info['before_logloss']:.4f} -> {smooth_info['after_logloss']:.4f}"
        )
    else:
        smooth_w = 0.0
        smooth_info = {"neighbor_weight": 0.0, "gain_macro_f1": 0.0}
        oof_smoothed = oof_blended_raw

    # [4/6] 방법 2: OOF 기반 클래스별 보정 계수(m_c) 최적화 (스무딩된 확률 위에 적용)
    if cfg.enable_postproc_tune:
        class_multipliers, postproc_info = optimize_class_multipliers(
            oof_probs=oof_smoothed,
            y_true=ds.y,
            bounds=cfg.postproc_bounds,
            shrinkage=cfg.postproc_shrinkage,
        )
    else:
        class_multipliers = np.ones(num_classes, dtype=np.float64)
        postproc_info = {"before_macro_f1": 0.0, "after_macro_f1": 0.0, "gain_macro_f1": 0.0}

    oof_final_probs = apply_class_multipliers(oof_smoothed, class_multipliers)

    # 단계별 성능 비교표 집계
    comparison_metrics: dict[str, dict[str, float]] = {}
    for m_name in cfg.active_models:
        comparison_metrics[f"단독 OOF: {m_name.upper()}"] = compute_overall_metrics(
            ds.y, oof_by_model[m_name], ds.sample_weights, ds.class_names
        )
    if len(cfg.active_models) >= 2:
        comparison_metrics["앙상블 OOF (후처리 전)"] = compute_overall_metrics(
            ds.y, oof_blended_raw, ds.sample_weights, ds.class_names
        )
    if smooth_w > 0.0:
        comparison_metrics[f"시계열 스무딩 OOF (w={smooth_w:.2f})"] = compute_overall_metrics(
            ds.y, oof_smoothed, ds.sample_weights, ds.class_names
        )
    comparison_metrics["최종 앙상블 OOF (후처리 적용)"] = compute_overall_metrics(
        ds.y, oof_final_probs, ds.sample_weights, ds.class_names
    )

    print(f"  • 앙상블 가중치   : {ensemble_weights}")
    if cfg.enable_postproc_tune:
        print(
            f"  • 후처리 Macro-F1 : {postproc_info['before_macro_f1']:.4f} -> "
            f"{postproc_info['after_macro_f1']:.4f} "
            f"({postproc_info['gain_macro_f1']:+.4f})"
        )

    print("\n  [단계별 OOF 전체 검증 요약]")
    for stage_label, m in comparison_metrics.items():
        print(
            f"    - {stage_label:<28s} | Macro-F1={m['macro_f1']:.4f} "
            f"(w=1.0: {m['high_conf_macro_f1']:.4f}) | "
            f"Weighted-F1={m['weighted_f1']:.4f} | "
            f"Top3-Acc={m['top3_accuracy']:.4f} | "
            f"3단분류-F1={m['macro_3group_f1']:.4f}"
        )

    # [5/6] 리포트·차트·OOF 상세 CSV 생성
    print("\n" + "=" * 78)
    print(f"[5/6] 클래스별 상세 리포트 · 혼동행렬 · 피처 중요도 저장 -> {cfg.output_dir}")
    print("=" * 78)

    final_preds = np.argmax(oof_final_probs, axis=1)
    per_class_df, cm = build_per_class_report(
        y_true=ds.y,
        y_pred=final_preds,
        session_ids=ds.session_ids,
        class_names=ds.class_names,
        class_multipliers=class_multipliers,
    )
    per_class_csv = os.path.join(cfg.output_dir, "per_class_report.csv")
    per_class_df.to_csv(per_class_csv, index=False, encoding="utf-8-sig")

    feat_imp_df = build_feature_importance_df(
        feature_names=ds.feature_names,
        gain_by_model=gain_by_model,
        split_by_model=split_by_model,
        ensemble_weights=ensemble_weights,
    )
    feat_all_csv = os.path.join(cfg.output_dir, "feature_importance_all.csv")
    feat_top30_csv = os.path.join(cfg.output_dir, "feature_importance_top30.csv")
    feat_imp_df.to_csv(feat_all_csv, index=False, encoding="utf-8-sig")
    feat_imp_df.head(30).to_csv(feat_top30_csv, index=False, encoding="utf-8-sig")

    # OOF 행별 예측 결과 저장 (오답 원인 추적용)
    top3_order = np.argsort(oof_final_probs, axis=1)[:, ::-1][:, :3]
    oof_df = ds.meta_df.copy()
    oof_df["cv_fold"] = fold_assignments
    oof_df["pred_class"] = [ds.idx_to_label[int(i)] for i in final_preds]
    oof_df["is_correct"] = (oof_df["activity_class"] == oof_df["pred_class"]).astype(int)
    for rank_i in range(min(3, num_classes)):
        cls_idx_col = top3_order[:, rank_i]
        oof_df[f"top{rank_i + 1}_class"] = [ds.idx_to_label[int(i)] for i in cls_idx_col]
        oof_df[f"top{rank_i + 1}_prob"] = np.round(
            oof_final_probs[np.arange(n_samples), cls_idx_col], 4
        )
    oof_csv_path = os.path.join(cfg.output_dir, "oof_predictions.csv")
    oof_df.to_csv(oof_csv_path, index=False, encoding="utf-8-sig")

    cm_png_path = os.path.join(cfg.output_dir, "confusion_matrix.png")
    saved_png = save_confusion_matrix_png(
        cm=cm,
        class_names=ds.class_names,
        out_png_path=cm_png_path,
        title=f"Focus Analysis v1 ({cfg.model_mode.upper()}) — OOF Confusion Matrix",
    )

    html_report_path = os.path.join(cfg.output_dir, "evaluation_report.html")
    save_interactive_html_report(
        out_html_path=html_report_path,
        model_mode=cfg.model_mode,
        comparison_metrics=comparison_metrics,
        per_class_df=per_class_df,
        cm=cm,
        class_names=ds.class_names,
        feat_imp_df=feat_imp_df,
        filter_summary=fs,
    )

    # [6/6] 추론기(predict.py)용 메타 번들 및 CV 요약 JSON 저장
    elapsed_sec = round(time.time() - t0, 2)
    final_metrics = comparison_metrics["최종 앙상블 OOF (후처리 적용)"]

    meta_bundle = {
        "bundle_version": "1.0.0",
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "model_mode": cfg.model_mode,
        "active_models": list(cfg.active_models),
        "n_splits": cfg.n_splits,
        "feature_names": ds.feature_names,
        "categorical_features": ds.categorical_features,
        "app_group_vocab": ds.app_group_vocab,
        "class_names": ds.class_names,
        "excluded_classes_v1": list(cfg.exclude_classes),
        "ensemble_weights": ensemble_weights,
        "temporal_smoothing_weight": float(smooth_w),
        "class_multipliers": {
            ds.class_names[i]: float(class_multipliers[i]) for i in range(num_classes)
        },
        "class_multipliers_list": [float(x) for x in class_multipliers],
        "final_oof_metrics": final_metrics,
        "training_config": {
            "imbalance_alpha": cfg.imbalance_alpha,
            "use_csv_sample_weight": cfg.use_csv_sample_weight,
            "enable_postproc_tune": cfg.enable_postproc_tune,
            "postproc_bounds": list(cfg.postproc_bounds),
            "app_group_dropout_rate": cfg.app_group_dropout_rate,
            "random_seed": cfg.random_seed,
        },
    }
    meta_bundle_path = os.path.join(cfg.output_dir, "meta_bundle.json")
    with open(meta_bundle_path, "w", encoding="utf-8") as f:
        json.dump(meta_bundle, f, ensure_ascii=False, indent=2)

    cv_summary = {
        "created_at": meta_bundle["created_at"],
        "elapsed_sec": elapsed_sec,
        "filter_summary": fs,
        "ensemble_weights": ensemble_weights,
        "postproc_tuning": postproc_info,
        "comparison_metrics": comparison_metrics,
        "fold_logs": fold_logs,
        "top15_features": feat_imp_df.head(15).to_dict(orient="records"),
    }
    cv_summary_path = os.path.join(cfg.output_dir, "cv_metrics_summary.json")
    with open(cv_summary_path, "w", encoding="utf-8") as f:
        json.dump(cv_summary, f, ensure_ascii=False, indent=2)

    print("\n  [클래스별 F1 요약]")
    for _, r in per_class_df.iterrows():
        print(
            f"    {r['class_ko']:<28s} | 행={int(r['support_rows']):4d}({int(r['sessions']):2d}세션) | "
            f"P={r['precision']:.3f} R={r['recall']:.3f} F1={r['f1']:.3f} | "
            f"m_c={r['postproc_multiplier']:.2f} | 오답: {r['top_confusions']}"
        )

    print("\n" + "=" * 78)
    print(f"[6/6] 학습 및 아티팩트 저장 완료! (소요시간: {elapsed_sec:.1f}초)")
    print(f"  • 저장 폴더       : {cfg.output_dir}")
    print(f"  • 모델 메타 번들  : {meta_bundle_path}")
    print(f"  • 시각 평가 리포트: {html_report_path}")
    if saved_png:
        print(f"  • 혼동행렬 이미지 : {cm_png_path}")
    print(f"  • 클래스별 성적표 : {per_class_csv}")
    print(f"  • 피처 중요도 Top : {feat_top30_csv}")
    print(f'  • 브라우저 열기   : open "{html_report_path}"')
    print("=" * 78)

    return cv_summary


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Focus Analysis API — 버전 1 앙상블 학습기 (기본: Final + LightGBM)"
    )
    parser.add_argument(
        "--mode",
        choices=("final", "live"),
        default=DEFAULT_MODEL_MODE,
        help="학습 모드 선택: 'final'(사후 정밀분석 105피처, 기본값) 또는 'live'(실시간 86피처)",
    )
    parser.add_argument(
        "--models",
        type=str,
        default=",".join(DEFAULT_ACTIVE_MODELS),
        help=(
            "콤마로 구분한 앙상블 모델 목록 (기본: 'lgbm', "
            "이종 LightGBM: 'lgbm,lgbm_et', 3대 풀앙상블: 'lgbm,xgb,cat')"
        ),
    )
    parser.add_argument(
        "--csv",
        type=str,
        default="",
        help="입력 학습 CSV 경로 직접 지정 (미지정 시 mode에 맞춰 자동 선택)",
    )
    parser.add_argument(
        "--out-dir",
        type=str,
        default="",
        help="모델·리포트 저장 폴더 경로 (미지정 시 models/v1_final/YYYYMMDD_HHMMSS 자동 생성)",
    )
    parser.add_argument(
        "--alpha",
        type=float,
        default=IMBALANCE_ALPHA,
        help=f"완화된 클래스 가중치 지수 alpha (기본: {IMBALANCE_ALPHA})",
    )
    parser.add_argument(
        "--no-postproc",
        action="store_true",
        help="OOF 예측 확률 후처리 계수(m_c) 최적화를 비활성화합니다.",
    )
    parser.add_argument(
        "--app-dropout",
        type=float,
        default=0.0,
        help="학습 시 app_group_tag를 UNKNOWN으로 마스킹할 비율 (예: 0.05 ~ 0.10, 기본: 0.0)",
    )
    parser.add_argument(
        "--n-splits",
        type=int,
        default=N_SPLITS,
        help=f"StratifiedGroupKFold 폴드 수 (기본: {N_SPLITS})",
    )
    parser.add_argument(
        "--exclude-classes",
        type=str,
        default=",".join(V1_EXCLUDE_CLASSES),
        help=f"학습 제외 클래스 목록 (콤마 구분, 기본: {','.join(V1_EXCLUDE_CLASSES)})",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=RANDOM_SEED,
        help=f"랜덤 시드 (기본: {RANDOM_SEED})",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    models_tuple = tuple(m.strip().lower() for m in args.models.split(",") if m.strip())
    for m in models_tuple:
        if m not in SUPPORTED_MODEL_NAMES:
            raise ValueError(f"알 수 없는 모델 이름 {m!r} (허용: {SUPPORTED_MODEL_NAMES})")

    excl_tuple = tuple(c.strip().upper() for c in args.exclude_classes.split(",") if c.strip())

    cfg = TrainConfig(
        model_mode=args.mode,
        csv_path=args.csv,
        output_dir=args.out_dir,
        exclude_classes=excl_tuple,
        active_models=models_tuple,
        n_splits=args.n_splits,
        random_seed=args.seed,
        imbalance_alpha=args.alpha,
        enable_postproc_tune=not args.no_postproc,
        app_group_dropout_rate=args.app_dropout,
    )
    run_training_pipeline(cfg)


if __name__ == "__main__":
    main()

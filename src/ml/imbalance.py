"""
클래스 불균형 해결 모듈 (imbalance.py)

`앙상불코드.md` §1의 불균형 해법 구현:
  - 방법 1 (`compute_fold_sample_weights`):
      완화된 클래스 가중치 w_class(c) = (N_max / N_c)^alpha 와 CSV의 `sample_weight` 결합
      * 반드시 각 교차검증 Fold의 Train 데이터 내부에서만 빈도를 집계합니다 (검증 누수 방지).
  - 방법 2 (`optimize_class_multipliers` / `apply_class_multipliers`):
      OOF 예측 확률 행렬 P(N×K)에 클래스별 보정 계수 m_c 를 곱해 Macro-F1을 극대화하는 후처리 최적화
  - 다중 모델 앙상블 가중치 탐색 (`optimize_ensemble_weights`):
      2개 이상의 모델 패밀리 사용 시 OOF Macro-F1 기준 최적 블렌딩 비율 자동 탐색
"""

from __future__ import annotations

from itertools import product
from typing import Any

import numpy as np


def compute_macro_f1_fast(y_true: np.ndarray, y_pred: np.ndarray, num_classes: int) -> float:
    """고속 벡터 연산 기반 Macro-F1 계산 (실제 등장한 활성 클래스 기준 평균)."""
    idx = y_true.astype(np.int64) * num_classes + y_pred.astype(np.int64)
    cm = np.bincount(idx, minlength=num_classes * num_classes).reshape(num_classes, num_classes)
    tp = np.diag(cm).astype(np.float64)
    support = cm.sum(axis=1).astype(np.float64)
    pred_cnt = cm.sum(axis=0).astype(np.float64)
    denom = support + pred_cnt

    active = support > 0
    if not np.any(active):
        return 0.0
    f1_per_cls = np.zeros(num_classes, dtype=np.float64)
    valid = active & (denom > 0)
    f1_per_cls[valid] = 2.0 * tp[valid] / denom[valid]
    return float(np.mean(f1_per_cls[active]))


def compute_multiclass_logloss(y_true: np.ndarray, probs: np.ndarray, eps: float = 1e-12) -> float:
    p_clipped = np.clip(probs, eps, 1.0 - eps)
    p_clipped = p_clipped / p_clipped.sum(axis=1, keepdims=True)
    chosen = p_clipped[np.arange(len(y_true)), y_true]
    return float(-np.mean(np.log(chosen)))


def compute_fold_sample_weights(
    y_train: np.ndarray,
    csv_sample_weights: np.ndarray,
    num_classes: int,
    alpha: float = 0.5,
    use_csv_sample_weight: bool = True,
) -> tuple[np.ndarray, dict[int, float]]:
    """
    Fold Train 내부의 클래스 빈도만으로 완화된 클래스 가중치를 산출합니다.

    수식:
        w_class(c) = (N_max / N_c) ** alpha
        w_final(i) = sample_weight_i * w_class(y_i)   (평균 1.0으로 정규화)
    """
    counts = np.bincount(y_train, minlength=num_classes).astype(np.float64)
    present_counts = counts[counts > 0]
    n_max = float(np.max(present_counts)) if len(present_counts) > 0 else 1.0

    class_weights = np.ones(num_classes, dtype=np.float64)
    if alpha > 0.0:
        for c in range(num_classes):
            if counts[c] > 0:
                class_weights[c] = (n_max / counts[c]) ** float(alpha)

    row_weights = class_weights[y_train].astype(np.float64)
    if use_csv_sample_weight:
        row_weights = row_weights * csv_sample_weights.astype(np.float64)

    mean_w = float(np.mean(row_weights))
    if mean_w > 0:
        row_weights = row_weights / mean_w

    cls_weight_dict = {int(c): round(float(class_weights[c]), 4) for c in range(num_classes)}
    return row_weights.astype(np.float32), cls_weight_dict


def apply_class_multipliers(probs: np.ndarray, multipliers: np.ndarray | list[float]) -> np.ndarray:
    """
    예측 확률 행렬에 클래스별 후처리 보정 계수 `m_c`를 곱한 뒤 행 합이 1.0이 되도록 재정규화합니다.
    재정규화 덕분에 후속 집중도 산출기(docs/04_집중도_분석.md)에서도 Top-3 확률 합계를 그대로 사용할 수 있습니다.
    """
    m = np.asarray(multipliers, dtype=np.float64).reshape(1, -1)
    scaled = np.asarray(probs, dtype=np.float64) * m
    row_sums = scaled.sum(axis=1, keepdims=True)
    row_sums = np.where(row_sums > 1e-12, row_sums, 1.0)
    return scaled / row_sums


def optimize_class_multipliers(
    oof_probs: np.ndarray,
    y_true: np.ndarray,
    bounds: tuple[float, float] = (0.5, 2.5),
    shrinkage: float = 0.05,
    n_passes: int = 4,
    grid_size: int = 81,
) -> tuple[np.ndarray, dict[str, float]]:
    """
    Coordinate-Ascent 그리드 탐색으로 OOF Macro-F1을 최대화하는 클래스별 보정 계수 m_c를 찾습니다.
    - F1은 계단 함수(미분 불가능)이므로 기울기 최적화 대신 정확한 1차원 좌표별 탐색을 반복합니다.
    - 소수 클래스부터 우선 탐색하며, 동점일 때는 1.0에 가까운 계수를 선택(L2 미세 수축)해 과적합을 방지합니다.
    """
    num_classes = oof_probs.shape[1]
    lo, hi = float(bounds[0]), float(bounds[1])

    base_preds = np.argmax(oof_probs, axis=1)
    base_macro_f1 = compute_macro_f1_fast(y_true, base_preds, num_classes)

    best_m = np.ones(num_classes, dtype=np.float64)
    counts = np.bincount(y_true, minlength=num_classes)
    # 희소 클래스부터 순서대로 조정
    class_order = np.argsort(counts)

    coarse_grid = np.linspace(lo, hi, grid_size)

    def _penalized_obj(m_vec: np.ndarray) -> float:
        scaled = oof_probs * m_vec.reshape(1, -1)
        preds = np.argmax(scaled, axis=1)
        f1 = compute_macro_f1_fast(y_true, preds, num_classes)
        reg = 0.002 * float(shrinkage) * float(np.mean((m_vec - 1.0) ** 2))
        return f1 - reg

    best_obj = _penalized_obj(best_m)

    for _ in range(n_passes):
        improved_in_pass = False
        for c in class_order:
            if counts[c] == 0:
                continue

            cur_best_val = best_m[c]
            # 1단계: 전체 범위 탐색
            for cand in coarse_grid:
                best_m[c] = cand
                obj = _penalized_obj(best_m)
                if obj > best_obj + 1e-7:
                    best_obj = obj
                    cur_best_val = cand
                    improved_in_pass = True

            # 2단계: 최적점 주변 정밀 탐색
            fine_lo = max(lo, cur_best_val - 0.12)
            fine_hi = min(hi, cur_best_val + 0.12)
            for cand in np.linspace(fine_lo, fine_hi, 49):
                best_m[c] = cand
                obj = _penalized_obj(best_m)
                if obj > best_obj + 1e-7:
                    best_obj = obj
                    cur_best_val = cand
                    improved_in_pass = True

            best_m[c] = cur_best_val

        if not improved_in_pass:
            break

    tuned_probs = apply_class_multipliers(oof_probs, best_m)
    tuned_macro_f1 = compute_macro_f1_fast(y_true, np.argmax(tuned_probs, axis=1), num_classes)

    # 실제 비규제 Macro-F1 개선이 없으면 안전하게 1.0 유지
    if tuned_macro_f1 <= base_macro_f1 + 1e-5:
        best_m = np.ones(num_classes, dtype=np.float64)
        tuned_macro_f1 = base_macro_f1

    info = {
        "before_macro_f1": round(base_macro_f1, 5),
        "after_macro_f1": round(tuned_macro_f1, 5),
        "gain_macro_f1": round(tuned_macro_f1 - base_macro_f1, 5),
    }
    return np.round(best_m, 4), info


def blend_probabilities(
    probs_by_model: dict[str, np.ndarray],
    weights_by_model: dict[str, float],
) -> np.ndarray:
    """여러 모델 패밀리의 예측 확률(N×K)을 정규화된 가중 평균으로 합성합니다."""
    keys = list(probs_by_model.keys())
    if not keys:
        raise ValueError("합성할 모델 예측 확률이 비어 있습니다.")
    if len(keys) == 1:
        return np.asarray(probs_by_model[keys[0]], dtype=np.float64)

    raw_w = np.array([max(0.0, float(weights_by_model.get(k, 1.0))) for k in keys], dtype=np.float64)
    if raw_w.sum() <= 0:
        raw_w = np.ones(len(keys), dtype=np.float64)
    norm_w = raw_w / raw_w.sum()

    blended = np.zeros_like(probs_by_model[keys[0]], dtype=np.float64)
    for k, w in zip(keys, norm_w):
        blended += w * np.asarray(probs_by_model[k], dtype=np.float64)
    return blended


def optimize_ensemble_weights(
    oof_by_model: dict[str, np.ndarray],
    y_true: np.ndarray,
    default_weights: dict[str, float],
    step: float = 0.05,
) -> dict[str, float]:
    """
    활성 모델이 2개 이상일 때 OOF Macro-F1(동점 시 낮은 LogLoss)을 최대화하는 가중치 조합을 탐색합니다.
    단일 모델(예: `("lgbm",)`)일 때는 즉시 `{"lgbm": 1.0}`을 반환합니다.
    """
    keys = list(oof_by_model.keys())
    if len(keys) == 1:
        return {keys[0]: 1.0}

    num_classes = oof_by_model[keys[0]].shape[1]
    grid_vals = np.round(np.arange(0.0, 1.0 + 1e-9, step), 4)

    best_weights: dict[str, float] = {}
    raw_init = np.array([default_weights.get(k, 1.0) for k in keys], dtype=np.float64)
    raw_init = raw_init / raw_init.sum()
    for k, w in zip(keys, raw_init):
        best_weights[k] = round(float(w), 4)

    init_blend = blend_probabilities(oof_by_model, best_weights)
    best_f1 = compute_macro_f1_fast(y_true, np.argmax(init_blend, axis=1), num_classes)
    best_ll = compute_multiclass_logloss(y_true, init_blend)

    if len(keys) <= 4:
        for combo in product(grid_vals, repeat=len(keys) - 1):
            rem = round(1.0 - sum(combo), 4)
            if rem < -1e-6 or rem > 1.0 + 1e-6:
                continue
            rem = max(0.0, rem)
            w_cand = {keys[i]: float(combo[i]) for i in range(len(keys) - 1)}
            w_cand[keys[-1]] = rem
            if sum(w_cand.values()) <= 0:
                continue

            blended = blend_probabilities(oof_by_model, w_cand)
            f1 = compute_macro_f1_fast(y_true, np.argmax(blended, axis=1), num_classes)
            if f1 > best_f1 + 1e-5:
                best_f1 = f1
                best_ll = compute_multiclass_logloss(y_true, blended)
                best_weights = w_cand
            elif abs(f1 - best_f1) <= 1e-5:
                ll = compute_multiclass_logloss(y_true, blended)
                if ll < best_ll - 1e-4:
                    best_ll = ll
                    best_weights = w_cand

    return best_weights


def apply_temporal_smoothing(
    probs: np.ndarray,
    session_ids: np.ndarray,
    segment_indices: np.ndarray,
    app_group_tags: np.ndarray | None = None,
    neighbor_weight: float = 0.20,
    mode: str = "final",
) -> np.ndarray:
    """
    같은 세션 내 연속 세그먼트(segment_idx 차이 == 1) & 동일 app_group_tag 조건에서만
    앞뒤 예측 확률을 가볍게 혼합하여 30초 단발성 오답을 완화합니다.
    - mode="final": 양방향 (이전 + 현재 + 다음)
    - mode="live": 단방향 (이전 + 현재)
    """
    w = float(neighbor_weight)
    if w <= 0.0:
        return np.asarray(probs, dtype=np.float64).copy()

    p = np.asarray(probs, dtype=np.float64)
    out = p.copy()
    is_final = mode.strip().lower() == "final"

    for s in np.unique(session_ids):
        rows = np.flatnonzero(session_ids == s)
        if len(rows) <= 1:
            continue
        order = np.argsort(segment_indices[rows], kind="mergesort")
        ordered = rows[order]
        segs = segment_indices[ordered]
        apps = app_group_tags[ordered] if app_group_tags is not None else None
        n = len(ordered)

        for i in range(n):
            cur_idx = ordered[i]
            acc = np.zeros(p.shape[1], dtype=np.float64)
            used_w = 0.0

            # 이전 세그먼트 (t - 1)
            if i > 0 and (segs[i] - segs[i - 1] == 1):
                if apps is None or apps[i] == apps[i - 1]:
                    acc += w * p[ordered[i - 1]]
                    used_w += w

            # 다음 세그먼트 (t + 1, Final 모드 전용)
            if is_final and i < n - 1 and (segs[i + 1] - segs[i] == 1):
                if apps is None or apps[i] == apps[i + 1]:
                    acc += w * p[ordered[i + 1]]
                    used_w += w

            center_w = max(0.0, 1.0 - used_w)
            blended = center_w * p[cur_idx] + acc
            row_sum = float(blended.sum())
            out[cur_idx] = blended / row_sum if row_sum > 0 else p[cur_idx]

    return out


def select_temporal_smoothing_weight(
    oof_probs: np.ndarray,
    y_true: np.ndarray,
    session_ids: np.ndarray,
    segment_indices: np.ndarray,
    app_group_tags: np.ndarray | None = None,
    mode: str = "final",
    grid: tuple[float, ...] = (0.0, 0.10, 0.15, 0.20, 0.25),
) -> tuple[float, dict[str, float]]:
    """OOF Macro-F1(동점 시 낮은 LogLoss)을 최대화하는 시계열 스무딩 가중치를 탐색합니다."""
    num_classes = oof_probs.shape[1]
    base_f1 = compute_macro_f1_fast(y_true, np.argmax(oof_probs, axis=1), num_classes)
    base_ll = compute_multiclass_logloss(y_true, oof_probs)

    best_w = 0.0
    best_f1 = base_f1
    best_ll = base_ll

    for cand_w in grid:
        if cand_w <= 0.0:
            continue
        sm = apply_temporal_smoothing(
            oof_probs,
            session_ids=session_ids,
            segment_indices=segment_indices,
            app_group_tags=app_group_tags,
            neighbor_weight=cand_w,
            mode=mode,
        )
        f1 = compute_macro_f1_fast(y_true, np.argmax(sm, axis=1), num_classes)
        ll = compute_multiclass_logloss(y_true, sm)
        if (f1 > best_f1 + 1e-5) or (abs(f1 - best_f1) <= 1e-5 and ll < best_ll - 1e-5):
            best_w = float(cand_w)
            best_f1 = f1
            best_ll = ll

    info = {
        "neighbor_weight": best_w,
        "before_macro_f1": round(base_f1, 5),
        "after_macro_f1": round(best_f1, 5),
        "gain_macro_f1": round(best_f1 - base_f1, 5),
        "before_logloss": round(base_ll, 5),
        "after_logloss": round(best_ll, 5),
    }
    return best_w, info

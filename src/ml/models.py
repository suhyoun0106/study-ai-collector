"""
앙상블 부스팅 모델 학습·저장·추론 통합 래퍼 (models.py)

지원 모델 패밀리:
  - `"lgbm"`    : [기본 주력] LightGBM Leaf-wise GBDT (네이티브 결측치 NaN 분기 + 범주형 처리)
  - `"lgbm_et"` : [보조 선택] LightGBM Extra-Trees 변형 (`extra_trees=True`, 추가 설치 없이 이종 앙상블 가능)
  - `"xgb"`     : [보조 선택] XGBoost Histogram Level-wise GBDT (`xgboost` 설치 시 활성화)
  - `"cat"`     : [보조 선택] CatBoost 대칭 트리 (`catboost` 설치 시 활성화)

모든 모델은 pickle 대신 각 프레임워크의 공식 포터블 포맷(`.txt`, `.json`, `.cbm`)으로 저장되어
파이썬/패키지 마이너 버전이 달라져도 안전하게 로드됩니다.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Any

import numpy as np
import pandas as pd

SUPPORTED_MODEL_NAMES: tuple[str, ...] = ("lgbm", "lgbm_et", "xgb", "cat")


@dataclass
class FoldTrainResult:
    model_name: str
    fold_idx: int
    model_path: str
    best_iteration: int
    best_val_loss: float
    val_probs: np.ndarray          # (N_val, K)
    gain_importance: np.ndarray    # (F,)
    split_importance: np.ndarray   # (F,)


def get_model_file_path(output_dir: str, model_name: str, fold_idx: int) -> str:
    ext_map = {
        "lgbm": "txt",
        "lgbm_et": "txt",
        "xgb": "json",
        "cat": "cbm",
    }
    if model_name not in ext_map:
        raise ValueError(f"지원하지 않는 모델 이름입니다: {model_name!r} (허용: {SUPPORTED_MODEL_NAMES})")
    return os.path.join(output_dir, f"{model_name}_fold{fold_idx}.{ext_map[model_name]}")


def check_required_model_packages(active_models: list[str] | tuple[str, ...]) -> None:
    """실행 전 선택된 모델 패키지가 설치되어 있는지 확인하고, 누락 시 친절한 설치 명령을 안내합니다."""
    missing: list[str] = []
    for m in active_models:
        if m in ("lgbm", "lgbm_et"):
            try:
                import lightgbm  # noqa: F401
            except ImportError:
                if "lightgbm" not in missing:
                    missing.append("lightgbm")
        elif m == "xgb":
            try:
                import xgboost  # noqa: F401
            except ImportError:
                missing.append("xgboost")
        elif m == "cat":
            try:
                import catboost  # noqa: F401
            except ImportError:
                missing.append("catboost")
        else:
            raise ValueError(f"알 수 없는 모델 코드: {m!r} (허용: {SUPPORTED_MODEL_NAMES})")

    if missing:
        pkgs = " ".join(missing)
        raise ImportError(
            f"선택한 모델 학습에 필요한 패키지({', '.join(missing)})가 설치되어 있지 않습니다.\n"
            f"가상환경 생성 및 설치 명령:\n"
            f"  python3 -m venv .venv && source .venv/bin/activate\n"
            f"  pip install -r requirements_ml.txt   # 또는 pip install {pkgs}"
        )


def _train_lightgbm_fold(
    model_name: str,
    fold_idx: int,
    X_train: pd.DataFrame,
    y_train: np.ndarray,
    w_train: np.ndarray,
    X_val: pd.DataFrame,
    y_val: np.ndarray,
    num_classes: int,
    categorical_features: list[str],
    base_params: dict[str, Any],
    random_seed: int,
    output_dir: str,
) -> FoldTrainResult:
    import lightgbm as lgb

    params = dict(base_params)
    num_boost_round = int(params.pop("n_estimators", 2000))
    early_stopping_rounds = int(params.pop("early_stopping_rounds", 80))

    fold_seed = int(random_seed + fold_idx * 101 + (17 if model_name == "lgbm_et" else 0))
    params.update({
        "objective": "multiclass",
        "metric": "multi_logloss",
        "num_class": int(num_classes),
        "seed": fold_seed,
        "feature_fraction_seed": fold_seed + 1,
        "bagging_seed": fold_seed + 2,
        "data_random_seed": fold_seed + 3,
        "verbose": -1,
    })

    dtrain = lgb.Dataset(
        X_train,
        label=y_train,
        weight=w_train,
        categorical_feature=categorical_features,
        free_raw_data=False,
    )
    dval = lgb.Dataset(
        X_val,
        label=y_val,
        reference=dtrain,
        categorical_feature=categorical_features,
        free_raw_data=False,
    )

    booster = lgb.train(
        params=params,
        train_set=dtrain,
        num_boost_round=num_boost_round,
        valid_sets=[dval],
        valid_names=["val"],
        callbacks=[
            lgb.early_stopping(stopping_rounds=early_stopping_rounds, verbose=False),
        ],
    )

    best_iter = int(booster.best_iteration or num_boost_round)
    best_loss = float(booster.best_score.get("val", {}).get("multi_logloss", float("nan")))

    model_path = get_model_file_path(output_dir, model_name, fold_idx)
    booster.save_model(model_path, num_iteration=best_iter)

    val_probs = np.asarray(booster.predict(X_val, num_iteration=best_iter), dtype=np.float64)
    gain_imp = np.asarray(
        booster.feature_importance(importance_type="gain", iteration=best_iter),
        dtype=np.float64,
    )
    split_imp = np.asarray(
        booster.feature_importance(importance_type="split", iteration=best_iter),
        dtype=np.float64,
    )

    return FoldTrainResult(
        model_name=model_name,
        fold_idx=fold_idx,
        model_path=model_path,
        best_iteration=best_iter,
        best_val_loss=best_loss,
        val_probs=val_probs,
        gain_importance=gain_imp,
        split_importance=split_imp,
    )


def _prepare_xgb_dataframe(X: pd.DataFrame, categorical_features: list[str]) -> pd.DataFrame:
    X_xgb = X.copy()
    for col in categorical_features:
        if col in X_xgb.columns:
            X_xgb[col] = pd.Categorical.from_codes(
                X_xgb[col].to_numpy(dtype=np.int32),
                categories=[str(i) for i in range(16)],
            )
    return X_xgb


def _train_xgboost_fold(
    fold_idx: int,
    X_train: pd.DataFrame,
    y_train: np.ndarray,
    w_train: np.ndarray,
    X_val: pd.DataFrame,
    y_val: np.ndarray,
    num_classes: int,
    categorical_features: list[str],
    base_params: dict[str, Any],
    random_seed: int,
    output_dir: str,
) -> FoldTrainResult:
    import xgboost as xgb

    params = dict(base_params)
    num_boost_round = int(params.pop("n_estimators", 2000))
    early_stopping_rounds = int(params.pop("early_stopping_rounds", 80))
    params.pop("enable_categorical", None)

    fold_seed = int(random_seed + fold_idx * 101 + 31)
    params.update({
        "objective": "multi:softprob",
        "eval_metric": "mlogloss",
        "num_class": int(num_classes),
        "seed": fold_seed,
        "verbosity": 0,
    })

    X_tr = _prepare_xgb_dataframe(X_train, categorical_features)
    X_va = _prepare_xgb_dataframe(X_val, categorical_features)

    dtrain = xgb.DMatrix(X_tr, label=y_train, weight=w_train, enable_categorical=True)
    dval = xgb.DMatrix(X_va, label=y_val, enable_categorical=True)

    evals_result: dict[str, dict[str, list[float]]] = {}
    booster = xgb.train(
        params=params,
        dtrain=dtrain,
        num_boost_round=num_boost_round,
        evals=[(dval, "val")],
        early_stopping_rounds=early_stopping_rounds,
        evals_result=evals_result,
        verbose_eval=False,
    )

    best_iter = int(getattr(booster, "best_iteration", num_boost_round - 1)) + 1
    val_losses = evals_result.get("val", {}).get("mlogloss", [])
    best_loss = float(min(val_losses)) if val_losses else float("nan")

    model_path = get_model_file_path(output_dir, "xgb", fold_idx)
    booster.save_model(model_path)

    val_probs = np.asarray(
        booster.predict(dval, iteration_range=(0, best_iter)), dtype=np.float64
    )

    gain_dict = booster.get_score(importance_type="total_gain")
    split_dict = booster.get_score(importance_type="weight")
    feat_names = list(X_train.columns)
    gain_imp = np.array([float(gain_dict.get(f, 0.0)) for f in feat_names], dtype=np.float64)
    split_imp = np.array([float(split_dict.get(f, 0.0)) for f in feat_names], dtype=np.float64)

    return FoldTrainResult(
        model_name="xgb",
        fold_idx=fold_idx,
        model_path=model_path,
        best_iteration=best_iter,
        best_val_loss=best_loss,
        val_probs=val_probs,
        gain_importance=gain_imp,
        split_importance=split_imp,
    )


def _train_catboost_fold(
    fold_idx: int,
    X_train: pd.DataFrame,
    y_train: np.ndarray,
    w_train: np.ndarray,
    X_val: pd.DataFrame,
    y_val: np.ndarray,
    num_classes: int,
    categorical_features: list[str],
    base_params: dict[str, Any],
    random_seed: int,
    output_dir: str,
) -> FoldTrainResult:
    from catboost import CatBoostClassifier, Pool

    params = dict(base_params)
    early_stopping_rounds = int(params.pop("early_stopping_rounds", 80))
    fold_seed = int(random_seed + fold_idx * 101 + 53)
    params.update({
        "loss_function": "MultiClass",
        "eval_metric": "MultiClass",
        "classes_count": int(num_classes),
        "random_seed": fold_seed,
        "verbose": 0,
    })

    tr_pool = Pool(X_train, label=y_train, weight=w_train, cat_features=categorical_features)
    va_pool = Pool(X_val, label=y_val, cat_features=categorical_features)

    clf = CatBoostClassifier(**params)
    clf.fit(tr_pool, eval_set=va_pool, early_stopping_rounds=early_stopping_rounds, verbose=False)

    best_iter = int(clf.get_best_iteration() or params.get("iterations", 2500))
    best_scores = clf.get_best_score().get("validation", {})
    best_loss = float(best_scores.get("MultiClass", float("nan")))

    model_path = get_model_file_path(output_dir, "cat", fold_idx)
    clf.save_model(model_path)

    val_probs = np.asarray(clf.predict_proba(va_pool), dtype=np.float64)
    gain_imp = np.asarray(clf.get_feature_importance(tr_pool), dtype=np.float64)
    split_imp = np.zeros_like(gain_imp)

    return FoldTrainResult(
        model_name="cat",
        fold_idx=fold_idx,
        model_path=model_path,
        best_iteration=best_iter,
        best_val_loss=best_loss,
        val_probs=val_probs,
        gain_importance=gain_imp,
        split_importance=split_imp,
    )


def train_single_fold_model(
    model_name: str,
    fold_idx: int,
    X_train: pd.DataFrame,
    y_train: np.ndarray,
    w_train: np.ndarray,
    X_val: pd.DataFrame,
    y_val: np.ndarray,
    num_classes: int,
    categorical_features: list[str],
    params: dict[str, Any],
    random_seed: int,
    output_dir: str,
) -> FoldTrainResult:
    if model_name in ("lgbm", "lgbm_et"):
        return _train_lightgbm_fold(
            model_name=model_name,
            fold_idx=fold_idx,
            X_train=X_train,
            y_train=y_train,
            w_train=w_train,
            X_val=X_val,
            y_val=y_val,
            num_classes=num_classes,
            categorical_features=categorical_features,
            base_params=params,
            random_seed=random_seed,
            output_dir=output_dir,
        )
    if model_name == "xgb":
        return _train_xgboost_fold(
            fold_idx=fold_idx,
            X_train=X_train,
            y_train=y_train,
            w_train=w_train,
            X_val=X_val,
            y_val=y_val,
            num_classes=num_classes,
            categorical_features=categorical_features,
            base_params=params,
            random_seed=random_seed,
            output_dir=output_dir,
        )
    if model_name == "cat":
        return _train_catboost_fold(
            fold_idx=fold_idx,
            X_train=X_train,
            y_train=y_train,
            w_train=w_train,
            X_val=X_val,
            y_val=y_val,
            num_classes=num_classes,
            categorical_features=categorical_features,
            base_params=params,
            random_seed=random_seed,
            output_dir=output_dir,
        )
    raise ValueError(f"지원하지 않는 모델: {model_name!r}")


def predict_single_saved_model(
    model_name: str,
    model_path: str,
    X: pd.DataFrame,
    categorical_features: list[str],
) -> np.ndarray:
    """저장된 단일 Fold 모델 파일을 로드해 (N, K) 확률 행렬을 반환합니다."""
    if model_name in ("lgbm", "lgbm_et"):
        import lightgbm as lgb

        booster = lgb.Booster(model_file=model_path)
        return np.asarray(booster.predict(X), dtype=np.float64)

    if model_name == "xgb":
        import xgboost as xgb

        booster = xgb.Booster()
        booster.load_model(model_path)
        X_xgb = _prepare_xgb_dataframe(X, categorical_features)
        dmat = xgb.DMatrix(X_xgb, enable_categorical=True)
        return np.asarray(booster.predict(dmat), dtype=np.float64)

    if model_name == "cat":
        from catboost import CatBoostClassifier, Pool

        clf = CatBoostClassifier()
        clf.load_model(model_path)
        pool = Pool(X, cat_features=categorical_features)
        return np.asarray(clf.predict_proba(pool), dtype=np.float64)

    raise ValueError(f"지원하지 않는 모델: {model_name!r}")

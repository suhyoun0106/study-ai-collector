"""
버전 1 앙상블 모델 하이퍼파라미터 및 컬럼 명세 설정 (config.py)

설계 기준: `앙상불코드.md`
  - 기본 실행 모드: `MODEL_MODE = "final"` (사후 정밀분석 105개 피처)
  - 기본 앙상블 구성: `DEFAULT_MODELS = ("lgbm",)` (5-Fold LightGBM 부스팅 트리 앙상블)
    * 선택 확장: `"lgbm_et"` (LightGBM Extra-Trees 변형), `"xgb"` (XGBoost), `"cat"` (CatBoost)
  - 실험 시 코드 로직 수정 없이 이 파일의 상수(또는 CLI 인자)만 변경하여 테스트할 수 있습니다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import os
import sys
from typing import Any

ML_DIR = os.path.dirname(os.path.abspath(__file__))


def _resolve_project_root(start_dir: str) -> str:
    """`src/ml/` 또는 `models/v1_final/<실험폴더>/ml/` 어디서 실행해도 프로젝트 루트를 자동 탐색합니다."""
    cur = os.path.abspath(start_dir)
    for _ in range(8):
        if os.path.isdir(os.path.join(cur, "src")) and os.path.isdir(os.path.join(cur, "data")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return os.path.abspath(os.path.join(start_dir, "..", ".."))


PROJECT_ROOT = _resolve_project_root(ML_DIR)
SRC_DIR = os.path.join(PROJECT_ROOT, "src")
CANONICAL_ML_DIR = os.path.join(SRC_DIR, "ml")
IS_EXPERIMENT_WORKSPACE = os.path.abspath(ML_DIR) != os.path.abspath(CANONICAL_ML_DIR)
EXPERIMENT_DIR = os.path.abspath(os.path.join(ML_DIR, "..")) if IS_EXPERIMENT_WORKSPACE else ""

if SRC_DIR not in sys.path:
    sys.path.append(SRC_DIR)

try:
    from labeler.class_schema import ACTIVITY_CLASSES_20, ACTIVITY_CLASSES_22, CLASS_INFO_MAP
except ImportError:
    ACTIVITY_CLASSES_20 = (
        "C1", "C2", "C3", "C4", "C6", "C7", "C8",
        "X1", "X2", "X3", "X4",
        "R1", "R2",
        "D1", "D2", "D3", "D4", "D5", "D6", "D8",
    )
    ACTIVITY_CLASSES_22 = ACTIVITY_CLASSES_20
    CLASS_INFO_MAP = {c: (c.lower(), c, "M0") for c in ACTIVITY_CLASSES_20}


# =====================================================================
# 1. 입출력 경로 설정
# =====================================================================
TRAINING_CSV_DIR = os.path.join(
    PROJECT_ROOT, "data", "4_ai_라벨링_완료", "_학습용_통합_CSV"
)
FINAL_CSV_PATH = os.path.join(TRAINING_CSV_DIR, "labeled_segments_final_all.csv")
LIVE_CSV_PATH = os.path.join(TRAINING_CSV_DIR, "labeled_segments_live_all.csv")

MODELS_ROOT_DIR = os.path.join(PROJECT_ROOT, "models")


def get_default_csv_path(mode: str) -> str:
    mode_norm = mode.strip().lower()
    if mode_norm == "final":
        return FINAL_CSV_PATH
    if mode_norm == "live":
        return LIVE_CSV_PATH
    raise ValueError(f"지원하지 않는 MODEL_MODE 입니다: {mode!r} ('final' 또는 'live')")


def get_default_output_dir(mode: str, tag: str = "v1") -> str:
    return os.path.join(MODELS_ROOT_DIR, f"{tag}_{mode.strip().lower()}")


def get_timestamped_output_dir(
    mode: str,
    tag: str = "v1",
    run_id: str | None = None,
) -> str:
    """실행마다 `models/v1_final/YYYYMMDD_HHMMSS/` 형태의 시간대별 하위 폴더를 생성합니다."""
    ts = run_id or datetime.now().strftime("%Y%m%d_%H%M%S")
    return os.path.join(get_default_output_dir(mode, tag=tag), ts)


# =====================================================================
# 2. 공식 창 그룹 범주형 어휘 (src/preprocessor/app_group_map.py 와 1:1 고정)
# =====================================================================
APP_GROUP_TAGS: tuple[str, ...] = (
    "IDE",
    "TERMINAL",
    "DOC",
    "SLIDE",
    "AI_APP",
    "PDF",
    "BROWSER",
    "MESSENGER",
    "OTT",
    "SYSTEM",
    "UNKNOWN",
)

CATEGORICAL_FEATURES: tuple[str, ...] = ("app_group_tag",)


# =====================================================================
# 3. 앙상블 학습 입력 피처 명세 (Live 86개 / Final 105개 = 86 + 19)
# =====================================================================

# [카테고리 1] 세그먼트 기본 · 앱 · 창 전환 (10개)
FEAT_CAT1_WINDOW_SEGMENT: tuple[str, ...] = (
    "segment_duration_sec",
    "app_group_tag",
    "is_fullscreen",
    "is_elevated_window",
    "is_window_hopping_segment",
    "brief_switch_cnt",
    "brief_switch_per_min",
    "window_switches_per_min",
    "brief_copy_in_other_win",
    "gate_long_offline_idle",
)

# [카테고리 2] 활성도 · 유휴(Idle) 기본 (2개)
FEAT_CAT2_ACTIVITY_IDLE: tuple[str, ...] = (
    "active_sec_ratio",
    "max_idle_gap_sec",
)

# [카테고리 3] 키보드 타이핑 리듬 · 패턴 (20개)
FEAT_CAT3_KEYBOARD: tuple[str, ...] = (
    "kpm",
    "active_only_kpm",
    "hold_mean_ms",
    "hold_p90_ms",
    "flight_mean_ms",
    "flight_std_ms",
    "rollover_ratio",
    "del_ratio",
    "del_burst_per_min",
    "enter_per_min",
    "chars_per_enter",
    "post_enter_scroll_drag_flag",
    "korean_key_ratio",
    "code_sym_ratio",
    "arrow_per_min",
    "space_per_min",
    "primary_copy_per_min",
    "primary_paste_per_min",
    "primary_save_per_min",
    "primary_shortcut_per_min",
)

# [카테고리 4] 마우스 이동 · 클릭 · 드래그 (11개)
FEAT_CAT4_MOUSE: tuple[str, ...] = (
    "stroke_per_min",
    "mouse_path_px_per_min",
    "stroke_straightness",
    "stroke_jitter_ratio",
    "stroke_jerk_mean",
    "pure_click_per_min",
    "right_click_per_min",
    "phys_drag_per_min",
    "phys_drag_px_per_min",
    "click_hold_mean_ms",
    "click_overshoot_ratio",
)

# [카테고리 5] 스크롤 · 커서 · 읽기/편집 신호 (12개)
FEAT_CAT5_SCROLL_READING: tuple[str, ...] = (
    "active_down_scroll_px_per_min",
    "active_up_scroll_px_per_min",
    "up_scroll_ratio",
    "momentum_scroll_ratio",
    "scroll_interval_median_ms",
    "ibeam_cursor_ratio",
    "ibeam_dwell_sec_ratio",
    "text_z_sweep_per_min",
    "pointing_hand_ratio",
    "estimated_page_tab_moves_per_min",
    "max_selected_text_len",
    "is_doc_edited",
)

# [카테고리 6] 시스템 리소스 · 미디어 · 클립보드 (11개 — audio/media NaN 보존 필수)
FEAT_CAT6_SYSTEM_MEDIA: tuple[str, ...] = (
    "sys_cpu_pct_mean",
    "front_cpu_pct_mean",
    "term_cpu_pct_max",
    "gpu_util_pct_mean",
    "ram_used_pct_mean",
    "sys_dynamic_load_on",
    "video_decoder_on",
    "audio_output_on",
    "media_audio_video_on",
    "localhost_port_on",
    "clipboard_change_per_min",
)

# [카테고리 7] 과거 문맥 · 시계열 추세 (20개)
FEAT_CAT7_PAST_CONTEXT: tuple[str, ...] = (
    "prev60_kpm",
    "prev60_hold_mean_ms",
    "prev60_active_sec_ratio",
    "prev60_scroll_px_per_min",
    "prev60_click_per_min",
    "prev60_app_switches_per_min",
    "prev60_work_app_ratio",
    "prev60_copy_paste_per_min",
    "sec_since_work_app",
    "sec_since_ai_app_send",
    "prev_15m_work_active_ratio",
    "same_app_dwell_sec",
    "continuous_media_no_input_sec",
    "media_toggle_cnt_5m",
    "idle_run_so_far_sec",
    "pre_idle_60s_kpm",
    "hold_kpm_slope_5m",
    "kpm_slope_5m",
    "hold_slope_5m",
    "prev_5m_max_kpm",
)

# [카테고리 8] 미래 문맥 · 유휴 복귀 — Final 모드 전용 (19개)
FEAT_CAT8_FUTURE_CONTEXT: tuple[str, ...] = (
    "next60_kpm",
    "next60_hold_mean_ms",
    "next60_active_sec_ratio",
    "next60_scroll_px_per_min",
    "next60_click_per_min",
    "next60_app_switches_per_min",
    "next60_work_app_ratio",
    "next60_copy_paste_per_min",
    "return_to_work_within_5m",
    "return_to_work_within_10m",
    "converged_paste_within_5m",
    "media_typing_alternation_10m",
    "next_5m_max_kpm",
    "total_idle_run_sec",
    "resume_3s_immediate",
    "post_idle_60s_kpm",
    "post_idle_left_work_app",
    "post_idle_mouse_first_flag",
    "post_idle_mouse_jitter",
)

LIVE_FEATURES_86: tuple[str, ...] = (
    FEAT_CAT1_WINDOW_SEGMENT
    + FEAT_CAT2_ACTIVITY_IDLE
    + FEAT_CAT3_KEYBOARD
    + FEAT_CAT4_MOUSE
    + FEAT_CAT5_SCROLL_READING
    + FEAT_CAT6_SYSTEM_MEDIA
    + FEAT_CAT7_PAST_CONTEXT
)

FINAL_FEATURES_105: tuple[str, ...] = LIVE_FEATURES_86 + FEAT_CAT8_FUTURE_CONTEXT

assert len(LIVE_FEATURES_86) == 86, f"Live 피처 개수 오류: {len(LIVE_FEATURES_86)}"
assert len(FINAL_FEATURES_105) == 105, f"Final 피처 개수 오류: {len(FINAL_FEATURES_105)}"

FEATURE_CATEGORY_MAP: dict[str, str] = {}
for _cat_label, _cols in (
    ("1_창_세그먼트", FEAT_CAT1_WINDOW_SEGMENT),
    ("2_활성_유휴", FEAT_CAT2_ACTIVITY_IDLE),
    ("3_키보드", FEAT_CAT3_KEYBOARD),
    ("4_마우스", FEAT_CAT4_MOUSE),
    ("5_스크롤_읽기", FEAT_CAT5_SCROLL_READING),
    ("6_시스템_미디어", FEAT_CAT6_SYSTEM_MEDIA),
    ("7_과거문맥", FEAT_CAT7_PAST_CONTEXT),
    ("8_미래문맥_Final", FEAT_CAT8_FUTURE_CONTEXT),
):
    for _c in _cols:
        FEATURE_CATEGORY_MAP[_c] = _cat_label


# =====================================================================
# 4. 학습 입력 절대 금지 컬럼 (데이터 누수 및 과적합 원천 차단용)
# =====================================================================
FORBIDDEN_PREFIXES: tuple[str, ...] = (
    "teacher_",
    "stage1_",
)

FORBIDDEN_EXACT_COLUMNS: frozenset[str] = frozenset({
    # 식별자 · 시간 · 특정 앱 원명 (6개)
    "session_id",
    "segment_idx",
    "seg_start_sec",
    "seg_end_sec",
    "app_id",
    "app_name",
    # 타겟 · 가중치 · 검수 메모 (3개)
    "activity_class",
    "sample_weight",
    "uncertain_reason",
    # 참여자/라벨링 출처 누수 컬럼 (4개)
    "subject_nickname",
    "is_setup_test",
    "label_source",
    "ai_confidence",
})


# =====================================================================
# 5. 대분류 매핑 (본업 몰입 / 작업 준비·처리 대기 / 이탈·산만 — docs/04_집중도_분석.md 연동)
# =====================================================================
STUDY_CLASSES: frozenset[str] = frozenset({
    "C1", "C2", "C3", "C4", "C6", "C7", "C8",
    "X1", "X2", "X3", "X4",
})
PREP_CLASSES: frozenset[str] = frozenset({"R1", "R2"})
DISTRACT_CLASSES: frozenset[str] = frozenset({
    "D1", "D2", "D3", "D4", "D5", "D6", "D8",
})


def get_class_ko_name(cls_code: str) -> str:
    info = CLASS_INFO_MAP.get(cls_code)
    if info and len(info) >= 2:
        return f"{cls_code} ({info[1]})"
    return cls_code


def get_macro_group(cls_code: str) -> str:
    if cls_code in STUDY_CLASSES:
        return "Study"
    if cls_code in PREP_CLASSES:
        return "Prep"
    return "Distract"


# =====================================================================
# 6. 변경 가능한 하이퍼파라미터 기본값 (CONFIG)
# =====================================================================

# [데이터 · 버전 · 불균형 기본값]
DEFAULT_MODEL_MODE: str = "final"  # "final" (105피처) 또는 "live" (86피처)
V1_EXCLUDE_CLASSES: tuple[str, ...] = ("X1", "X2", "X3", "C3", "C7")
N_SPLITS: int = 5
RANDOM_SEED: int = 42

# 방법 1: 완화된 클래스 가중치 (0.0=미적용, 0.5=제곱근 완화 권장, 1.0=완전 balanced)
IMBALANCE_ALPHA: float = 0.50
USE_CSV_SAMPLE_WEIGHT: bool = True

# 방법 2: OOF 예측 확률 후처리 계수(m_c) 최적화
ENABLE_POSTPROC_TUNE: bool = True
POSTPROC_BOUNDS: tuple[float, float] = (0.50, 2.50)
POSTPROC_SHRINKAGE: float = 0.05  # 1.0 방향으로 미세 정규화하여 소수 클래스 과적합 억제

# 물리 피처 자립도 향상용 app_group_tag 드롭아웃 (0.0=미적용, 0.05~0.10 선택 실험 가능)
APP_GROUP_DROPOUT_RATE: float = 0.0

# 기본 앙상블 구성:
#   - xgboost, catboost 설치 환경에서는 검증된 3종 이종 부스팅 앙상블 ("lgbm", "xgb", "cat") 자동 활성화
#   - 미설치 경량 환경에서는 설치된 부스터만 자동 선택
def _detect_default_active_models() -> tuple[str, ...]:
    import importlib.util

    models = ["lgbm"]
    if importlib.util.find_spec("xgboost") is not None:
        models.append("xgb")
    if importlib.util.find_spec("catboost") is not None:
        models.append("cat")
    return tuple(models)


DEFAULT_ACTIVE_MODELS: tuple[str, ...] = _detect_default_active_models()

# 20분 균등 블록 분할 및 경계 격리(Purge) 기본값
MAX_BLOCK_SEGMENTS: int = 40          # 20분 (30초 × 40)
MIN_SPLIT_SESSION_SEGMENTS: int = 60  # 30분 이상 긴 세션만 균등 분할 (자투리 방지)
PURGE_GAP_SEGMENTS: int = 6           # 블록 경계 ±180초(6세그먼트) 격리 버퍼 (문맥 누수 차단)
ENABLE_TEMPORAL_SMOOTHING: bool = True

DEFAULT_ENSEMBLE_WEIGHTS: dict[str, float] = {
    "lgbm": 0.50,
    "lgbm_et": 0.30,
    "xgb": 0.30,
    "cat": 0.25,
}
AUTO_TUNE_ENSEMBLE_WEIGHTS: bool = True

# [LightGBM 주력 모델 하이퍼파라미터 — ~5,000행 과적합 방지 세팅]
LGBM_PARAMS: dict[str, Any] = {
    "objective": "multiclass",
    "metric": "multi_logloss",
    "boosting_type": "gbdt",
    "n_estimators": 2000,
    "learning_rate": 0.03,
    "num_leaves": 23,
    "max_depth": 6,
    "min_child_samples": 15,
    "subsample": 0.80,
    "subsample_freq": 1,
    "colsample_bytree": 0.75,
    "reg_alpha": 0.50,
    "reg_lambda": 2.00,
    "early_stopping_rounds": 80,
    "n_jobs": -1,
    "verbose": -1,
}

# [LightGBM 보조 변형 (Extra-Trees 모드) — 랜덤 분할점으로 분산 감소, lightgbm만으로 이종 앙상블 가능]
LGBM_ET_PARAMS: dict[str, Any] = {
    "objective": "multiclass",
    "metric": "multi_logloss",
    "boosting_type": "gbdt",
    "extra_trees": True,
    "n_estimators": 2200,
    "learning_rate": 0.03,
    "num_leaves": 31,
    "max_depth": 7,
    "min_child_samples": 12,
    "subsample": 0.80,
    "subsample_freq": 1,
    "colsample_bytree": 0.65,
    "reg_alpha": 0.30,
    "reg_lambda": 2.50,
    "early_stopping_rounds": 80,
    "n_jobs": -1,
    "verbose": -1,
}

# [선택 확장용: XGBoost 하이퍼파라미터]
XGB_PARAMS: dict[str, Any] = {
    "objective": "multi:softprob",
    "eval_metric": "mlogloss",
    "n_estimators": 2000,
    "learning_rate": 0.03,
    "max_depth": 5,
    "min_child_weight": 5.0,
    "subsample": 0.80,
    "colsample_bytree": 0.75,
    "reg_alpha": 0.50,
    "reg_lambda": 2.00,
    "tree_method": "hist",
    "early_stopping_rounds": 80,
    "n_jobs": -1,
}

# [선택 확장용: CatBoost 하이퍼파라미터]
CAT_PARAMS: dict[str, Any] = {
    "loss_function": "MultiClass",
    "eval_metric": "MultiClass",
    "iterations": 2500,
    "learning_rate": 0.04,
    "depth": 6,
    "l2_leaf_reg": 5.0,
    "random_strength": 1.0,
    "early_stopping_rounds": 80,
    "verbose": 0,
}


@dataclass
class TrainConfig:
    """실행 시점 설정 스냅샷 (CLI 오버라이드 및 meta_bundle.json 직렬화용)."""

    model_mode: str = DEFAULT_MODEL_MODE
    csv_path: str = ""
    output_dir: str = ""
    exclude_classes: tuple[str, ...] = V1_EXCLUDE_CLASSES
    active_models: tuple[str, ...] = DEFAULT_ACTIVE_MODELS
    n_splits: int = N_SPLITS
    random_seed: int = RANDOM_SEED
    imbalance_alpha: float = IMBALANCE_ALPHA
    use_csv_sample_weight: bool = USE_CSV_SAMPLE_WEIGHT
    enable_postproc_tune: bool = ENABLE_POSTPROC_TUNE
    postproc_bounds: tuple[float, float] = POSTPROC_BOUNDS
    postproc_shrinkage: float = POSTPROC_SHRINKAGE
    app_group_dropout_rate: float = APP_GROUP_DROPOUT_RATE
    auto_tune_ensemble_weights: bool = AUTO_TUNE_ENSEMBLE_WEIGHTS
    lgbm_params: dict[str, Any] = field(default_factory=lambda: dict(LGBM_PARAMS))
    lgbm_et_params: dict[str, Any] = field(default_factory=lambda: dict(LGBM_ET_PARAMS))
    xgb_params: dict[str, Any] = field(default_factory=lambda: dict(XGB_PARAMS))
    cat_params: dict[str, Any] = field(default_factory=lambda: dict(CAT_PARAMS))

    def __post_init__(self) -> None:
        self.model_mode = self.model_mode.strip().lower()
        if not self.csv_path:
            self.csv_path = get_default_csv_path(self.model_mode)
        if not self.output_dir:
            if IS_EXPERIMENT_WORKSPACE and EXPERIMENT_DIR:
                self.output_dir = EXPERIMENT_DIR
            else:
                self.output_dir = get_timestamped_output_dir(self.model_mode)

    @property
    def feature_names(self) -> tuple[str, ...]:
        return FINAL_FEATURES_105 if self.model_mode == "final" else LIVE_FEATURES_86

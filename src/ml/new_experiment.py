#!/usr/bin/env python3
"""
================================================================================
🧪 앙상블 실험 작업공간 생성 / 확정 도구 (new_experiment.py)
================================================================================

사용법:
  1) 새 실험 작업공간 생성 (원본 `src/ml/*.py`를 `models/v1_final/YYYYMMDD_HHMMSS_<이름>/ml/`로 복사):
     /opt/miniconda3/envs/ML1/bin/python src/ml/new_experiment.py --name d2_features

  2) 이전 실험 폴더를 이어받아 새 실험 작업공간 생성:
     /opt/miniconda3/envs/ML1/bin/python src/ml/new_experiment.py --name d2_smooth --from models/v1_final/20261207_170000_d2_features

  3) 실험이 성공해서 `src/ml/`로 본반영(확정)할 때:
     /opt/miniconda3/envs/ML1/bin/python src/ml/new_experiment.py --promote models/v1_final/20261207_170000_d2_features
"""

from __future__ import annotations

import argparse
from datetime import datetime
import os
import re
import shutil
import sys

ML_DIR = os.path.dirname(os.path.abspath(__file__))
PARENT_DIR = os.path.abspath(os.path.join(ML_DIR, ".."))
if PARENT_DIR not in sys.path:
    sys.path.insert(0, PARENT_DIR)

from ml.config import (
    CANONICAL_ML_DIR,
    DEFAULT_MODEL_MODE,
    PROJECT_ROOT,
    get_default_output_dir,
)


def _sanitize_name(name: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z가-힣_\-]+", "_", name.strip()).strip("_")
    return cleaned[:48]


def _copy_py_files(src_dir: str, dst_dir: str) -> list[str]:
    os.makedirs(dst_dir, exist_ok=True)
    copied: list[str] = []
    for fname in sorted(os.listdir(src_dir)):
        if fname.endswith(".py"):
            shutil.copy2(os.path.join(src_dir, fname), os.path.join(dst_dir, fname))
            copied.append(fname)
    return copied


def create_experiment_workspace(
    mode: str = DEFAULT_MODEL_MODE,
    name: str = "",
    from_dir: str = "",
) -> str:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = f"_{_sanitize_name(name)}" if name.strip() else ""
    base_dir = get_default_output_dir(mode)
    exp_dir = os.path.join(base_dir, f"{ts}{suffix}")
    dst_ml_dir = os.path.join(exp_dir, "ml")

    if from_dir:
        cand = os.path.abspath(from_dir)
        src_ml_dir = os.path.join(cand, "ml") if os.path.isdir(os.path.join(cand, "ml")) else cand
    else:
        src_ml_dir = CANONICAL_ML_DIR

    if not os.path.isdir(src_ml_dir):
        raise FileNotFoundError(f"복사할 ml 코드 폴더를 찾을 수 없습니다: {src_ml_dir}")

    copied = _copy_py_files(src_ml_dir, dst_ml_dir)

    print("=" * 78)
    print("🧪 새 실험 작업공간 생성 완료")
    print("=" * 78)
    print(f"  • 실험 폴더 : {exp_dir}")
    print(f"  • 코드 위치 : {dst_ml_dir} ({len(copied)}개 파일 복사)")
    print(f"  • 복사 원본 : {src_ml_dir}")
    print("\n▶ 이제 아래 폴더의 코드를 수정한 뒤 학습을 실행하면 결과도 같은 폴더에 저장됩니다:")
    rel_train = os.path.relpath(os.path.join(dst_ml_dir, "train_ensemble.py"), PROJECT_ROOT)
    print(f'  /opt/miniconda3/envs/ML1/bin/python "{rel_train}"')
    print("=" * 78)
    return exp_dir


def promote_experiment_to_src(exp_path: str) -> None:
    cand = os.path.abspath(exp_path)
    src_ml_dir = os.path.join(cand, "ml") if os.path.isdir(os.path.join(cand, "ml")) else cand
    if not os.path.isdir(src_ml_dir):
        raise FileNotFoundError(f"확정할 실험의 ml 폴더를 찾을 수 없습니다: {src_ml_dir}")
    if os.path.abspath(src_ml_dir) == os.path.abspath(CANONICAL_ML_DIR):
        raise ValueError("원본 src/ml 자기 자신으로 복사할 수 없습니다.")

    copied = _copy_py_files(src_ml_dir, CANONICAL_ML_DIR)
    print("=" * 78)
    print("✅ 실험 코드 -> 원본 src/ml 본반영 완료")
    print("=" * 78)
    print(f"  • 반영 원본 : {src_ml_dir}")
    print(f"  • 반영 대상 : {CANONICAL_ML_DIR}")
    print(f"  • 반영 파일 : {', '.join(copied)}")
    print("=" * 78)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="models/v1_final 아래 독립 실험 작업공간 생성 및 확정 도구")
    p.add_argument("--mode", choices=("final", "live"), default=DEFAULT_MODEL_MODE, help="기본값: final")
    p.add_argument("--name", default="", help="실험 이름 태그 (예: d2_features, smooth_v1)")
    p.add_argument("--from", dest="from_dir", default="", help="이전 실험 폴더에서 이어서 복사할 경로")
    p.add_argument("--promote", default="", help="성공한 실험 폴더의 ml/*.py를 원본 src/ml로 본반영")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.promote:
        promote_experiment_to_src(args.promote)
    else:
        create_experiment_workspace(mode=args.mode, name=args.name, from_dir=args.from_dir)


if __name__ == "__main__":
    main()

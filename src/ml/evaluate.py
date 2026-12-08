"""
Macro-F1 중심 검증 리포트, 혼동행렬(PNG + HTML) 및 피처 중요도 산출 모듈 (evaluate.py)

`앙상불코드.md` §1 방법 3 및 §5 구현:
  - 핵심 지표: `Macro-F1` (전체 활성 행 기준 + `sample_weight == 1.0` 고확신 행 기준 병기)
  - 보조 지표: `Weighted-F1`, `Balanced Accuracy`, `Accuracy`, `Top-3 Accuracy`, `3단 대분류 Macro-F1`
  - 산출 파일:
      1) `cv_metrics_summary.json`
      2) `per_class_report.csv` (주요 오답 혼동 Top-2 클래스 포함)
      3) `feature_importance_all.csv` / `feature_importance_top30.csv`
      4) `confusion_matrix.png` (matplotlib 설치 시 자동 생성)
      5) `evaluation_report.html` (브라우저/VS Code에서 뷰어 제약 없이 즉시 열리는 시각 대시보드)
"""

from __future__ import annotations

from html import escape as html_escape
import os
from typing import Any

import numpy as np
import pandas as pd
from sklearn.metrics import (
    accuracy_score,
    balanced_accuracy_score,
    confusion_matrix,
    f1_score,
    precision_recall_fscore_support,
)

from ml.config import (
    FEATURE_CATEGORY_MAP,
    get_class_ko_name,
    get_macro_group,
)
from ml.imbalance import compute_multiclass_logloss


def compute_top_k_accuracy(y_true: np.ndarray, probs: np.ndarray, k: int = 3) -> float:
    k_eff = min(k, probs.shape[1])
    top_k_idx = np.argsort(probs, axis=1)[:, -k_eff:]
    hits = np.any(top_k_idx == y_true.reshape(-1, 1), axis=1)
    return float(np.mean(hits))


def compute_macro_group_f1(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    class_names: list[str],
) -> float:
    """Study(본업 몰입) / Prep(작업 준비) / Distract(이탈·산만) 3단 대분류 기준 Macro-F1."""
    group_map = {"Study": 0, "Prep": 1, "Distract": 2}
    idx_to_grp = np.array([group_map[get_macro_group(c)] for c in class_names], dtype=np.int32)
    g_true = idx_to_grp[y_true]
    g_pred = idx_to_grp[y_pred]
    return float(f1_score(g_true, g_pred, average="macro", zero_division=0))


def compute_overall_metrics(
    y_true: np.ndarray,
    probs: np.ndarray,
    sample_weights: np.ndarray,
    class_names: list[str],
) -> dict[str, float]:
    y_pred = np.argmax(probs, axis=1)
    labels = np.arange(len(class_names))

    macro_f1 = float(f1_score(y_true, y_pred, labels=labels, average="macro", zero_division=0))
    weighted_f1 = float(f1_score(y_true, y_pred, labels=labels, average="weighted", zero_division=0))
    bal_acc = float(balanced_accuracy_score(y_true, y_pred))
    acc = float(accuracy_score(y_true, y_pred))
    top3_acc = compute_top_k_accuracy(y_true, probs, k=3)
    logloss = compute_multiclass_logloss(y_true, probs)
    macro_3group_f1 = compute_macro_group_f1(y_true, y_pred, class_names)

    # 고확신 확정 구간(sample_weight >= 0.99) 전용 Macro-F1 병기
    high_conf_mask = sample_weights >= 0.99
    if int(high_conf_mask.sum()) > 0:
        present_hc = np.unique(y_true[high_conf_mask])
        hc_macro_f1 = float(
            f1_score(
                y_true[high_conf_mask],
                y_pred[high_conf_mask],
                labels=present_hc,
                average="macro",
                zero_division=0,
            )
        )
    else:
        hc_macro_f1 = macro_f1

    return {
        "macro_f1": round(macro_f1, 5),
        "high_conf_macro_f1": round(hc_macro_f1, 5),
        "weighted_f1": round(weighted_f1, 5),
        "balanced_accuracy": round(bal_acc, 5),
        "accuracy": round(acc, 5),
        "top3_accuracy": round(top3_acc, 5),
        "macro_3group_f1": round(macro_3group_f1, 5),
        "multi_logloss": round(logloss, 5),
    }


def build_per_class_report(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    session_ids: np.ndarray,
    class_names: list[str],
    class_multipliers: np.ndarray,
) -> tuple[pd.DataFrame, np.ndarray]:
    """클래스별 정밀도·재현율·F1 및 가장 많이 헷갈린 오답 Top-2 클래스를 집계합니다."""
    labels = np.arange(len(class_names))
    prec, rec, f1, support = precision_recall_fscore_support(
        y_true, y_pred, labels=labels, zero_division=0
    )
    cm = confusion_matrix(y_true, y_pred, labels=labels)

    rows: list[dict[str, Any]] = []
    for i, cls_code in enumerate(class_names):
        cls_mask = y_true == i
        n_sess = int(len(set(session_ids[cls_mask]))) if np.any(cls_mask) else 0

        # 자기 자신(정답)을 제외한 오답 분포 상위 2개 추출
        err_counts = cm[i].copy()
        err_counts[i] = 0
        top_err_idx = np.argsort(err_counts)[::-1]
        conf_strs: list[str] = []
        for j in top_err_idx[:2]:
            if err_counts[j] > 0:
                conf_strs.append(f"{class_names[j]}({int(err_counts[j])}건)")

        rows.append({
            "class": cls_code,
            "class_ko": get_class_ko_name(cls_code),
            "macro_group": get_macro_group(cls_code),
            "support_rows": int(support[i]),
            "sessions": n_sess,
            "precision": round(float(prec[i]), 4),
            "recall": round(float(rec[i]), 4),
            "f1": round(float(f1[i]), 4),
            "postproc_multiplier": round(float(class_multipliers[i]), 4),
            "top_confusions": ", ".join(conf_strs) if conf_strs else "-",
        })

    report_df = pd.DataFrame(rows)
    return report_df, cm


def build_feature_importance_df(
    feature_names: list[str],
    gain_by_model: dict[str, np.ndarray],
    split_by_model: dict[str, np.ndarray],
    ensemble_weights: dict[str, float],
) -> pd.DataFrame:
    """앙상블 가중치 기준으로 정규화된 Gain / Split 피처 중요도 표를 생성합니다."""
    n_feat = len(feature_names)
    blended_gain_pct = np.zeros(n_feat, dtype=np.float64)
    blended_split = np.zeros(n_feat, dtype=np.float64)

    total_w = sum(max(0.0, float(ensemble_weights.get(m, 1.0))) for m in gain_by_model)
    if total_w <= 0:
        total_w = float(len(gain_by_model))

    for m_name, raw_gain in gain_by_model.items():
        w = max(0.0, float(ensemble_weights.get(m_name, 1.0))) / total_w
        g_sum = float(np.sum(raw_gain))
        norm_gain = (100.0 * raw_gain / g_sum) if g_sum > 0 else np.zeros(n_feat)
        blended_gain_pct += w * norm_gain
        blended_split += w * split_by_model.get(m_name, np.zeros(n_feat))

    df_imp = pd.DataFrame({
        "feature": feature_names,
        "category": [FEATURE_CATEGORY_MAP.get(f, "기타") for f in feature_names],
        "gain_pct": np.round(blended_gain_pct, 4),
        "avg_splits": np.round(blended_split, 2),
    })
    df_imp = df_imp.sort_values("gain_pct", ascending=False).reset_index(drop=True)
    df_imp.insert(0, "rank", np.arange(1, len(df_imp) + 1))
    return df_imp


def save_confusion_matrix_png(
    cm: np.ndarray,
    class_names: list[str],
    out_png_path: str,
    title: str,
) -> bool:
    """matplotlib이 설치되어 있을 때 행 정규화(%) + 건수 병기 혼동행렬 PNG를 저장합니다."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return False

    # macOS 한글 폰트 자동 설정 (없으면 영문 코드로 안전 폴백)
    plt.rcParams["axes.unicode_minus"] = False
    for font_cand in ("AppleGothic", "Apple SD Gothic Neo", "Malgun Gothic", "NanumGothic"):
        plt.rcParams["font.family"] = font_cand
        break

    row_sums = cm.sum(axis=1, keepdims=True)
    cm_pct = np.where(row_sums > 0, 100.0 * cm / np.maximum(row_sums, 1), 0.0)

    n = len(class_names)
    fig_size = max(10, int(n * 0.68))
    fig, ax = plt.subplots(figsize=(fig_size, fig_size - 1), dpi=160)
    im = ax.imshow(cm_pct, cmap="Blues", vmin=0.0, vmax=100.0)

    ax.set_xticks(np.arange(n))
    ax.set_yticks(np.arange(n))
    ax.set_xticklabels(class_names, rotation=45, ha="right", fontsize=9)
    ax.set_yticklabels([get_class_ko_name(c) for c in class_names], fontsize=8.5)
    ax.set_xlabel("Predicted Class", fontsize=11, fontweight="bold")
    ax.set_ylabel("True Class", fontsize=11, fontweight="bold")
    ax.set_title(title, fontsize=12, fontweight="bold", pad=12)

    for i in range(n):
        for j in range(n):
            cnt = int(cm[i, j])
            if cnt == 0:
                continue
            pct = cm_pct[i, j]
            txt_color = "white" if pct >= 50.0 else "#0f172a"
            label = f"{pct:.0f}%\n({cnt})" if pct >= 8.0 or i == j else f"{cnt}"
            ax.text(j, i, label, ha="center", va="center", color=txt_color, fontsize=7.2)

    fig.colorbar(im, ax=ax, fraction=0.046, pad=0.04, label="Recall (%)")
    fig.tight_layout()
    fig.savefig(out_png_path)
    plt.close(fig)
    return True


def save_interactive_html_report(
    out_html_path: str,
    model_mode: str,
    comparison_metrics: dict[str, dict[str, float]],
    per_class_df: pd.DataFrame,
    cm: np.ndarray,
    class_names: list[str],
    feat_imp_df: pd.DataFrame,
    filter_summary: dict[str, Any],
) -> None:
    """외부 뷰어 없이 브라우저에서 모든 차트와 혼동행렬을 바로 확인할 수 있는 HTML 리포트."""
    row_sums = cm.sum(axis=1, keepdims=True)
    cm_pct = np.where(row_sums > 0, 100.0 * cm / np.maximum(row_sums, 1), 0.0)

    # 1) 모델별 비교 행
    comp_rows_html = []
    for stage_name, m in comparison_metrics.items():
        is_final = "최종" in stage_name
        tr_style = ' style="background:#ecfdf5;font-weight:700;"' if is_final else ""
        comp_rows_html.append(
            f"<tr{tr_style}>"
            f"<td>{html_escape(stage_name)}</td>"
            f"<td>{m['macro_f1']:.4f}</td>"
            f"<td>{m['high_conf_macro_f1']:.4f}</td>"
            f"<td>{m['weighted_f1']:.4f}</td>"
            f"<td>{m['top3_accuracy']:.4f}</td>"
            f"<td>{m['macro_3group_f1']:.4f}</td>"
            f"<td>{m['multi_logloss']:.4f}</td>"
            f"</tr>"
        )

    # 2) 클래스별 성능 막대 표
    cls_rows_html = []
    for _, r in per_class_df.iterrows():
        f1_val = float(r["f1"])
        bar_w = max(2, int(round(f1_val * 100)))
        bar_color = "#10b981" if f1_val >= 0.75 else ("#f59e0b" if f1_val >= 0.55 else "#ef4444")
        cls_rows_html.append(
            f"<tr>"
            f"<td><b>{html_escape(str(r['class_ko']))}</b></td>"
            f"<td>{html_escape(str(r['macro_group']))}</td>"
            f"<td style='text-align:right'>{int(r['support_rows'])}</td>"
            f"<td style='text-align:right'>{int(r['sessions'])}</td>"
            f"<td style='text-align:right'>{float(r['precision']):.3f}</td>"
            f"<td style='text-align:right'>{float(r['recall']):.3f}</td>"
            f"<td><div style='display:flex;align-items:center;gap:8px;'>"
            f"<div style='width:110px;background:#e2e8f0;border-radius:4px;height:12px;'>"
            f"<div style='width:{bar_w}%;background:{bar_color};height:12px;border-radius:4px;'></div></div>"
            f"<b>{f1_val:.3f}</b></div></td>"
            f"<td style='text-align:right'>{float(r['postproc_multiplier']):.2f}x</td>"
            f"<td style='color:#64748b;font-size:12px'>{html_escape(str(r['top_confusions']))}</td>"
            f"</tr>"
        )

    # 3) 혼동행렬 히트맵 테이블
    cm_hdr = "".join(f"<th>{html_escape(c)}</th>" for c in class_names)
    cm_body_rows = []
    for i, c_true in enumerate(class_names):
        cells = [f"<td style='text-align:left;font-weight:600;white-space:nowrap'>{html_escape(get_class_ko_name(c_true))}</td>"]
        for j in range(len(class_names)):
            cnt = int(cm[i, j])
            pct = float(cm_pct[i, j])
            if cnt == 0:
                cells.append("<td style='color:#cbd5e1'>·</td>")
            else:
                alpha = min(0.88, max(0.10, pct / 100.0))
                bg = f"rgba(37, 99, 235, {alpha:.2f})" if i == j else f"rgba(239, 68, 68, {min(0.75, alpha):.2f})"
                fg = "#ffffff" if pct >= 48.0 else "#0f172a"
                cells.append(
                    f"<td title='실제 {c_true} → 예측 {class_names[j]}: {cnt}건 ({pct:.1f}%)' "
                    f"style='background:{bg};color:{fg};font-size:11px;line-height:1.2'>"
                    f"<b>{pct:.0f}%</b><br><span style='font-size:10px'>({cnt})</span></td>"
                )
        cm_body_rows.append("<tr>" + "".join(cells) + "</tr>")

    # 4) 상위 30개 피처 중요도 막대
    top30 = feat_imp_df.head(30)
    max_gain = max(float(top30["gain_pct"].max()), 1e-6) if len(top30) > 0 else 1.0
    fi_rows_html = []
    for _, r in top30.iterrows():
        g = float(r["gain_pct"])
        w_pct = max(2, int(round(100.0 * g / max_gain)))
        is_future = "Final" in str(r["category"])
        bar_c = "#7c3aed" if is_future else "#2563eb"
        fi_rows_html.append(
            f"<tr>"
            f"<td style='text-align:center'>{int(r['rank'])}</td>"
            f"<td><code>{html_escape(str(r['feature']))}</code></td>"
            f"<td>{html_escape(str(r['category']))}</td>"
            f"<td><div style='display:flex;align-items:center;gap:8px;'>"
            f"<div style='width:180px;background:#e2e8f0;border-radius:4px;height:12px;'>"
            f"<div style='width:{w_pct}%;background:{bar_c};height:12px;border-radius:4px;'></div></div>"
            f"<b>{g:.2f}%</b></div></td>"
            f"<td style='text-align:right'>{float(r['avg_splits']):.1f}</td>"
            f"</tr>"
        )

    html = f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<title>Focus Analysis API — 버전 1 ({model_mode.upper()}) 앙상블 성능 리포트</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", sans-serif; margin: 28px; background: #f8fafc; color: #0f172a; }}
  h1 {{ margin-bottom: 6px; font-size: 22px; }}
  h2 {{ margin-top: 30px; font-size: 17px; border-left: 4px solid #2563eb; padding-left: 10px; }}
  .meta {{ color: #475569; font-size: 13px; margin-bottom: 20px; }}
  .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 18px; margin-bottom: 22px; box-shadow: 0 1px 3px rgba(0,0,0,0.03); overflow-x: auto; }}
  table {{ border-collapse: collapse; width: 100%; font-size: 13px; }}
  th, td {{ border: 1px solid #e2e8f0; padding: 7px 9px; text-align: center; }}
  th {{ background: #1e293b; color: #fff; font-weight: 600; }}
  code {{ background: #f1f5f9; padding: 2px 5px; border-radius: 4px; font-size: 12px; }}
</style>
</head>
<body>
  <h1>Focus Analysis API — 버전 1 ({html_escape(model_mode.upper())}) 앙상블 검증 리포트</h1>
  <div class="meta">
    활성 학습 행: <b>{filter_summary['active_rows']:,}행</b> ({filter_summary['active_sessions']}개 세션) |
    입력 피처: <b>{filter_summary['num_features']}개</b> |
    활성 클래스: <b>{filter_summary['num_active_classes']}종</b> |
    제외 행: <code>sample_weight=0</code> {filter_summary['dropped_zero_weight_rows']}행,
    <code>V1 제외 클래스</code> {filter_summary['dropped_excluded_class_rows']}행 |
    보존된 오디오 <code>NaN</code>: {filter_summary['preserved_audio_nan_rows']:,}행
  </div>

  <h2>1. 모델 · 후처리 단계별 OOF 교차검증 비교 (StratifiedGroupKFold)</h2>
  <div class="card">
    <table>
      <thead>
        <tr>
          <th>모델 단계</th><th>Macro-F1 (핵심)</th><th>고확신 Macro-F1 (w=1.0)</th>
          <th>Weighted-F1</th><th>Top-3 Accuracy</th><th>3단 대분류 Macro-F1</th><th>Multi-LogLoss</th>
        </tr>
      </thead>
      <tbody>{''.join(comp_rows_html)}</tbody>
    </table>
  </div>

  <h2>2. 클래스별 정밀 성능 및 주요 혼동 클래스</h2>
  <div class="card">
    <table>
      <thead>
        <tr>
          <th>클래스</th><th>대분류</th><th>행 수</th><th>세션 수</th>
          <th>Precision</th><th>Recall</th><th>F1 Score</th><th>보정계수(m_c)</th><th>주요 오답 Top-2</th>
        </tr>
      </thead>
      <tbody>{''.join(cls_rows_html)}</tbody>
    </table>
  </div>

  <h2>3. 혼동행렬 히트맵 (행 기준 Recall % / 괄호는 건수)</h2>
  <div class="card">
    <table>
      <thead><tr><th>실제 \\ 예측</th>{cm_hdr}</tr></thead>
      <tbody>{''.join(cm_body_rows)}</tbody>
    </table>
  </div>

  <h2>4. 상위 30개 핵심 피처 중요도 (Gain % 기준, 보라색=Final 미래문맥)</h2>
  <div class="card">
    <table>
      <thead>
        <tr><th>순위</th><th>피처명</th><th>카테고리</th><th>Gain 비중 (%)</th><th>평균 분기 횟수</th></tr>
      </thead>
      <tbody>{''.join(fi_rows_html)}</tbody>
    </table>
  </div>
</body>
</html>
"""
    with open(out_html_path, "w", encoding="utf-8") as f:
        f.write(html)

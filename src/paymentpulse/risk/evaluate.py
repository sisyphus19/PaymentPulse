"""
PaymentPulse — Risk Score Evaluation & Expected-Loss Alerting
=============================================================
Measures the risk score against labelled fraud outcomes and decides *where
to set the alert threshold* in money terms.

Why this exists:
A risk score is only useful once someone decides which transactions to stop
and review. Every alert costs analyst time; every missed fraud costs its
amount. The right threshold minimises the sum, not "the top 3%".

Method (time-based, no look-ahead):
  * Calibration window = first `calibration_days` of data; evaluation window =
    the rest. Anything tuned is tuned on the calibration window only.
  * Cost of a policy = (fraud £ not alerted) + (alerts x review cost).
    An alerted fraud is assumed stopped.
  * Policies compared on the evaluation window:
      none           - no alerts: pay every fraud loss
      high_tier      - the existing rule, alert when risk_score >= 75
      best_threshold - single score cut-off that minimised cost on calibration
      expected_loss  - convert score to P(fraud) with isotonic regression fitted
                       on calibration, alert when P(fraud) x amount >= review cost
  * Ablation: same evaluation with the original 8 features (no velocity).

Outputs: artifacts/risk_eval/report.json and risk_eval.png
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd
import yaml
from sklearn.isotonic import IsotonicRegression
from sklearn.metrics import average_precision_score, roc_auc_score

from paymentpulse.risk.features import extract_features
from paymentpulse.risk.model import BASE_FEATURE_COLS, FEATURE_COLS, AnomalyRiskModel
from paymentpulse.utils.logger import get_logger

log = get_logger(__name__)
HIGH_TIER = 75.0


def policy_cost(alert: np.ndarray, is_fraud: np.ndarray, loss: np.ndarray, review_cost: float) -> dict:
    """Money outcome of an alert policy. `loss` is the £ lost if a fraud is not stopped."""
    alert = alert.astype(bool)
    is_fraud = is_fraud.astype(bool)
    missed = float(loss[is_fraud & ~alert].sum())
    caught = float(loss[is_fraud & alert].sum())
    n_alerts = int(alert.sum())
    tp = int((alert & is_fraud).sum())
    return {
        "alerts": n_alerts,
        "fraud_caught": tp,
        "fraud_total": int(is_fraud.sum()),
        "precision": round(tp / n_alerts, 3) if n_alerts else None,
        "recall": round(tp / is_fraud.sum(), 3) if is_fraud.sum() else None,
        "loss_caught_gbp": round(caught, 0),
        "loss_missed_gbp": round(missed, 0),
        "review_cost_gbp": round(n_alerts * review_cost, 0),
        "total_cost_gbp": round(missed + n_alerts * review_cost, 0),
    }


def best_threshold(score: np.ndarray, is_fraud: np.ndarray, loss: np.ndarray, review_cost: float) -> float:
    """Score cut-off (alert if score >= t) minimising total cost on the given data."""
    grid = np.unique(np.round(score, 1))
    costs = [policy_cost(score >= t, is_fraud, loss, review_cost)["total_cost_gbp"] for t in grid]
    return float(grid[int(np.argmin(costs))])


def _score(features: pd.DataFrame, cols: list[str], seed: int = 42) -> np.ndarray:
    return AnomalyRiskModel(feature_cols=cols, random_state=seed).fit_predict(features)["risk_score"].to_numpy()


def _policies(cal: pd.DataFrame, tst: pd.DataFrame, col: str, review_cost: float) -> tuple[dict, float]:
    """Alert masks on the evaluation window; anything tuned uses the calibration window only."""
    s_c, s_t = cal[col].to_numpy(), tst[col].to_numpy()
    y_c, l_c = cal["is_fraud"].to_numpy(), cal["loss_gbp"].to_numpy()
    t_star = best_threshold(s_c, y_c, l_c, review_cost)
    iso = IsotonicRegression(out_of_bounds="clip", y_min=0, y_max=1).fit(s_c, y_c)
    exp_loss = iso.predict(s_t) * tst["amount"].to_numpy()
    return {
        "none": np.zeros(len(tst), dtype=bool),
        "high_tier": s_t >= HIGH_TIER,
        "best_threshold": s_t >= t_star,
        "expected_loss": exp_loss >= review_cost,
    }, t_star


def evaluate_risk(
    labels_path: str | Path,
    config_path: str | Path = "config/config.yaml",
    db_path: str | None = None,
    out_dir: str | Path = "artifacts/risk_eval",
) -> dict[str, Any]:
    with open(config_path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    acfg = cfg.get("alerting", {})
    review_cost = float(acfg.get("review_cost_gbp", 15.0))
    calib_days = int(acfg.get("calibration_days", 60))
    db_path = db_path or cfg["paths"]["db_path"]

    con = duckdb.connect(db_path, read_only=True)
    try:
        feats = extract_features(con)
        ts = con.execute("SELECT transaction_id, ts FROM silver.transactions").df()
    finally:
        con.close()

    labels = pd.read_csv(labels_path)
    df = feats.merge(ts, on="transaction_id", how="left")
    df = df.merge(labels[["transaction_id", "fraud_type", "loss_gbp"]], on="transaction_id", how="left")
    df["is_fraud"] = df["fraud_type"].notna().astype(int)
    df["loss_gbp"] = df["loss_gbp"].fillna(0.0)
    missing_labels = int(len(labels) - df["is_fraud"].sum())

    df["score_full"] = _score(df, FEATURE_COLS)
    df["score_base"] = _score(df, BASE_FEATURE_COLS)

    split = df["ts"].min() + pd.Timedelta(days=calib_days)
    cal, tst = df[df["ts"] < split], df[df["ts"] >= split]
    y_c, y_t = cal["is_fraud"].to_numpy(), tst["is_fraud"].to_numpy()
    l_t = tst["loss_gbp"].to_numpy()

    report: dict[str, Any] = {
        "rows": len(df), "fraud_rows": int(df["is_fraud"].sum()), "labels_not_in_silver": missing_labels,
        "review_cost_gbp": review_cost, "calibration_rows": len(cal), "evaluation_rows": len(tst),
        "evaluation_fraud_rows": int(y_t.sum()), "evaluation_fraud_loss_gbp": round(float(l_t.sum()), 0),
        "ranking": {}, "recall_by_type_at_high_tier": {}, "policies_eval_window": {},
    }

    for name, col in [("base_8_features", "score_base"), ("with_velocity", "score_full")]:
        s = df[col].to_numpy()
        y = df["is_fraud"].to_numpy()
        report["ranking"][name] = {"roc_auc": round(float(roc_auc_score(y, s)), 3),
                                   "avg_precision": round(float(average_precision_score(y, s)), 3)}
        rec = {}
        for ftype in ["account_takeover", "card_testing"]:
            m = df["fraud_type"] == ftype
            rec[ftype] = round(float((df.loc[m, col] >= HIGH_TIER).mean()), 3)
        report["recall_by_type_at_high_tier"][name] = rec

    # Policies on the evaluation window, full model (seed 42)
    policies, t_star = _policies(cal, tst, "score_full", review_cost)
    s_t = tst["score_full"].to_numpy()
    iso = IsotonicRegression(out_of_bounds="clip", y_min=0, y_max=1).fit(
        cal["score_full"].to_numpy(), y_c)
    exp_loss = iso.predict(s_t) * tst["amount"].to_numpy()
    ftype_t = tst["fraud_type"].to_numpy()
    for k, a in policies.items():
        report["policies_eval_window"][k] = policy_cost(a, y_t, l_t, review_cost)
        report["policies_eval_window"][k]["caught_by_type"] = {
            ft: f"{int((a & (ftype_t == ft)).sum())}/{int((ftype_t == ft).sum())}"
            for ft in ["account_takeover", "card_testing"]
        }
    report["best_threshold_from_calibration"] = t_star
    base_cost = report["policies_eval_window"]["none"]["total_cost_gbp"]
    for k in policies:
        c = report["policies_eval_window"][k]["total_cost_gbp"]
        report["policies_eval_window"][k]["saving_vs_none_pct"] = round(100 * (1 - c / base_cost), 1) if base_cost else None

    # sensitivity of the expected-loss rule to the review-cost assumption
    report["expected_loss_vs_review_cost"] = {
        str(c): policy_cost(exp_loss >= c, y_t, l_t, c) for c in [5.0, 15.0, 50.0, 150.0]
    }

    # Robustness: Isolation Forest is randomised, so repeat with 10 seeds
    seeds = list(range(int(acfg.get("robustness_seeds", 10))))
    rob: dict[str, list[float]] = {k: [] for k in policies}
    rob_ato: dict[str, list[int]] = {k: [] for k in policies}
    is_ato = (tst["fraud_type"] == "account_takeover").to_numpy()
    for sd in seeds:
        df["_s"] = _score(df, FEATURE_COLS, seed=sd)
        cal_s, tst_s = df[df["ts"] < split], df[df["ts"] >= split]
        pol_s, _ = _policies(cal_s, tst_s, "_s", review_cost)
        for k, a in pol_s.items():
            rob[k].append(policy_cost(a, y_t, l_t, review_cost)["total_cost_gbp"])
            rob_ato[k].append(int((a & is_ato).sum()))
    report["seed_robustness_eval_cost_gbp"] = {
        k: {"mean": round(float(np.mean(v)), 0), "sd": round(float(np.std(v)), 0),
            "min": round(float(np.min(v)), 0), "max": round(float(np.max(v)), 0),
            "mean_ato_caught": round(float(np.mean(rob_ato[k])), 1)}
        for k, v in rob.items()
    }
    wins = sum(e < h for e, h in zip(rob["expected_loss"], rob["high_tier"], strict=True))
    report["seed_robustness_eval_cost_gbp"]["expected_loss_beats_high_tier"] = f"{wins}/{len(seeds)}"
    df.drop(columns="_s", inplace=True)

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    _plot(tst, s_t, y_t, l_t, review_cost, t_star, report, out / "risk_eval.png")
    log.info("Risk evaluation written to %s", out)
    return report


def _plot(tst, s_t, y_t, l_t, review_cost, t_star, report, path) -> None:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:  # plotting is optional
        return
    grid = np.arange(0, 100.5, 0.5)
    costs = [policy_cost(s_t >= t, y_t, l_t, review_cost)["total_cost_gbp"] / 1000 for t in grid]
    fig, ax = plt.subplots(figsize=(8, 4.5))
    ax.plot(grid, costs, color="#1f6f8b", label="score-threshold policy")
    pol = report["policies_eval_window"]
    for k, c in [("none", "#888"), ("high_tier", "#c0392b"), ("expected_loss", "#27ae60")]:
        ax.axhline(pol[k]["total_cost_gbp"] / 1000, color=c, ls="--", lw=1, label=f"{k}: £{pol[k]['total_cost_gbp']/1000:.0f}k")
    ax.axvline(t_star, color="k", ls=":", lw=1, label=f"threshold tuned on calibration ({t_star:.1f})")
    ax.set_xlabel("alert if risk score ≥ threshold")
    ax.set_ylabel("total cost, £k (missed fraud + reviews)")
    ax.set_title("Evaluation window: cost of alerting policies")
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)

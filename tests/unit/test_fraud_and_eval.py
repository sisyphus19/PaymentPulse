"""Tests for labelled fraud injection and the expected-loss evaluation helpers."""

from __future__ import annotations

import copy
import random
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest
import yaml
from faker import Faker

from paymentpulse.generator import generate as gen
from paymentpulse.generator.fraud import _clean_indices, inject_fraud
from paymentpulse.risk.evaluate import best_threshold, policy_cost

CONFIG = Path(__file__).resolve().parents[2] / "config" / "config.yaml"


@pytest.fixture(scope="module")
def dataset():
    cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    cfg["dataset"]["num_transactions"] = 6000
    random.seed(cfg["dataset"]["random_seed"])
    fake = Faker(["en_GB"])
    Faker.seed(1)
    customers = gen._generate_customers(cfg, fake)
    merchants = gen._generate_merchants(cfg, fake)
    txns = gen._generate_transactions(cfg, customers, merchants, "test", fake)
    return cfg, customers, merchants, txns


def test_labels_match_config(dataset):
    cfg, customers, merchants, txns = dataset
    txns = copy.deepcopy(txns)
    labels = inject_fraud(txns, customers, merchants, cfg)
    f = cfg["fraud_injection"]
    n_ato = sum(lab["fraud_type"] == "account_takeover" for lab in labels)
    n_ct = sum(lab["fraud_type"] == "card_testing" for lab in labels)
    assert n_ato == int(len(txns) * f["account_takeover_rate"])
    lo, hi = f["card_testing_burst_size"]
    assert f["card_testing_bursts"] * lo <= n_ct <= f["card_testing_bursts"] * hi
    assert len({lab["transaction_id"] for lab in labels}) == len(labels)


def test_fraud_rows_stay_valid_and_valid_rows_unchanged(dataset):
    """Injection must not change which rows pass DQ (keeps raw = silver + quarantine)."""
    cfg, customers, merchants, txns = dataset
    before = set(_clean_indices(txns, cfg))
    after_txns = copy.deepcopy(txns)
    labels = inject_fraud(after_txns, customers, merchants, cfg)
    after = set(_clean_indices(after_txns, cfg))
    assert before == after
    by_id = {t["transaction_id"]: t for t in after_txns}
    now = datetime.now(UTC)
    for lab in labels:
        t = by_id[lab["transaction_id"]]
        assert datetime.fromisoformat(t["timestamp"]) <= now
        assert t["amount"] > 0


def test_loss_is_zero_for_failed_payments(dataset):
    cfg, customers, merchants, txns = dataset
    txns = copy.deepcopy(txns)
    labels = inject_fraud(txns, customers, merchants, cfg)
    by_id = {t["transaction_id"]: t for t in txns}
    for lab in labels:
        t = by_id[lab["transaction_id"]]
        expected = 0.0 if t["status"] == "FAILED" else t["amount"]
        assert lab["loss_gbp"] == pytest.approx(expected)


def test_disabled_injection_is_a_no_op(dataset):
    cfg, customers, merchants, txns = dataset
    cfg = copy.deepcopy(cfg)
    cfg["fraud_injection"]["enabled"] = False
    txns2 = copy.deepcopy(txns)
    assert inject_fraud(txns2, customers, merchants, cfg) == []
    assert txns2 == txns


def test_policy_cost_arithmetic():
    alert = np.array([1, 1, 0, 0, 1])
    fraud = np.array([1, 0, 1, 0, 0])
    loss = np.array([100.0, 0.0, 40.0, 0.0, 0.0])
    r = policy_cost(alert, fraud, loss, review_cost=10.0)
    assert r["alerts"] == 3 and r["fraud_caught"] == 1
    assert r["loss_missed_gbp"] == 40 and r["review_cost_gbp"] == 30
    assert r["total_cost_gbp"] == 70
    assert r["precision"] == pytest.approx(1 / 3, abs=1e-3) and r["recall"] == 0.5


def test_best_threshold_minimises_cost():
    score = np.array([90.0, 80.0, 50.0, 20.0, 10.0])
    fraud = np.array([1, 1, 0, 0, 0])
    loss = np.array([500.0, 500.0, 0.0, 0.0, 0.0])
    # alerting the two frauds only (t=80) costs 2 reviews and no missed loss
    assert best_threshold(score, fraud, loss, review_cost=10.0) == 80.0

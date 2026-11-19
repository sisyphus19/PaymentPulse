"""
PaymentPulse — Labelled Fraud Injection
=======================================
Adds realistic, *labelled* fraud to the synthetic transaction feed so the
risk score can be measured against outcomes instead of only describing
anomalies.

Why this exists:
An unsupervised risk score with no outcomes cannot be evaluated: you cannot
say how many alerts are real, how much fraud slips through, or where to set
the alert threshold. Real platforms learn outcomes later (chargebacks,
customer disputes). This module simulates that: fraud is written into the
transaction feed, and the outcome labels go to a *separate* file that the
scoring stage never reads.

What it does (all rates in config.yaml under `fraud_injection`):
  1. Home-country realism. Customers transact in their home country, with a
     small travel rate. (Previously every transaction drew a random country,
     so ~99% of rows looked "foreign" and country_mismatch carried no signal.)
  2. Account takeover (ATO): a stolen account makes an unusually large
     online/mobile payment from abroad in the early hours.
  3. Card testing: a stolen card is probed with a burst of tiny card payments
     at one merchant within minutes, many of them declined.

Only rows that already pass every data-quality rule are modified, and only
fields that keep them valid, so the Bronze → Silver reconciliation (raw =
silver + quarantine) and every DQ result are unchanged.

Uses its own RNG (seed + 1) so the base generator's random stream, and
therefore the injected data-quality defects, are identical to before.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from typing import Any

from paymentpulse.utils.logger import get_logger

log = get_logger(__name__)

CUSTOMER_COUNTRIES = ["GB", "US", "DE", "FR", "AU", "CA", "SG", "IN", "JP", "HK"]

# Typical amounts by method (same means as the base generator), used to size ATO payments.
METHOD_MEAN = {
    "credit_card": 120.0, "debit_card": 65.0, "bank_transfer": 2500.0, "digital_wallet": 40.0,
    "buy_now_pay_later": 250.0, "direct_debit": 150.0, "standing_order": 500.0,
    "faster_payments": 1000.0,
}


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value)
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _clean_indices(transactions: list[dict], cfg: dict) -> list[int]:
    """Rows that pass every DQ rule and whose transaction_id is unique."""
    valid_cur = set(cfg["valid_currencies"])
    valid_status = set(cfg["valid_statuses"])
    now = datetime.now(UTC)
    id_counts: dict[str, int] = {}
    for t in transactions:
        id_counts[t["transaction_id"]] = id_counts.get(t["transaction_id"], 0) + 1
    clean = []
    for i, t in enumerate(transactions):
        ts = _parse_ts(t["timestamp"])
        if (
            t["customer_id"] and not str(t["customer_id"]).startswith("ORPHAN_")
            and not str(t["merchant_id"]).startswith("ORPHAN_")
            and t["amount"] is not None and t["amount"] > 0
            and t["currency"] in valid_cur and t["status"] in valid_status
            and ts is not None and ts <= now
            and id_counts[t["transaction_id"]] == 1
        ):
            clean.append(i)
    return clean


def inject_fraud(
    transactions: list[dict],
    customers: list[dict],
    merchants: list[dict],
    cfg: dict,
) -> list[dict]:
    """Modify `transactions` in place and return outcome labels.

    Returns:
        One dict per fraudulent transaction: transaction_id, fraud_type,
        burst_id (card testing only) and loss_gbp (amount actually lost: the
        payment amount unless the payment FAILED).
    """
    fcfg = cfg.get("fraud_injection", {})
    if not fcfg.get("enabled", True):
        return []
    rng = random.Random(cfg["dataset"].get("random_seed", 42) + 1)
    home = {c["customer_id"]: c["country"] for c in customers}
    clean = _clean_indices(transactions, cfg)
    now = datetime.now(UTC)

    # 1. Home-country realism for every clean row (fraud rows are overwritten below).
    travel_rate = fcfg.get("travel_rate", 0.05)
    for i in clean:
        t = transactions[i]
        h = home.get(t["customer_id"])
        if h is None:
            continue
        t["country"] = rng.choice([c for c in CUSTOMER_COUNTRIES if c != h]) if rng.random() < travel_rate else h

    pool = clean[:]
    rng.shuffle(pool)
    labels: list[dict] = []

    # 2. Account takeover.
    n_ato = int(len(transactions) * fcfg.get("account_takeover_rate", 0.003))
    lo, hi = fcfg.get("ato_amount_multiplier", [5.0, 15.0])
    for i in pool[:n_ato]:
        t = transactions[i]
        h = home.get(t["customer_id"], "GB")
        t["amount"] = round(METHOD_MEAN.get(t["payment_method"], 100.0) * rng.uniform(lo, hi), 2)
        t["country"] = rng.choice([c for c in CUSTOMER_COUNTRIES if c != h])
        t["channel"] = rng.choice(["online", "mobile"])
        t["device_type"] = "unknown"
        ts = _parse_ts(t["timestamp"])
        new_ts = ts.replace(hour=rng.randint(0, 5), minute=rng.randint(0, 59))
        if new_ts > now:  # never push a valid row into the future (would trip the DQ rule)
            new_ts -= timedelta(days=1)
        t["timestamp"] = new_ts.isoformat()
        labels.append({"transaction_id": t["transaction_id"], "fraud_type": "account_takeover",
                       "burst_id": "", "loss_gbp": 0.0 if t["status"] == "FAILED" else t["amount"]})
    used = n_ato

    # 3. Card testing bursts.
    n_bursts = fcfg.get("card_testing_bursts", 25)
    bmin, bmax = fcfg.get("card_testing_burst_size", [6, 12])
    fail_p = fcfg.get("card_testing_fail_rate", 0.6)
    customer_ids = [c["customer_id"] for c in customers]
    high_risk = [m["merchant_id"] for m in merchants if m["risk_category"] == "high"] or \
        [m["merchant_id"] for m in merchants]
    for b in range(n_bursts):
        size = rng.randint(bmin, bmax)
        rows = pool[used:used + size]
        used += size
        victim = rng.choice(customer_ids)
        merchant = rng.choice(high_risk)
        start = now - timedelta(days=rng.uniform(1, 89))
        method = rng.choice(["credit_card", "debit_card"])
        for k, i in enumerate(rows):
            t = transactions[i]
            t.update({
                "customer_id": victim, "merchant_id": merchant, "payment_method": method,
                "amount": round(rng.uniform(0.5, 3.0), 2), "channel": "online",
                "country": home.get(victim, "GB"),
                "timestamp": (start + timedelta(seconds=k * rng.randint(20, 90))).isoformat(),
                "status": "FAILED" if rng.random() < fail_p else "SUCCESS",
            })
            labels.append({"transaction_id": t["transaction_id"], "fraud_type": "card_testing",
                           "burst_id": f"B{b:03d}",
                           "loss_gbp": 0.0 if t["status"] == "FAILED" else t["amount"]})

    log.info("Injected %d labelled fraud transactions (%d account takeover, %d card testing in %d bursts)",
             len(labels), n_ato, len(labels) - n_ato, n_bursts)
    return labels

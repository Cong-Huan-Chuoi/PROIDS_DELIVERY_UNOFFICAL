#!/usr/bin/env python3
"""Paired statistical tests (design v1.1 §11.2).

McNemar (binary), Wilcoxon signed-rank (continuous), bootstrap CI.
scipy optional — falls back to manual implementations.
"""

from __future__ import annotations

import math

import numpy as np


def mcnemar(binary_a, binary_b) -> dict:
    """Exact McNemar test for paired binary outcomes.

    Args: arrays of 0/1, same length.
    Returns: n_00, n_01, n_10, n_11, stat, p_value (two-sided).
    """
    a = np.asarray(binary_a)
    b = np.asarray(binary_b)
    mask = ~(np.isnan(a) | np.isnan(b))
    a, b = a[mask].astype(int), b[mask].astype(int)

    n_00 = int(np.sum((a == 0) & (b == 0)))
    n_01 = int(np.sum((a == 0) & (b == 1)))
    n_10 = int(np.sum((a == 1) & (b == 0)))
    n_11 = int(np.sum((a == 1) & (b == 1)))

    b_c, c = n_01, n_10
    n = b_c + c
    if n == 0:
        return {"n_00": n_00, "n_01": n_01, "n_10": n_10, "n_11": n_11,
                "stat": 0.0, "p_value": 1.0, "n_total": len(a)}

    # Exact two-sided binomial p-value
    k = min(b_c, c)
    p = 0.0
    for i in range(k + 1):
        p += math.comb(n, i) * (0.5 ** n)
    p_value = min(1.0, 2 * p)

    return {
        "n_00": n_00, "n_01": n_01, "n_10": n_10, "n_11": n_11,
        "stat": float(b_c - c),
        "p_value": float(p_value),
        "n_total": len(a),
    }


def wilcoxon_signed_rank(values_a, values_b) -> dict:
    """Wilcoxon signed-rank test on paired data (a - b)."""
    a = np.asarray(values_a, dtype=float)
    b = np.asarray(values_b, dtype=float)
    mask = ~(np.isnan(a) | np.isnan(b))
    diff = a[mask] - b[mask]
    diff = diff[diff != 0]

    if len(diff) < 2:
        return {"stat": None, "p_value": None, "n": len(diff)}

    # Try scipy first
    try:
        from scipy.stats import wilcoxon
        res = wilcoxon(diff)
        return {"stat": float(res.statistic),
                "p_value": float(res.pvalue),
                "n": len(diff),
                "method": "scipy"}
    except ImportError:
        pass

    # Fallback: normal approximation
    absd = np.abs(diff)
    ranks = np.argsort(np.argsort(absd)) + 1
    pos = diff > 0
    W_plus = int(np.sum(ranks[pos]))
    W_minus = int(np.sum(ranks[~pos]))
    W = min(W_plus, W_minus)

    n = len(diff)
    mean_W = n * (n + 1) / 4
    sd_W = math.sqrt(n * (n + 1) * (2 * n + 1) / 24)
    z = (W - mean_W) / sd_W if sd_W > 0 else 0.0

    # Normal CDF
    from math import erf, sqrt
    p = 2.0 * (1.0 - 0.5 * (1.0 + erf(abs(z) / sqrt(2))))

    return {
        "stat": float(W),
        "p_value": float(min(1.0, p)),
        "n": n,
        "method": "normal_approx",
    }


def bootstrap_ci(values, B: int = 2000, alpha: float = 0.05,
                 seed: int = 42) -> dict:
    """Bootstrap CI for the mean.

    B13: at n<5, bootstrap is unreliable (underestimates variance).
    Adds t_ci fields for small n.
    """
    rng = np.random.default_rng(seed)
    v = np.asarray(values, dtype=float)
    v = v[~np.isnan(v)]
    if len(v) == 0:
        return {"lower": None, "upper": None, "mean": None, "n": 0,
                "t_lower": None, "t_upper": None, "ci_reliable": False}

    n = len(v)
    means = np.empty(B)
    for i in range(B):
        sample = rng.choice(v, size=n, replace=True)
        means[i] = np.mean(sample)

    mean = float(np.mean(v))
    boot_lo = float(np.percentile(means, 100 * alpha / 2))
    boot_hi = float(np.percentile(means, 100 * (1 - alpha / 2)))

    # B13: t-CI (df=n-1) for small n
    t_lo = t_hi = None
    if n >= 2:
        try:
            from scipy.stats import t as _t
            se = float(np.std(v, ddof=1) / np.sqrt(n))
            tcrit = float(_t.ppf(1 - alpha / 2, df=n - 1))
            t_lo = mean - tcrit * se
            t_hi = mean + tcrit * se
        except ImportError:
            # normal approx fallback
            se = float(np.std(v, ddof=1) / np.sqrt(n)) if n > 1 else 0.0
            tcrit = 1.96 if n < 30 else 1.96
            t_lo = mean - tcrit * se
            t_hi = mean + tcrit * se

    return {
        "lower": boot_lo,
        "upper": boot_hi,
        "mean": mean,
        "n": n,
        "t_lower": t_lo,
        "t_upper": t_hi,
        "ci_reliable": n >= 5,
    }


def paired_bootstrap_ci(values_a, values_b, B: int = 2000,
                         alpha: float = 0.05, seed: int = 42) -> dict:
    """Bootstrap CI for mean of (a - b) on paired data."""
    a = np.asarray(values_a, dtype=float)
    b = np.asarray(values_b, dtype=float)
    mask = ~(np.isnan(a) | np.isnan(b))
    diff = a[mask] - b[mask]
    return bootstrap_ci(diff, B=B, alpha=alpha, seed=seed)


def paired_comparison(values_a, values_b, binary: bool = False,
                      B: int = 2000, alpha: float = 0.05) -> dict:
    """Combined paired comparison: mean diff + CI + test."""
    a = np.asarray(values_a, dtype=float)
    b = np.asarray(values_b, dtype=float)
    mask = ~(np.isnan(a) | np.isnan(b))
    a, b = a[mask], b[mask]

    if len(a) == 0:
        return {"n_pairs": 0}

    ci = paired_bootstrap_ci(a, b, B=B, alpha=alpha)
    if binary:
        test = mcnemar(a, b)
    else:
        test = wilcoxon_signed_rank(a, b)

    return {
        "n_pairs": len(a),
        "mean_a": float(np.mean(a)),
        "mean_b": float(np.mean(b)),
        "mean_diff": ci["mean"],
        "ci_lower": ci["lower"],
        "ci_upper": ci["upper"],
        "test": test,
    }

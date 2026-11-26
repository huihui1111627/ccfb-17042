from __future__ import annotations

import math
from typing import Dict, Iterable, List, Sequence


def percentile(sorted_values: Sequence[float], q: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = (len(sorted_values) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_values[lo])
    frac = pos - lo
    return float(sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac)


def distribution_stats(values: Iterable[float]) -> Dict[str, float]:
    vals = [float(v) for v in values]
    if not vals:
        return {
            "count": 0,
            "mean": 0.0,
            "stdev": 0.0,
            "cv": 0.0,
            "min": 0.0,
            "p50": 0.0,
            "p90": 0.0,
            "p95": 0.0,
            "p99": 0.0,
            "max": 0.0,
            "gini": 0.0,
        }
    vals.sort()
    mean = sum(vals) / len(vals)
    var = sum((v - mean) ** 2 for v in vals) / len(vals)
    stdev = math.sqrt(var)
    return {
        "count": len(vals),
        "mean": mean,
        "stdev": stdev,
        "cv": stdev / mean if mean > 1e-12 else 0.0,
        "min": vals[0],
        "p50": percentile(vals, 0.50),
        "p90": percentile(vals, 0.90),
        "p95": percentile(vals, 0.95),
        "p99": percentile(vals, 0.99),
        "max": vals[-1],
        "gini": gini(vals),
    }


def gini(sorted_values: Sequence[float]) -> float:
    vals = sorted(sorted_values)
    n = len(vals)
    if n == 0:
        return 0.0
    total = sum(vals)
    if total <= 1e-12:
        return 0.0
    weighted = sum((i + 1) * v for i, v in enumerate(vals))
    return (2 * weighted) / (n * total) - (n + 1) / n


def rmse(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)) / len(a))


def mae(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def pearson(a: Sequence[float], b: Sequence[float]) -> float:
    n = len(a)
    if n < 2 or n != len(b):
        return 0.0
    ma = sum(a) / n
    mb = sum(b) / n
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((x - mb) ** 2 for x in b)
    if va <= 1e-12 or vb <= 1e-12:
        return 0.0
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / math.sqrt(va * vb)


def effective_count(counts: Dict[str, float]) -> int:
    """Exponential of Shannon entropy; effective number of used buckets."""
    total = sum(max(0.0, v) for v in counts.values())
    if total <= 1e-12 or not counts:
        return 0
    h = 0.0
    for v in counts.values():
        if v <= 0:
            continue
        p = v / total
        h -= p * math.log(p)
    return int(round(math.exp(h)))

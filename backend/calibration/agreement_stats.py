"""Agreement statistics for judge calibration and judge comparison: Wilson, Cohen's kappa, Gwet's AC1, cluster intervals."""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence
from statistics import NormalDist

CONFIDENCE = 0.95
_Z = NormalDist().inv_cdf(0.5 + CONFIDENCE / 2)

# Two-sided 95 % quantiles of Student's t for 1..30 degrees of freedom (standard table).
_T_975 = (
    12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228,
    2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086,
    2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042,
)  # fmt: skip


def wilson_interval(successes: int, total: int) -> tuple[float, float] | None:
    """95 % Wilson score interval of a proportion; None for an empty sample."""
    if total == 0:
        return None
    share = successes / total
    denominator = 1 + _Z**2 / total
    centre = (share + _Z**2 / (2 * total)) / denominator
    half_width = _Z * math.sqrt(share * (1 - share) / total + _Z**2 / (4 * total**2)) / denominator
    return centre - half_width, centre + half_width


def cohen_kappa(first: Sequence[bool], second: Sequence[bool]) -> float | None:
    """None when undefined: no pairs, or both raters constant on the same answer."""
    observed, first_yes, second_yes = _marginals(first, second)
    if observed is None:
        return None
    expected = first_yes * second_yes + (1 - first_yes) * (1 - second_yes)
    if expected == 1:
        return None
    return (observed - expected) / (1 - expected)


def gwet_ac1(first: Sequence[bool], second: Sequence[bool]) -> float | None:
    """Gwet's AC1; stays meaningful when nearly every answer is the same (the kappa paradox)."""
    observed, first_yes, second_yes = _marginals(first, second)
    if observed is None:
        return None
    mean_yes = (first_yes + second_yes) / 2
    expected = 2 * mean_yes * (1 - mean_yes)
    return (observed - expected) / (1 - expected)


def cluster_bootstrap_interval[C](
    clusters: Sequence[C],
    statistic: Callable[[Sequence[C]], float | None],
    resamples: int = 2000,
    seed: int = 0,
) -> tuple[float, float] | None:
    """Percentile interval from resampling whole clusters (sources) with replacement."""
    if len(clusters) < 2:
        return None
    rng = random.Random(seed)
    estimates = sorted(
        estimate
        for _ in range(resamples)
        if (estimate := statistic(rng.choices(clusters, k=len(clusters)))) is not None
    )
    if not estimates:
        return None
    lower_tail = (1 - CONFIDENCE) / 2
    return _percentile(estimates, lower_tail), _percentile(estimates, 1 - lower_tail)


def cluster_jackknife_interval[C](
    clusters: Sequence[C], statistic: Callable[[Sequence[C]], float | None]
) -> tuple[float, float] | None:
    """Leave-one-cluster-out standard error around the full-sample estimate, scaled by t(G-1)."""
    cluster_count = len(clusters)
    if cluster_count < 2:
        return None
    full_estimate = statistic(clusters)
    leave_one_out = [
        statistic([*clusters[:index], *clusters[index + 1 :]]) for index in range(cluster_count)
    ]
    if full_estimate is None or any(estimate is None for estimate in leave_one_out):
        return None
    estimates = [estimate for estimate in leave_one_out if estimate is not None]
    mean_estimate = sum(estimates) / cluster_count
    variance = (
        (cluster_count - 1)
        / cluster_count
        * sum((estimate - mean_estimate) ** 2 for estimate in estimates)
    )
    half_width = _t_quantile(cluster_count - 1) * math.sqrt(variance)
    return full_estimate - half_width, full_estimate + half_width


def share_with_intervals[C](
    successes: int,
    total: int,
    clusters: Sequence[C],
    statistic: Callable[[Sequence[C]], float | None],
) -> str:
    """`92% (Wilson 85–96 · boot 80–98 · jack 78–99)`: the share, then its three 95 % intervals."""  # noqa: RUF002 - en dash is the range sign
    return (
        f"{successes / total:.0%} (Wilson {_percent_range(wilson_interval(successes, total))} · "
        f"boot {_percent_range(cluster_bootstrap_interval(clusters, statistic))} · "
        f"jack {_percent_range(cluster_jackknife_interval(clusters, statistic))})"
    )


def _percent_range(bounds: tuple[float, float] | None) -> str:
    if bounds is None:
        return "—"
    low, high = (
        min(max(bound, 0.0), 1.0) for bound in bounds
    )  # a proportion; jackknife can overshoot
    return f"{low * 100:.0f}–{high * 100:.0f}"  # noqa: RUF001 - en dash is the range sign


def _marginals(first: Sequence[bool], second: Sequence[bool]) -> tuple[float | None, float, float]:
    """Observed agreement and each rater's share of True; observed is None for no pairs."""
    if len(first) != len(second):
        raise ValueError(f"rater lengths differ: {len(first)} and {len(second)}")
    if not first:
        return None, 0.0, 0.0
    pair_count = len(first)
    observed = sum(a == b for a, b in zip(first, second, strict=True)) / pair_count
    return observed, sum(first) / pair_count, sum(second) / pair_count


def _percentile(sorted_values: list[float], fraction: float) -> float:
    """Linear interpolation between the closest ranks."""
    position = fraction * (len(sorted_values) - 1)
    lower = math.floor(position)
    upper = min(lower + 1, len(sorted_values) - 1)
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * (position - lower)


def _t_quantile(degrees_of_freedom: int) -> float:
    """Table up to 30 degrees of freedom, then the Cornish-Fisher expansion (error < 0.001)."""
    if degrees_of_freedom <= len(_T_975):
        return _T_975[degrees_of_freedom - 1]
    df = degrees_of_freedom
    return (
        _Z
        + (_Z**3 + _Z) / (4 * df)
        + (5 * _Z**5 + 16 * _Z**3 + 3 * _Z) / (96 * df**2)
        + (3 * _Z**7 + 19 * _Z**5 + 17 * _Z**3 - 15 * _Z) / (384 * df**3)
    )

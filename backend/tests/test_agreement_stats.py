"""Interval and agreement statistics of the judge comparison: Wilson, Cohen's kappa, Gwet's AC1, cluster bootstrap and jackknife."""

import pytest

from calibration.agreement_stats import (
    cluster_bootstrap_interval,
    cluster_jackknife_interval,
    cohen_kappa,
    gwet_ac1,
    wilson_interval,
)


def _two_by_two(
    both_yes: int, first_yes_only: int, second_yes_only: int, both_no: int
) -> tuple[list[bool], list[bool]]:
    first = [True] * both_yes + [True] * first_yes_only + [False] * second_yes_only
    first += [False] * both_no
    second = [True] * both_yes + [False] * first_yes_only + [True] * second_yes_only
    second += [False] * both_no
    return first, second


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


# ---------------------------------------------------------------- Wilson


def test_wilson_interval_of_eight_out_of_ten() -> None:
    interval = wilson_interval(8, 10)

    assert interval is not None
    assert interval == pytest.approx((0.490, 0.943), abs=1e-3)


def test_wilson_interval_stays_inside_zero_and_one_at_the_extremes() -> None:
    none_succeeded = wilson_interval(0, 10)
    all_succeeded = wilson_interval(10, 10)

    assert none_succeeded is not None
    assert all_succeeded is not None
    assert none_succeeded == pytest.approx((0.0, 0.278), abs=1e-3)
    assert all_succeeded == pytest.approx((0.722, 1.0), abs=1e-3)


def test_wilson_interval_without_any_atom_is_none() -> None:
    assert wilson_interval(0, 0) is None


def test_wilson_interval_narrows_with_more_atoms() -> None:
    small = wilson_interval(8, 10)
    large = wilson_interval(80, 100)

    assert small is not None
    assert large is not None
    assert large[1] - large[0] < small[1] - small[0]


# ---------------------------------------------------------------- Cohen's kappa


def test_kappa_of_the_known_two_by_two_table_is_point_four() -> None:
    first, second = _two_by_two(both_yes=20, first_yes_only=5, second_yes_only=10, both_no=15)

    assert cohen_kappa(first, second) == pytest.approx(0.4)


def test_kappa_of_identical_verdicts_with_both_values_present_is_one() -> None:
    verdicts = [True, False, True, True, False]

    assert cohen_kappa(verdicts, list(verdicts)) == pytest.approx(1.0)


def test_kappa_of_complete_disagreement_is_minus_one() -> None:
    first = [True, False, True, False]
    second = [False, True, False, True]

    assert cohen_kappa(first, second) == pytest.approx(-1.0)


def test_kappa_is_none_when_chance_agreement_is_certain() -> None:
    assert cohen_kappa([True, True, True], [True, True, True]) is None


def test_kappa_without_atoms_is_none() -> None:
    assert cohen_kappa([], []) is None


def test_kappa_rejects_sequences_of_different_length() -> None:
    with pytest.raises(ValueError):
        cohen_kappa([True, False], [True])


# ---------------------------------------------------------------- Gwet's AC1


def test_ac1_of_the_known_two_by_two_table() -> None:
    first, second = _two_by_two(both_yes=20, first_yes_only=5, second_yes_only=10, both_no=15)

    assert gwet_ac1(first, second) == pytest.approx(0.406, abs=1e-3)


def test_ac1_stays_defined_when_every_verdict_is_the_same() -> None:
    assert gwet_ac1([True, True, True], [True, True, True]) == pytest.approx(1.0)


def test_ac1_of_one_judge_always_yes_and_the_other_always_no_is_minus_one() -> None:
    assert gwet_ac1([True, True, True], [False, False, False]) == pytest.approx(-1.0)


def test_ac1_without_atoms_is_none() -> None:
    assert gwet_ac1([], []) is None


def test_ac1_rejects_sequences_of_different_length() -> None:
    with pytest.raises(ValueError):
        gwet_ac1([True], [True, False])


# ---------------------------------------------------------------- cluster bootstrap


def test_bootstrap_interval_of_a_mean_brackets_it_and_tracks_the_standard_error() -> None:
    clusters = [float(value) for value in range(1, 11)]

    interval = cluster_bootstrap_interval(clusters, _mean)

    assert interval is not None
    low, high = interval
    assert low < _mean(clusters) < high
    # sd of 1..10 over sqrt(10) is 0.908, so the 95 % interval is about 5.5 +- 1.78
    assert interval == pytest.approx((3.72, 7.28), abs=0.35)


def test_bootstrap_interval_of_a_constant_statistic_has_zero_width() -> None:
    interval = cluster_bootstrap_interval(["a", "b", "c", "d"], lambda _clusters: 0.7)

    assert interval == pytest.approx((0.7, 0.7))


def test_bootstrap_interval_is_the_same_for_the_same_seed() -> None:
    clusters = [0.1, 0.9, 0.4, 0.6, 0.8, 0.2]

    first = cluster_bootstrap_interval(clusters, _mean, resamples=300, seed=7)
    second = cluster_bootstrap_interval(clusters, _mean, resamples=300, seed=7)

    assert first is not None
    assert first == second


def test_bootstrap_resamples_whole_clusters_with_replacement() -> None:
    clusters = ["a", "b", "c", "d", "e"]
    seen: list[list[str]] = []

    def record(resample: list[str]) -> float:
        seen.append(list(resample))
        return 1.0

    cluster_bootstrap_interval(clusters, record, resamples=50)

    assert seen
    assert all(len(resample) == len(clusters) for resample in seen)
    assert all(cluster in clusters for resample in seen for cluster in resample)
    assert any(len(set(resample)) < len(resample) for resample in seen)


def test_bootstrap_skips_resamples_where_the_statistic_is_undefined() -> None:
    def defined_only_when_both_clusters_are_drawn(resample: list[float]) -> float | None:
        return 0.5 if len(set(resample)) == 2 else None

    interval = cluster_bootstrap_interval([0.0, 1.0], defined_only_when_both_clusters_are_drawn)

    assert interval == pytest.approx((0.5, 0.5))


def test_bootstrap_with_a_single_cluster_is_none() -> None:
    assert cluster_bootstrap_interval([0.5], _mean) is None


def test_bootstrap_without_clusters_is_none() -> None:
    assert cluster_bootstrap_interval([], _mean) is None


# ---------------------------------------------------------------- cluster jackknife


def test_jackknife_interval_of_a_mean_uses_the_t_quantile_with_g_minus_one_degrees() -> None:
    clusters = [1.0, 2.0, 3.0, 4.0, 5.0]

    interval = cluster_jackknife_interval(clusters, _mean)

    # SE of the mean is sqrt(2.5 / 5) = 0.7071; t(0.975, 4) = 2.776 gives a half-width of 1.963
    assert interval == pytest.approx((3.0 - 1.963, 3.0 + 1.963), abs=5e-3)


def test_jackknife_interval_is_wider_than_the_normal_one() -> None:
    interval = cluster_jackknife_interval([1.0, 2.0, 3.0, 4.0, 5.0], _mean)

    assert interval is not None
    assert (interval[1] - interval[0]) / 2 > 1.96 * 0.7071


def test_jackknife_interval_of_a_constant_statistic_has_zero_width() -> None:
    interval = cluster_jackknife_interval(["a", "b", "c"], lambda _clusters: 0.25)

    assert interval == pytest.approx((0.25, 0.25))


def test_jackknife_leaves_one_cluster_out_at_a_time() -> None:
    clusters = [10.0, 20.0, 30.0]
    seen: list[list[float]] = []

    def record(sample: list[float]) -> float:
        seen.append(sorted(sample))
        return _mean(sample)

    cluster_jackknife_interval(clusters, record)

    leave_one_out = [[20.0, 30.0], [10.0, 30.0], [10.0, 20.0]]
    assert all(sample in [[10.0, 20.0, 30.0], *leave_one_out] for sample in seen)
    assert all(sample in seen for sample in leave_one_out)


def test_jackknife_is_none_when_any_leave_one_out_estimate_is_undefined() -> None:
    def undefined_without_the_largest(sample: list[float]) -> float | None:
        return _mean(sample) if 2.0 in sample else None

    assert cluster_jackknife_interval([0.0, 1.0, 2.0], undefined_without_the_largest) is None


def test_jackknife_with_a_single_cluster_is_none() -> None:
    assert cluster_jackknife_interval([0.5], _mean) is None

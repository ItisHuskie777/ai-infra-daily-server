"""The bounds the simulation and the timed runs report come from the statistics script,
so its formulas are tested against values worked out by hand or taken from tables."""

import math
import sys

import pytest
from hypothesis import given
from hypothesis import strategies as st

from scripts import stats


class TestWilsonInterval:
    def test_matches_a_published_value(self) -> None:
        # 15 successes in 20 trials: 0.531 to 0.888 (Newcombe 1998, method 3).
        low, high = stats.wilson_interval(15, 20)

        assert low == pytest.approx(0.531, abs=0.001)
        assert high == pytest.approx(0.888, abs=0.001)

    def test_all_successes_still_leaves_doubt_below_one(self) -> None:
        low, high = stats.wilson_interval(50, 50)

        assert high == pytest.approx(1.0)
        assert low == pytest.approx(0.929, abs=0.001)

    def test_no_trials_says_nothing(self) -> None:
        assert stats.wilson_interval(0, 0) == (0.0, 1.0)

    @given(data=st.data(), trials=st.integers(1, 5000))
    def test_the_interval_holds_the_observed_share(
        self, data: st.DataObject, trials: int
    ) -> None:
        successes = data.draw(st.integers(0, trials))

        low, high = stats.wilson_interval(successes, trials)

        # The bounds meet the share at 0 and 1, so rounding gets a small allowance.
        assert 0.0 <= low <= successes / trials + 1e-9
        assert successes / trials - 1e-9 <= high <= 1.0


class TestRuleOfThree:
    def test_is_close_to_three_over_n(self) -> None:
        assert stats.rule_of_three(1000) == pytest.approx(3 / 1000, rel=0.01)

    def test_is_exact_for_one_run(self) -> None:
        assert stats.rule_of_three(1) == pytest.approx(0.95)

    @given(runs=st.integers(1, 100_000))
    def test_more_runs_give_a_tighter_bound(self, runs: int) -> None:
        assert stats.rule_of_three(runs + 1) < stats.rule_of_three(runs)


class TestPercentile:
    def test_the_95th_of_one_to_a_hundred_is_95(self) -> None:
        assert stats.percentile([float(n) for n in range(1, 101)], 0.95) == 95.0

    def test_the_median_of_an_odd_sample_is_its_middle(self) -> None:
        assert stats.percentile([5.0, 1.0, 3.0], 0.5) == 3.0

    def test_a_sample_of_one_is_every_percentile(self) -> None:
        assert stats.percentile([7.0], 0.95) == 7.0

    def test_59_runs_bound_the_95th_percentile(self) -> None:
        assert stats.runs_needed_for_bound(0.95) == 59
        assert 0.95**59 < 0.05 < 0.95**58


class TestLag1Autocorrelation:
    def test_a_steady_rise_is_strongly_correlated(self) -> None:
        assert stats.lag1_autocorrelation([float(n) for n in range(50)]) > 0.9

    def test_an_alternating_series_is_negatively_correlated(self) -> None:
        assert stats.lag1_autocorrelation([1.0, -1.0] * 25) < -0.9

    def test_a_worked_example(self) -> None:
        # Mean 2, squared deviations 1 + 0 + 1 = 2, products (-1)(0) + (0)(1) = 0.
        assert stats.lag1_autocorrelation([1.0, 2.0, 3.0]) == 0.0
        # Mean 2.5; deviations -1.5, -0.5, 0.5, 1.5; products 0.75 - 0.25 + 0.75.
        assert stats.lag1_autocorrelation([1.0, 2.0, 3.0, 4.0]) == pytest.approx(0.25)

    def test_a_constant_series_has_none(self) -> None:
        assert stats.lag1_autocorrelation([2.0] * 10) == 0.0


def _binomial_at_most(failures: int, trials: int, share: float) -> float:
    return sum(
        math.comb(trials, count) * share**count * (1 - share) ** (trials - count)
        for count in range(failures + 1)
    )


class TestRegularisedIncompleteBeta:
    def test_a_uniform_variable_is_below_x_with_probability_x(self) -> None:
        assert stats.regularised_incomplete_beta(1, 1, 0.3) == pytest.approx(0.3)

    def test_matches_the_polynomial_for_whole_parameters(self) -> None:
        # Beta(2, 3) has the distribution function 6x^2 - 8x^3 + 3x^4.
        assert stats.regularised_incomplete_beta(2, 3, 0.2) == pytest.approx(0.1808)

    def test_matches_the_arcsine_law_for_two_halves(self) -> None:
        # Beta(1/2, 1/2) has the distribution function (2 / pi) asin(sqrt(x)).
        for x in (0.01, 0.3, 0.5, 0.95):
            assert stats.regularised_incomplete_beta(0.5, 0.5, x) == pytest.approx(
                2 / math.pi * math.asin(math.sqrt(x))
            )

    def test_is_zero_and_one_at_the_ends(self) -> None:
        assert stats.regularised_incomplete_beta(2, 5, 0.0) == 0.0
        assert stats.regularised_incomplete_beta(2, 5, 1.0) == 1.0

    @given(
        data=st.data(),
        trials=st.integers(1, 300),
        share=st.floats(0.001, 0.999),
    )
    def test_is_the_binomial_distribution(
        self, data: st.DataObject, trials: int, share: float
    ) -> None:
        failures = data.draw(st.integers(0, trials - 1))

        through_beta = 1 - stats.regularised_incomplete_beta(
            failures + 1, trials - failures, share
        )

        assert through_beta == pytest.approx(
            _binomial_at_most(failures, trials, share), abs=1e-9
        )

    @given(
        share=st.floats(0.001, 0.999),
        a=st.floats(0.5, 500),
        b=st.floats(0.5, 500),
    )
    def test_the_quantile_undoes_it(self, share: float, a: float, b: float) -> None:
        x = stats.beta_quantile(share, a, b)

        assert stats.regularised_incomplete_beta(a, b, x) == pytest.approx(
            share, abs=1e-9
        )


class TestClopperPearsonUpper:
    @pytest.mark.parametrize(
        ("failures", "trials", "upper"),
        [(81, 263, 0.3676), (15, 148, 0.1617), (0, 20, 0.1684), (1, 29, 0.1776)],
    )
    def test_matches_published_values(
        self, failures: int, trials: int, upper: float
    ) -> None:
        # Newcombe 1998, table I, method 5 ("exact"): two-sided 95 % intervals, so
        # each upper limit is the one-sided bound at 97.5 %.
        bound = stats.clopper_pearson_upper(failures, trials, confidence=0.975)

        assert bound == pytest.approx(upper, abs=0.00005)

    def test_no_failure_has_a_closed_form(self) -> None:
        assert stats.clopper_pearson_upper(0, 3000) == pytest.approx(
            1 - 0.05 ** (1 / 3000)
        )

        assert stats.clopper_pearson_upper(0, 3000) == stats.rule_of_three(3000)

    def test_no_failure_is_just_under_three_over_n(self) -> None:
        exact = stats.clopper_pearson_upper(0, 3000)

        assert exact < 3 / 3000
        assert exact == pytest.approx(3 / 3000, rel=0.002)

    def test_the_closed_form_and_the_beta_quantile_agree(self) -> None:
        assert stats.beta_quantile(0.95, 1, 300) == pytest.approx(
            stats.clopper_pearson_upper(0, 300)
        )

    def test_every_trial_failing_bounds_nothing(self) -> None:
        assert stats.clopper_pearson_upper(7, 7) == 1.0

    @given(data=st.data(), trials=st.integers(1, 400))
    def test_seeing_so_few_failures_at_the_bound_has_probability_five_percent(
        self, data: st.DataObject, trials: int
    ) -> None:
        failures = data.draw(st.integers(0, trials - 1))

        bound = stats.clopper_pearson_upper(failures, trials)

        assert _binomial_at_most(failures, trials, bound) == pytest.approx(
            0.05, abs=1e-9
        )

    @given(data=st.data(), trials=st.integers(2, 400))
    def test_one_more_failure_raises_the_bound(
        self, data: st.DataObject, trials: int
    ) -> None:
        failures = data.draw(st.integers(0, trials - 2))

        assert stats.clopper_pearson_upper(
            failures + 1, trials
        ) > stats.clopper_pearson_upper(failures, trials)


class TestPosterior:
    def test_a_uniform_prior_and_no_failure_have_a_closed_form(self) -> None:
        # The posterior is Beta(1, n + 1), below p with probability
        # 1 - (1 - p)^(n + 1).
        assert stats.posterior_upper(0, 3000) == pytest.approx(1 - 0.05 ** (1 / 3001))

    def test_the_jeffreys_bound_matches_a_closed_form(self) -> None:
        # After one trial without failure the posterior is Beta(1/2, 3/2), whose
        # distribution function is (2 / pi) (asin(sqrt(x)) + sqrt(x (1 - x))).
        x = stats.posterior_upper(0, 1, prior=stats.JEFFREYS_PRIOR)

        assert 2 / math.pi * (
            math.asin(math.sqrt(x)) + math.sqrt(x * (1 - x))
        ) == pytest.approx(0.95)

    def test_the_jeffreys_bound_is_below_the_uniform_one(self) -> None:
        # The Jeffreys prior puts more weight near zero.
        assert stats.posterior_upper(
            0, 3000, prior=stats.JEFFREYS_PRIOR
        ) < stats.posterior_upper(0, 3000)

    def test_before_any_trial_the_bound_is_the_prior_quantile(self) -> None:
        assert stats.posterior_upper(0, 0) == pytest.approx(0.95)

    def test_the_rule_of_succession(self) -> None:
        # Laplace: after n passes the next one passes with (n + 1) / (n + 2).
        assert stats.probability_failure_free(0, 0, 1) == pytest.approx(1 / 2)
        assert stats.probability_failure_free(0, 3000, 1) == pytest.approx(3001 / 3002)

    def test_a_year_of_weeks_ahead(self) -> None:
        assert stats.probability_failure_free(0, 3000, 52) == pytest.approx(3001 / 3053)

    def test_the_next_trial_under_the_jeffreys_prior(self) -> None:
        # The posterior mean of the failure probability is (k + 1/2) / (n + 1).
        ahead = stats.probability_failure_free(2, 10, 1, prior=stats.JEFFREYS_PRIOR)

        assert ahead == pytest.approx(1 - 2.5 / 11)

    @given(
        data=st.data(),
        trials=st.integers(0, 5000),
        ahead=st.integers(1, 500),
    )
    def test_further_ahead_is_less_certain(
        self, data: st.DataObject, trials: int, ahead: int
    ) -> None:
        failures = data.draw(st.integers(0, trials))
        nearer = stats.probability_failure_free(failures, trials, ahead)
        further = stats.probability_failure_free(failures, trials, ahead + 1)

        # After many failures both values are too small for a float to tell apart,
        # and from about 1,200 failures with 300 trials ahead both are 0.0.
        too_small_to_compare = nearer <= sys.float_info.min

        assert further <= nearer
        assert further < nearer or too_small_to_compare

    def test_two_values_too_small_for_a_float_are_equal(self) -> None:
        # The case the nightly exploration found on 2026-12-07.
        assert stats.probability_failure_free(1199, 1199, 299) == 0.0
        assert stats.probability_failure_free(1199, 1199, 300) == 0.0

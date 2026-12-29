"""The names of the metrics are a contract with the alert rules and the dashboard, and
their labels are the one way in which a value of a request could reach a scraper."""

import re
import subprocess
import sys

import pytest

from app import metrics
from app.metrics import Counter
from app.metrics import Gauge
from app.metrics import Histogram

FROZEN = {
    "aid_ready": set(),
    "aid_odd_sources": {"state"},
    "aid_last_enqueue_timestamp_seconds": set(),
    "aid_database_failover_unsafe": set(),
    "aid_database_commits_hang": set(),
    "aid_http_requests_total": {"route", "method", "status"},
    "aid_http_request_seconds": {"route"},
    "aid_oidc_logins_total": {"outcome"},
    "aid_content_runs_total": {"outcome"},
    "aid_content_stage_seconds": {"stage"},
    "aid_edition_age_seconds": set(),
    "aid_edition_entries": set(),
    "aid_llm_calls_total": {"stage", "outcome"},
    "aid_llm_tokens_total": {"kind"},
    "aid_llm_fallback_ratio": set(),
    "aid_deliveries_total": {"state"},
    "aid_delivery_queue_depth": {"state"},
    "aid_delivery_oldest_queued_seconds": set(),
    "aid_delivery_held_by_cap": set(),
    "aid_delivery_lateness_seconds": set(),
    "aid_delivery_build_seconds": set(),
    "aid_email_batches_total": {"outcome"},
    "aid_email_send_seconds": set(),
    "aid_email_provider_responses_total": {"status"},
    "aid_email_events_total": {"type"},
    "aid_outbox_depth": set(),
    "aid_sections_under_budget_total": set(),
    "aid_db_pool_in_use": set(),
    "aid_db_pool_size": set(),
    "aid_flag": {"name"},
    "aid_mail_unwelcome_level": {"mail", "event"},
    "aid_account_mail_limited_total": {"budget"},
    "aid_lease_lost_total": {"name"},
    "aid_last_tick_timestamp_seconds": set(),
    "aid_last_content_success_timestamp_seconds": set(),
    "aid_maintenance_age_seconds": set(),
    "aid_keywords_not_admitted": set(),
    "aid_delivery_deferred_total": {"reason"},
    "aid_breaker_open": set(),
    "aid_outbox_oldest_seconds": set(),
    "aid_email_conflicts_total": set(),
}
_PRIVATE = (
    "reader@example.org",
    "0192f0c1-7e1a-7c3b-9d2e-3f4a5b6c7d8e",
    "/feedback?token=abc",
    "203.0.113.7",
)


def _record(metric: Counter | Gauge | Histogram, labels: dict[str, str]) -> None:
    match metric:
        case Counter():
            metric.increment(**labels)
        case Gauge():
            metric.set(1, **labels)
        case Histogram():
            metric.observe(1, **labels)


class TestRegistry:
    def test_the_names_and_labels_are_the_frozen_ones(self) -> None:
        assert {metric.name: set(metric.labels) for metric in metrics.ALL} == FROZEN

    @pytest.mark.parametrize("metric", metrics.ALL, ids=lambda metric: metric.name)
    def test_no_label_can_carry_an_id_or_an_address(
        self, metric: Counter | Gauge | Histogram
    ) -> None:
        for private in _PRIVATE:
            _record(metric, dict.fromkeys(metric.labels, private))

        rendered = metrics.render().decode()

        assert metric.name in rendered
        assert not any(private in rendered for private in _PRIVATE)

        assert all(
            re.fullmatch(r"[A-Za-z0-9_/-]+", value) is not None
            for values in metric.labels.values()
            for value in values
        )

    def test_a_known_value_is_kept_and_an_unknown_or_missing_one_is_other(
        self,
    ) -> None:
        metrics.HTTP_REQUESTS.increment(3, route="/quiz", method="GET", status="299")
        metrics.HTTP_REQUESTS.increment(route="/quiz", method="BREW", status="298")
        metrics.HTTP_REQUESTS.increment(route="/quiz", status="297")
        rendered = metrics.render().decode()

        assert (
            'aid_http_requests_total{method="GET",route="/quiz",status="299"} 3.0'
            in rendered
        )

        assert 'method="other",route="/quiz",status="298"' in rendered
        assert 'method="other",route="/quiz",status="297"' in rendered

    def test_the_delivery_objective_is_a_boundary_of_the_lateness(self) -> None:
        metrics.DELIVERY_LATENESS_SECONDS.observe(1)

        assert 'aid_delivery_lateness_seconds_bucket{le="2700.0"}' in (
            metrics.render().decode()
        )


def test_a_new_process_shows_the_series_of_its_counters_at_zero() -> None:
    """In a process of its own, since the tests before this one have counted."""

    rendered = subprocess.run(
        [
            sys.executable,
            "-c",
            "from app import metrics; print(metrics.render().decode())",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    for series in (
        'aid_deliveries_total{state="expired"} 0.0',
        'aid_content_runs_total{outcome="gated"} 0.0',
        'aid_lease_lost_total{name="content"} 0.0',
        'aid_llm_calls_total{outcome="budget_spent",stage="score"} 0.0',
        'aid_email_batches_total{outcome="quota"} 0.0',
        'aid_email_events_total{type="bounced_hard"} 0.0',
    ):
        assert series in rendered

    assert "aid_http_requests_total{" not in rendered
    assert "aid_email_provider_responses_total{" not in rendered
    assert 'other"' not in rendered

"""Tests for the winch qualification rules (design §7.3 and §7.4)."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from app.models.winch import QualificationRecord, QualificationStatus
from app.winch import policy

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
FAR = NOW + timedelta(days=365)


def status(state, expiry=FAR):
    """A cached qualification status."""
    return QualificationStatus(state=state, expiry=expiry)


def assert_refused(excinfo, code):
    """The refusal is a 403 with the given stable code and a readable message."""
    assert excinfo.value.status_code == 403
    assert excinfo.value.detail["code"] == code
    assert excinfo.value.detail["detail"]


class TestEffectiveState:
    """Effective state is worked out from the cache on every read."""

    def test_green_far_from_expiry_stays_green(self):
        """Green far from expiry stays green."""
        assert policy.effective_state(status("green"), NOW) == "green"

    def test_green_within_30_days_is_amber(self):
        """Green within 30 days is amber."""
        near = status("green", NOW + timedelta(days=10))
        assert policy.effective_state(near, NOW) == "amber"

    def test_green_exactly_30_days_out_is_amber(self):
        """Green exactly 30 days out is amber."""
        edge = status("green", NOW + timedelta(days=30))
        assert policy.effective_state(edge, NOW) == "amber"

    def test_green_31_days_out_stays_green(self):
        """Green 31 days out stays green."""
        clear = status("green", NOW + timedelta(days=31))
        assert policy.effective_state(clear, NOW) == "green"

    @pytest.mark.parametrize("state", ["green", "amber"])
    def test_valid_state_past_expiry_is_red(self, state):
        """Valid state past expiry is red."""
        expired = status(state, NOW - timedelta(seconds=1))
        assert policy.effective_state(expired, NOW) == "red"

    def test_expiry_equal_to_now_is_red(self):
        """Expiry equal to now is red."""
        assert policy.effective_state(status("green", NOW), NOW) == "red"

    def test_state_is_case_insensitive(self):
        """State is case insensitive."""
        assert policy.effective_state(status("Green"), NOW) == "green"

    def test_naive_expiry_is_treated_as_utc(self):
        """Naive expiry is treated as utc."""
        naive = status("green", (NOW - timedelta(days=1)).replace(tzinfo=None))
        assert policy.effective_state(naive, NOW) == "red"

    def test_valid_state_without_expiry_is_kept(self):
        """Valid state without expiry is kept."""
        assert policy.effective_state(status("amber", None), NOW) == "amber"

    def test_nil_state_is_none(self):
        """Nil state is none."""
        assert policy.effective_state(QualificationStatus(), NOW) is None

    @pytest.mark.parametrize(
        "state, valid",
        [("green", True), ("amber", True), ("red", False), ("grey", False)],
    )
    def test_only_green_and_amber_are_valid(self, state, valid):
        """Only green and amber are valid."""
        assert policy.is_valid(status(state), NOW) is valid

    def test_nil_is_not_valid(self):
        """Nil is not valid."""
        assert policy.is_valid(QualificationStatus(), NOW) is False


class TestEffectiveQualifications:
    """A missing or stale cache blocks everything."""

    def test_record_gives_effective_states(self):
        """Record gives effective states."""
        record = QualificationRecord(
            c005=status("green"),
            e004=status("green", NOW + timedelta(days=5)),
            c003=QualificationStatus(),
            rolling=status("grey"),
            checked_at=NOW,
        )
        assert policy.effective_qualifications(record, NOW) == {
            "c005": "green",
            "e004": "amber",
            "c003": None,
            "rolling": "grey",
        }

    def test_no_cache_is_unavailable(self):
        """No cache is unavailable."""
        with pytest.raises(HTTPException) as excinfo:
            policy.effective_qualifications(None, NOW)
        assert_refused(excinfo, "qualifications_unavailable")

    def test_cache_older_than_7_days_is_unavailable(self):
        """Cache older than 7 days is unavailable."""
        record = QualificationRecord(checked_at=NOW - timedelta(days=7, seconds=1))
        with pytest.raises(HTTPException) as excinfo:
            policy.effective_qualifications(record, NOW)
        assert_refused(excinfo, "qualifications_unavailable")

    def test_cache_6_days_old_is_used(self):
        """Cache 6 days old is used."""
        record = QualificationRecord(checked_at=NOW - timedelta(days=6))
        assert policy.effective_qualifications(record, NOW)["c005"] is None

    def test_record_reads_firestore_camel_case(self):
        """Record reads firestore camel case."""
        record = QualificationRecord.model_validate(
            {"c005": {"state": "green", "expiry": FAR}, "checkedAt": NOW}
        )
        assert record.checked_at == NOW
        assert record.c005.state == "green"

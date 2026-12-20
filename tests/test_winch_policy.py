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
        expired = status(state, NOW - timedelta(days=1))
        assert policy.effective_state(expired, NOW) == "red"

    def test_expires_today_is_still_valid(self):
        """STARS expiries are dates, valid through their last day (as roster does)."""
        today = status("green", datetime(2026, 12, 20))
        assert policy.effective_state(today, NOW) == "amber"

    def test_expiry_timestamp_later_today_is_still_valid(self):
        """STARS stamps expiries 01:00; that day is still valid all day."""
        stamped = status("green", datetime(2026, 12, 20, 1, 0, tzinfo=UTC))
        assert policy.effective_state(stamped, NOW) == "amber"

    def test_expired_yesterday_in_london_is_red(self):
        """A summer expiry stored as 23:00 UTC is the next London day."""
        summer_now = datetime(2026, 6, 20, 12, 0, tzinfo=UTC)
        stored = status("green", datetime(2026, 6, 19, 23, 0, tzinfo=UTC))
        assert policy.effective_state(stored, summer_now) == "amber"
        gone = status("green", datetime(2026, 6, 19, 22, 0, tzinfo=UTC))
        assert policy.effective_state(gone, summer_now) == "red"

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
        rec = QualificationRecord(
            c005=status("green"),
            e004=status("green", NOW + timedelta(days=5)),
            c003=QualificationStatus(),
            rolling=status("grey"),
            checked_at=NOW,
        )
        assert policy.effective_qualifications(rec, NOW) == {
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
        rec = QualificationRecord(checked_at=NOW - timedelta(days=7, seconds=1))
        with pytest.raises(HTTPException) as excinfo:
            policy.effective_qualifications(rec, NOW)
        assert_refused(excinfo, "qualifications_unavailable")

    def test_cache_6_days_old_is_used(self):
        """Cache 6 days old is used."""
        rec = QualificationRecord(checked_at=NOW - timedelta(days=6))
        assert policy.effective_qualifications(rec, NOW)["c005"] is None

    def test_record_reads_firestore_camel_case(self):
        """Record reads firestore camel case."""
        rec = QualificationRecord.model_validate(
            {"c005": {"state": "green", "expiry": FAR}, "checkedAt": NOW}
        )
        assert rec.checked_at == NOW
        assert rec.c005.state == "green"


# Qualification states the brief asks every row to cover. "expired" is a cached
# green whose expiry has passed; "nil" is a qualification the person doesn't hold.
VALID = {"green": status("green"), "amber": status("amber")}
INVALID = {
    "red": status("red"),
    "grey": status("grey"),
    "nil": QualificationStatus(),
    "expired": status("green", NOW - timedelta(days=1)),
}


def record(**quals):
    """A fresh cache with rolling currency green unless given."""
    quals.setdefault("rolling", status("green"))
    return QualificationRecord(checked_at=NOW, **quals)


def sign_on_alone(rec, now):
    """Sign on without a trainee."""
    return policy.check_sign_on(rec, now, with_trainee=False)


def sign_on_with_trainee(rec, now):
    """Sign on with a trainee."""
    return policy.check_sign_on(rec, now, with_trainee=True)


def launch_for_trainee(rec, now):
    """Record a launch under the trainee; `rec` is the sign-on instructor's."""
    return policy.check_launch(rec, now, for_trainee=True)


def cable_check_for_trainee(rec, now):
    """Today's trainee signs the cable check; `rec` is their instructor's."""
    return policy.check_cable_check(rec, now, for_trainee=True)


def finish_for_trainee(rec, now):
    """Today's trainee finishes the day; `rec` is their instructor's."""
    return policy.check_finish(rec, now, for_trainee=True)


# (action, quals held green alongside, the qualification under test, code when
# that one isn't valid). Doing anything yourself needs C005. An instructor (E004
# or C003) may sign on with a trainee, and then only the trainee acts.
ROWS = [
    (policy.check_daily_inspection, (), "c005", "c005_required"),
    (sign_on_alone, (), "c005", "c005_required"),
    (sign_on_with_trainee, (), "e004", "instructor_qual_required"),
    (sign_on_with_trainee, (), "c003", "instructor_qual_required"),
    (sign_on_with_trainee, ("c005",), "e004", "trainee_not_allowed"),
    (policy.check_launch, (), "c005", "c005_required"),
    (launch_for_trainee, (), "e004", "instructor_qual_required"),
    (launch_for_trainee, (), "c003", "instructor_qual_required"),
    (policy.check_cable_check, (), "c005", "c005_required"),
    (cable_check_for_trainee, (), "e004", "instructor_qual_required"),
    (cable_check_for_trainee, (), "c003", "instructor_qual_required"),
    (policy.check_finish, (), "c005", "c005_required"),
    (finish_for_trainee, (), "e004", "instructor_qual_required"),
    (finish_for_trainee, (), "c003", "instructor_qual_required"),
]
ROW_IDS = [f"{check.__name__}-{qual}-{len(also)}" for check, also, qual, _ in ROWS]


def held(also, qual, value, **extra):
    """A fresh cache with `also` green and `qual` set to `value`."""
    return record(**{name: status("green") for name in also}, **{qual: value}, **extra)


class TestActionRows:
    """Every row of design §7.4, with each qualification state."""

    @pytest.mark.parametrize("check, also, qual, _code", ROWS, ids=ROW_IDS)
    @pytest.mark.parametrize("state", VALID)
    def test_allowed_with_valid_qualification(self, check, also, qual, _code, state):
        """The action is allowed when the qualification is green or amber."""
        assert check(held(also, qual, VALID[state]), NOW) is None

    @pytest.mark.parametrize("row", ROWS, ids=ROW_IDS)
    @pytest.mark.parametrize("state", INVALID)
    def test_refused_with_invalid_qualification(self, row, state):
        """Red, grey, nil or expired is refused with the row's code."""
        check, also, qual, code = row
        with pytest.raises(HTTPException) as excinfo:
            check(held(also, qual, INVALID[state]), NOW)
        assert_refused(excinfo, code)

    @pytest.mark.parametrize("check, also, qual, _code", ROWS, ids=ROW_IDS)
    @pytest.mark.parametrize("state", INVALID)
    def test_refused_without_rolling_currency(self, check, also, qual, _code, state):
        """Every action but repair needs valid rolling currency."""
        rec = held(also, qual, status("green"), rolling=INVALID[state])
        with pytest.raises(HTTPException) as excinfo:
            check(rec, NOW)
        assert_refused(excinfo, "rolling_currency_invalid")

    @pytest.mark.parametrize("row", ROWS, ids=ROW_IDS)
    @pytest.mark.parametrize("state", VALID)
    def test_allowed_with_amber_rolling_currency(self, row, state):
        """Green or amber rolling currency is fine."""
        check, also, qual, _ = row
        rec = held(also, qual, status("green"), rolling=VALID[state])
        assert check(rec, NOW) is None

    @pytest.mark.parametrize("check, _also, _qual, _code", ROWS, ids=ROW_IDS)
    def test_refused_with_no_cache(self, check, _also, _qual, _code):
        """No cache at all is refused."""
        with pytest.raises(HTTPException) as excinfo:
            check(None, NOW)
        assert_refused(excinfo, "qualifications_unavailable")

    @pytest.mark.parametrize("check, also, qual, _code", ROWS, ids=ROW_IDS)
    def test_refused_with_stale_cache(self, check, also, qual, _code):
        """A cache over 7 days old counts as no cache."""
        rec = held(also, qual, status("green"))
        rec.checked_at = NOW - timedelta(days=8)
        with pytest.raises(HTTPException) as excinfo:
            check(rec, NOW)
        assert_refused(excinfo, "qualifications_unavailable")


INSTRUCTOR_ONLY = record(e004=status("green"), c003=status("green"))


class TestInstructorQuals:
    """An instructor without C005 can only sign on so their trainee can act."""

    @pytest.mark.parametrize(
        "check",
        [
            policy.check_daily_inspection,
            policy.check_launch,
            policy.check_cable_check,
            policy.check_finish,
        ],
    )
    def test_instructor_without_c005_cannot_act_themselves(self, check):
        """E004 and C003 without C005 can't do anything in person."""
        with pytest.raises(HTTPException) as excinfo:
            check(INSTRUCTOR_ONLY, NOW)
        assert_refused(excinfo, "c005_required")

    def test_instructor_without_c005_must_have_trainee(self):
        """Signing on alone needs C005; an instructor without it needs a trainee."""
        with pytest.raises(HTTPException) as excinfo:
            sign_on_alone(INSTRUCTOR_ONLY, NOW)
        assert_refused(excinfo, "trainee_required")

    @pytest.mark.parametrize(
        "check",
        [
            sign_on_with_trainee,
            launch_for_trainee,
            cable_check_for_trainee,
            finish_for_trainee,
        ],
    )
    def test_instructor_without_c005_lets_trainee_act(self, check):
        """With a trainee, the instructor's E004 or C003 is what counts."""
        assert check(INSTRUCTOR_ONLY, NOW) is None

    def test_c005_and_e004_may_sign_on_either_way(self):
        """C005 and E004 may sign on alone or with a trainee."""
        rec = record(c005=status("green"), e004=status("amber"))
        assert sign_on_alone(rec, NOW) is None
        assert sign_on_with_trainee(rec, NOW) is None


def repair(worker=None, supervisor=None, worker_id="w1", supervisor_id="s1"):
    """Check a repair with the given worker and supervisor caches."""
    return policy.check_repair(worker_id, worker, supervisor_id, supervisor, NOW)


def c005(state):
    """A cache holding C005 in the given state and no rolling currency."""
    qual = VALID.get(state) or INVALID[state]
    return QualificationRecord(checked_at=NOW, c005=qual)


class TestRepair:
    """Worker and supervisor both need C005; rolling currency isn't needed."""

    @pytest.mark.parametrize("worker", VALID)
    @pytest.mark.parametrize("supervisor", VALID)
    def test_allowed_with_valid_c005_and_no_rolling(self, worker, supervisor):
        """Allowed with valid C005 and no rolling."""
        assert repair(c005(worker), c005(supervisor)) is None

    @pytest.mark.parametrize("state", INVALID)
    def test_worker_without_c005_is_refused(self, state):
        """Worker without C005 is refused."""
        with pytest.raises(HTTPException) as excinfo:
            repair(c005(state), c005("green"))
        assert_refused(excinfo, "repair_worker_unqualified")

    @pytest.mark.parametrize("state", INVALID)
    def test_supervisor_without_c005_is_refused(self, state):
        """Supervisor without C005 is refused."""
        with pytest.raises(HTTPException) as excinfo:
            repair(c005("green"), c005(state))
        assert_refused(excinfo, "repair_supervisor_unqualified")

    @pytest.mark.parametrize("qual", ["e004", "c003"])
    def test_instructor_qual_does_not_count_for_repair(self, qual):
        """Instructor qual does not count for repair."""
        worker = QualificationRecord(checked_at=NOW, **{qual: status("green")})
        with pytest.raises(HTTPException) as excinfo:
            repair(worker, c005("green"))
        assert_refused(excinfo, "repair_worker_unqualified")

    @pytest.mark.parametrize("qual", ["e004", "c003"])
    @pytest.mark.parametrize("state", [*INVALID, "no cache"])
    def test_trainee_worker_allowed_under_instructor(self, qual, state):
        """A trainee with no quals may work under a C005 instructor supervisor."""
        worker = None if state == "no cache" else c005(state)
        instructor = QualificationRecord(
            checked_at=NOW, c005=status("green"), **{qual: status("amber")}
        )
        assert repair(worker, instructor) is None

    @pytest.mark.parametrize("state", INVALID)
    def test_instructor_supervisor_still_needs_c005(self, state):
        """E004 without C005 can't supervise, even with a C005 worker."""
        supervisor = QualificationRecord(
            checked_at=NOW, c005=INVALID[state], e004=status("green")
        )
        with pytest.raises(HTTPException) as excinfo:
            repair(c005("green"), supervisor)
        assert_refused(excinfo, "repair_supervisor_unqualified")

    def test_worker_cannot_supervise_themselves(self):
        """Worker cannot supervise themselves."""
        with pytest.raises(HTTPException) as excinfo:
            repair(c005("green"), c005("green"), worker_id="p1", supervisor_id="p1")
        assert_refused(excinfo, "repair_same_person")

    @pytest.mark.parametrize(
        "worker, supervisor",
        [(None, c005("green")), (c005("green"), None)],
        ids=["worker", "supervisor"],
    )
    def test_no_cache_is_unavailable(self, worker, supervisor):
        """No cache is unavailable."""
        with pytest.raises(HTTPException) as excinfo:
            repair(worker, supervisor)
        assert_refused(excinfo, "qualifications_unavailable")


A = policy.Action


class TestAllowedActions:
    """What GET /me tells EAGLE the caller may do."""

    def test_c005_only(self):
        """C005 only."""
        assert policy.allowed_actions(record(c005=status("green")), NOW) == {
            A.DAILY_INSPECTION,
            A.SIGN_ON,
            A.LAUNCH,
            A.CABLE_CHECK,
            A.FINISH,
            A.REPAIR,
        }

    def test_instructor_only_may_only_sign_on_with_trainee(self):
        """E004 and C003 without C005 only let you sign on with a trainee."""
        assert policy.allowed_actions(INSTRUCTOR_ONLY, NOW) == {A.SIGN_ON_WITH_TRAINEE}

    def test_everything(self):
        """Everything."""
        rec = record(c005=status("green"), e004=status("green"), c003=status("green"))
        assert policy.allowed_actions(rec, NOW) == set(A)

    def test_c005_without_rolling_can_only_repair(self):
        """C005 without rolling can only repair."""
        rec = record(c005=status("green"), rolling=QualificationStatus())
        assert policy.allowed_actions(rec, NOW) == {A.REPAIR}

    def test_nothing_held(self):
        """Nothing held."""
        assert policy.allowed_actions(record(), NOW) == set()

    def test_no_cache_allows_nothing(self):
        """No cache allows nothing."""
        assert policy.allowed_actions(None, NOW) == set()

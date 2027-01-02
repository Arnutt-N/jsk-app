"""Who may close, reject and reopen a case, and what the case page shows afterwards.

Owner decision 2027-01-02: an agent closes and rejects their own cases, heads
check afterwards. Settings can require a head or director for any of these steps.
"""
import asyncio
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from sqlalchemy import update

from app.core import permissions
from app.db import session as db_session
from app.models.service_request import RequestStatus, ServiceRequest
from tests.staff_accounts import Staff

REASON = "ไม่อยู่ในอำนาจหน้าที่"
AFTER_START = (RequestStatus.IN_PROGRESS, RequestStatus.AWAITING_APPROVAL)


def set_status(staff: Staff, role: str, case: int, status: str, **extra: object):
    return staff[role].patch(f"/admin/requests/{case}", {"status": status, **extra})


def outcome(staff: Staff, role: str, case: int) -> dict | None:
    return staff[role].get(f"/admin/requests/{case}").json()["outcome"]


@contextmanager
def needs_supervisor(staff: Staff, key: str) -> Iterator[None]:
    """Turn a step's switch on through the settings page's own route, then off again."""
    path = "/admin/settings/permissions"
    rules = {rule["key"]: rule for rule in staff["ADMIN"].get(path).json()["rules"]}
    before = rules[key]
    after = {**before, "allowed_roles": [r for r in before["allowed_roles"] if r != "AGENT"]}
    assert staff["ADMIN"].patch(path, {"updates": [after]}).status_code == 200
    try:
        yield
    finally:
        staff["ADMIN"].patch(path, {"updates": [before]})


# --- closing and rejecting ---------------------------------------------------


@pytest.mark.parametrize("status", AFTER_START)
def test_agent_closes_their_own_case_without_a_supervisor(staff: Staff, status: RequestStatus) -> None:
    case = staff.new_case("AGENT", status)

    assert set_status(staff, "AGENT", case, "COMPLETED").status_code == 200

    closed = outcome(staff, "HEAD", case)
    assert closed["by_name"] == "ทดสอบ AGENT"
    assert closed["at"] is not None
    assert closed["reason"] is None


def test_agent_cannot_close_a_case_they_have_not_started(staff: Staff) -> None:
    case = staff.new_case("AGENT")

    assert set_status(staff, "AGENT", case, "COMPLETED").status_code == 422


def test_agent_rejects_their_own_case_and_the_head_sees_why(staff: Staff) -> None:
    case = staff.new_case("AGENT")

    response = set_status(staff, "AGENT", case, "REJECTED", reason=f"  {REASON} ")

    assert response.status_code == 200
    rejected = outcome(staff, "HEAD", case)
    assert (rejected["by_name"], rejected["reason"]) == ("ทดสอบ AGENT", REASON)


@pytest.mark.parametrize("role", ["AGENT", "ADMIN"])
@pytest.mark.parametrize("extra", [{}, {"reason": None}, {"reason": "   "}])
def test_nobody_rejects_a_case_without_a_reason(staff: Staff, role: str, extra: dict) -> None:
    case = staff.new_case("AGENT")

    response = set_status(staff, role, case, "REJECTED", **extra)

    assert response.status_code == 422
    assert "เหตุผล" in response.json()["detail"]
    assert staff["HEAD"].get(f"/admin/requests/{case}").json()["status"] == "PENDING"


def test_saving_a_rejected_case_again_needs_no_new_reason(staff: Staff) -> None:
    case = staff.new_case("AGENT")
    set_status(staff, "AGENT", case, "REJECTED", reason=REASON)

    assert set_status(staff, "AGENT", case, "REJECTED", priority="HIGH").status_code == 200
    assert outcome(staff, "AGENT", case)["reason"] == REASON


# --- reopening ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("closed", "target"),
    [("COMPLETED", "IN_PROGRESS"), ("COMPLETED", "AWAITING_APPROVAL"), ("REJECTED", "PENDING")],
)
def test_only_a_supervisor_reopens_a_case(staff: Staff, closed: str, target: str) -> None:
    for role in ("HEAD", "DIRECTOR"):
        case = staff.new_case("AGENT", RequestStatus(closed))

        by_agent = set_status(staff, "AGENT", case, target)
        by_supervisor = set_status(staff, role, case, target)

        assert (by_agent.status_code, by_supervisor.status_code) == (403, 200)


def test_an_open_case_has_no_outcome(staff: Staff) -> None:
    case = staff.new_case("AGENT", RequestStatus.IN_PROGRESS)
    assert outcome(staff, "AGENT", case) is None

    set_status(staff, "AGENT", case, "COMPLETED")
    set_status(staff, "HEAD", case, "IN_PROGRESS")

    assert outcome(staff, "AGENT", case) is None


def test_the_outcome_is_the_last_one(staff: Staff) -> None:
    case = staff.new_case("AGENT", RequestStatus.IN_PROGRESS)
    set_status(staff, "AGENT", case, "REJECTED", reason="ครั้งแรก")
    set_status(staff, "HEAD", case, "PENDING")
    set_status(staff, "HEAD", case, "REJECTED", reason="ครั้งที่สอง")

    last = outcome(staff, "AGENT", case)

    assert (last["by_name"], last["reason"]) == ("ทดสอบ HEAD", "ครั้งที่สอง")


def test_a_case_closed_before_the_log_existed_still_opens(staff: Staff) -> None:
    case = staff.new_case("AGENT", RequestStatus.COMPLETED)

    assert outcome(staff, "AGENT", case) is None


# --- the switches in Settings ------------------------------------------------


def test_closing_can_be_switched_to_need_a_supervisor(staff: Staff) -> None:
    case = staff.new_case("AGENT", RequestStatus.IN_PROGRESS)

    with needs_supervisor(staff, "complete_request"):
        alone = set_status(staff, "AGENT", case, "COMPLETED")
        sent = set_status(staff, "AGENT", case, "AWAITING_APPROVAL")
        skipped = set_status(staff, "AGENT", case, "COMPLETED")
        by_head = set_status(staff, "HEAD", case, "COMPLETED")

    assert [r.status_code for r in (alone, sent, skipped, by_head)] == [403, 200, 403, 200]


def test_rejecting_can_be_switched_to_need_a_supervisor(staff: Staff) -> None:
    case = staff.new_case("AGENT", RequestStatus.IN_PROGRESS)

    with needs_supervisor(staff, "reject_request"):
        by_agent = set_status(staff, "AGENT", case, "REJECTED", reason=REASON)
        by_head = set_status(staff, "HEAD", case, "REJECTED", reason=REASON)

    assert (by_agent.status_code, by_head.status_code) == (403, 200)


def test_a_switch_takes_effect_and_goes_back_without_a_restart(staff: Staff) -> None:
    def may_close() -> bool:
        mine = staff["AGENT"].get("/admin/settings/permissions/me").json()
        return mine["capabilities"]["complete_request"]

    assert may_close()
    with needs_supervisor(staff, "complete_request"):
        assert not may_close()
    assert may_close()


def test_an_agent_cannot_turn_a_switch(staff: Staff) -> None:
    rule = {"key": "complete_request", "allowed_roles": ["SUPER_ADMIN", "AGENT"]}

    response = staff["AGENT"].patch("/admin/settings/permissions", {"updates": [rule]})

    assert response.status_code == 403


def test_an_account_without_a_display_name_is_shown_by_its_username(staff: Staff) -> None:
    case = staff.new_case("AGENT", RequestStatus.IN_PROGRESS)
    set_status(staff, "AGENT", case, "COMPLETED")
    staff.change("AGENT", display_name=None)
    try:
        assert outcome(staff, "HEAD", case)["by_name"] == staff.username("AGENT")
    finally:
        staff.change("AGENT", display_name="ทดสอบ AGENT")


# --- two things at the same moment -------------------------------------------


def test_a_case_closed_a_moment_earlier_is_not_reopened_by_accident(staff: Staff) -> None:
    case = staff.new_case("AGENT", RequestStatus.IN_PROGRESS)

    async def close_while_the_agent_saves(pool: ThreadPoolExecutor) -> Future:
        async with db_session.AsyncSessionLocal() as db:
            await db.execute(
                update(ServiceRequest)
                .where(ServiceRequest.id == case)
                .values(status=RequestStatus.COMPLETED)
            )
            save = pool.submit(set_status, staff, "AGENT", case, "AWAITING_APPROVAL")
            await asyncio.sleep(0.5)  # the agent's save reaches the row before this commit
            await db.commit()
        return save

    with ThreadPoolExecutor(1) as pool:
        response = staff.run(close_while_the_agent_saves, pool).result()

    assert response.status_code == 403
    assert staff["HEAD"].get(f"/admin/requests/{case}").json()["status"] == "COMPLETED"


def test_saving_the_switches_never_falls_back_to_the_defaults(
    staff: Staff, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed_while_loading = []
    load = permissions.load_policy

    async def spy(db):  # noqa: ANN001, ANN202
        allowed_while_loading.append(permissions.can("AGENT", "complete_request"))
        return await load(db)

    with needs_supervisor(staff, "complete_request"):
        monkeypatch.setattr("app.api.v1.endpoints.settings.load_policy", spy)
        with needs_supervisor(staff, "reject_request"):
            pass

    assert allowed_while_loading
    assert not any(allowed_while_loading)

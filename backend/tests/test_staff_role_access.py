"""What each staff role may do with a case, checked through real sign-ins.

Owner decision 2027-01-02: an agent opens and edits only the cases assigned to
them. Managers keep every case, a viewer keeps reading.
"""
import pytest

from app.models.service_request import RequestStatus
from app.models.user import UserRole
from tests.staff_accounts import Staff

# --- cases an agent can see -------------------------------------------------


def test_agent_opens_a_case_assigned_to_them(staff: Staff) -> None:
    case = staff.new_case("AGENT")

    response = staff["AGENT"].get(f"/admin/requests/{case}")

    assert response.status_code == 200
    assert response.json()["phone_number"] == "0800000000"


@pytest.mark.parametrize("assigned_to", [None, "HEAD"])
def test_agent_cannot_open_or_change_any_other_case(staff: Staff, assigned_to: str | None) -> None:
    case = staff.new_case(assigned_to)
    agent = staff["AGENT"]

    codes = [
        agent.get(f"/admin/requests/{case}").status_code,
        agent.patch(f"/admin/requests/{case}", {"status": "ACKNOWLEDGED"}).status_code,
        agent.get(f"/admin/requests/{case}/comments").status_code,
        agent.post(f"/admin/requests/{case}/comments", {"content": "ทดสอบ"}).status_code,
    ]

    assert codes == [403] * 4


def test_agent_gets_not_found_for_a_case_that_does_not_exist(staff: Staff) -> None:
    assert staff["AGENT"].get("/admin/requests/2000000000").status_code == 404


def test_agent_list_holds_only_their_own_cases(staff: Staff) -> None:
    mine, other, unassigned = staff.new_case("AGENT"), staff.new_case("HEAD"), staff.new_case(None)

    path = f"/admin/requests?search={staff.tag}"
    seen_by_agent = {row["id"] for row in staff["AGENT"].get(path).json()}
    seen_by_head = {row["id"] for row in staff["HEAD"].get(path).json()}

    assert mine in seen_by_agent
    assert not seen_by_agent & {other, unassigned}
    assert {mine, other, unassigned} <= seen_by_head


def test_agent_granted_manager_access_sees_every_case(
    staff: Staff, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import permissions

    case = staff.new_case("HEAD")
    everyone = permissions._allowed_for(permissions.KEY_ACCESS_MANAGER_ENDPOINTS) | {UserRole.AGENT}
    real = permissions._allowed_for
    monkeypatch.setattr(
        permissions, "_allowed_for",
        lambda key: everyone if key == permissions.KEY_ACCESS_MANAGER_ENDPOINTS else real(key),
    )

    assert staff["AGENT"].get(f"/admin/requests/{case}").status_code == 200


# --- what an agent may change ------------------------------------------------


def test_agent_works_a_case_up_to_approval_but_cannot_approve_it(staff: Staff) -> None:
    case = staff.new_case("AGENT")
    agent = staff["AGENT"]

    for status in ("ACKNOWLEDGED", "IN_PROGRESS", "AWAITING_APPROVAL"):
        assert agent.patch(f"/admin/requests/{case}", {"status": status}).status_code == 200
    approve = agent.patch(f"/admin/requests/{case}", {"status": "COMPLETED"})
    by_head = staff["HEAD"].patch(f"/admin/requests/{case}", {"status": "COMPLETED"})

    assert approve.status_code == 403
    assert by_head.status_code == 200


def test_agent_cannot_close_a_case_without_sending_it_for_approval(staff: Staff) -> None:
    case = staff.new_case("AGENT", RequestStatus.IN_PROGRESS)

    response = staff["AGENT"].patch(f"/admin/requests/{case}", {"status": "COMPLETED"})

    assert response.status_code == 403


def test_saving_a_closed_case_again_keeps_the_time_it_was_closed(staff: Staff) -> None:
    case = staff.new_case("AGENT", RequestStatus.AWAITING_APPROVAL)
    path = f"/admin/requests/{case}"
    staff["HEAD"].patch(path, {"status": "COMPLETED"})
    closed_at = staff["AGENT"].get(path).json()["completed_at"]

    again = staff["AGENT"].patch(path, {"status": "COMPLETED"})

    assert again.status_code == 200
    assert closed_at is not None
    assert staff["AGENT"].get(path).json()["completed_at"] == closed_at


def test_agent_cannot_change_who_is_responsible_or_who_asked(staff: Staff) -> None:
    case = staff.new_case("AGENT")
    agent, other = staff["AGENT"], staff["HEAD"].user_id

    codes = {
        name: agent.patch(f"/admin/requests/{case}", body).status_code
        for name, body in {
            "assignee": {"assigned_agent_id": other},
            "unassign": {"unassign": True},
            "assigned_by": {"assigned_by_id": other},
            "link citizen": {"user_id": other},
            "unlink citizen": {"unlink_user": True},
            "phone": {"phone_number": "0811111111"},
            "description": {"description": "แก้ไข"},
        }.items()
    }

    assert codes == dict.fromkeys(codes, 403)


def test_agent_comments_on_their_own_case(staff: Staff) -> None:
    case = staff.new_case("AGENT")
    agent = staff["AGENT"]

    created = agent.post(f"/admin/requests/{case}/comments", {"content": "โทรแล้ว"})
    listed = agent.get(f"/admin/requests/{case}/comments")

    assert created.status_code == 200
    assert [row["content"] for row in listed.json()] == ["โทรแล้ว"]


def test_agent_still_cannot_create_delete_or_read_office_figures(staff: Staff) -> None:
    case = staff.new_case("AGENT")
    agent = staff["AGENT"]

    codes = [
        agent.post("/admin/requests", {"firstname": staff.tag}).status_code,
        agent.request("DELETE", f"/admin/requests/{case}").status_code,
        agent.get("/admin/requests/stats").status_code,
        agent.get("/admin/requests/stats/workload").status_code,
    ]

    assert codes == [403] * 4


def test_viewer_reads_every_case_and_changes_none(staff: Staff) -> None:
    case = staff.new_case("AGENT")
    viewer = staff["VIEWER"]

    read = viewer.get(f"/admin/requests/{case}")
    codes = [
        viewer.patch(f"/admin/requests/{case}", {"status": "ACKNOWLEDGED"}).status_code,
        viewer.post(f"/admin/requests/{case}/comments", {"content": "ทดสอบ"}).status_code,
    ]

    assert read.status_code == 200
    assert read.json()["phone_number"] != "0800000000"
    assert codes == [403, 403]


# --- who can be made responsible ----------------------------------------------


@pytest.mark.parametrize("role", [UserRole.VIEWER, UserRole.USER])
def test_an_account_that_cannot_work_on_cases_cannot_be_responsible(
    staff: Staff, role: UserRole
) -> None:
    case = staff.new_case(None)
    target = staff.create(f"target-{role.value}", role)
    body = {"firstname": staff.tag, "assigned_agent_id": target}

    assigned = staff["DIRECTOR"].patch(f"/admin/requests/{case}", {"assigned_agent_id": target})
    created = staff["ADMIN"].post("/admin/requests", body)

    assert (assigned.status_code, created.status_code) == (422, 422)


def test_a_disabled_agent_cannot_be_responsible_but_keeps_old_cases(staff: Staff) -> None:
    free, held = staff.new_case(None), staff.new_case("AGENT")
    agent_id = staff["AGENT"].user_id
    director = staff["DIRECTOR"]

    staff.change("AGENT", is_active=False)
    try:
        assigned = director.patch(f"/admin/requests/{free}", {"assigned_agent_id": agent_id})
        offered = director.get("/admin/users/workload?role=AGENT").json()
        # The form sends the whole row back, so the old name must not block the edit.
        edited = director.patch(
            f"/admin/requests/{held}", {"assigned_agent_id": agent_id, "priority": "HIGH"}
        )
    finally:
        staff.change("AGENT", is_active=True)

    assert assigned.status_code == 422
    assert [row["is_active"] for row in offered if row["id"] == agent_id] == [False]
    assert edited.status_code == 200


def test_creating_a_case_for_an_unknown_account_is_refused(staff: Staff) -> None:
    body = {"firstname": staff.tag, "assigned_agent_id": 2000000000}

    assert staff["ADMIN"].post("/admin/requests", body).status_code == 404


# --- records --------------------------------------------------------------------


def test_assigning_a_case_leaves_a_record(staff: Staff) -> None:
    case = staff.new_case(None)
    director, agent, head = staff["DIRECTOR"], staff["AGENT"].user_id, staff["HEAD"].user_id

    director.patch(f"/admin/requests/{case}", {"assigned_agent_id": agent})
    director.patch(f"/admin/requests/{case}", {"assigned_agent_id": head})
    director.patch(f"/admin/requests/{case}", {"assigned_agent_id": head, "priority": "HIGH"})

    rows = staff.audit_rows("assign", case)
    assert [row.details for row in rows] == [
        {"from_agent_id": None, "to_agent_id": agent},
        {"from_agent_id": agent, "to_agent_id": head},
    ]
    assert {row.admin_id for row in rows} == {director.user_id}


def test_creating_a_case_with_a_responsible_person_leaves_a_record(staff: Staff) -> None:
    agent = staff["AGENT"].user_id

    created = staff["ADMIN"].post("/admin/requests", {"firstname": staff.tag, "assigned_agent_id": agent})

    assert created.status_code == 200
    rows = staff.audit_rows("assign", created.json()["id"])
    assert [row.details for row in rows] == [{"from_agent_id": None, "to_agent_id": agent}]


def test_report_downloads_leave_a_record(staff: Staff) -> None:
    admin = staff["ADMIN"]
    window = "start_date=2026-12-01&end_date=2026-12-31"

    csv = admin.get(f"/admin/reports/export?type=operators&{window}")
    pdf = admin.get(f"/admin/reports/export/pdf?report_type=operators&{window}")

    assert (csv.status_code, pdf.status_code) == (200, 200)
    rows = staff.audit_rows("export_report", "operators")
    assert [(row.admin_id, row.details["format"]) for row in rows] == [
        (admin.user_id, "csv"), (admin.user_id, "pdf"),
    ]
    assert all(row.details["start"].startswith("2026-1") for row in rows)


def test_refused_downloads_leave_no_record(staff: Staff) -> None:
    before = len(staff.audit_rows("export_report", None))

    assert staff["HEAD"].get("/admin/reports/export?type=operators").status_code == 403
    assert len(staff.audit_rows("export_report", None)) == before


# --- small tools the chat box needs ----------------------------------------------


@pytest.mark.parametrize("role", ["AGENT", "DIRECTOR", "HEAD", "VIEWER"])
def test_staff_can_read_ready_made_replies(staff: Staff, role: str) -> None:
    assert staff[role].get("/admin/canned-responses").status_code == 200


def test_agent_cannot_write_ready_made_replies(staff: Staff) -> None:
    body = {"shortcut": "/role-test", "title": "ทดสอบ", "content": "ทดสอบ"}

    assert staff["AGENT"].post("/admin/canned-responses", body).status_code == 403


def test_hourly_message_counts_load(staff: Staff) -> None:
    response = staff["ADMIN"].get("/admin/analytics/hourly-stats")

    assert response.status_code == 200, response.text

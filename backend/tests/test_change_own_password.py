"""Staff replace their own password, through the real sign-in and sessions.

The point of the feature is what happens to sessions and sign-in afterwards,
and a fake session cannot show that.
"""
from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest
from httpx import Response

from app.api.v1.endpoints import auth as auth_endpoints
from app.models.user import UserRole
from tests.staff_accounts import API, SignedIn, Staff

GIVEN = "given-by-admin-1"
CHOSEN = "chosen-by-me-22"


@pytest.fixture(params=[UserRole.AGENT, UserRole.VIEWER])
def account(test_client, request) -> Iterator[Staff]:
    staff = Staff(test_client, password=GIVEN)
    try:
        staff.create("own", request.param)
        yield staff
    finally:
        staff.remove()


def _sign_in(account: Staff, password: str) -> SignedIn | None:
    account.client.cookies.clear()
    res = account.client.post(
        f"{API}/auth/login",
        json={"username": account.username("own"), "password": password},
    )
    cookies = dict(res.cookies)
    account.client.cookies.clear()
    if res.status_code == 401:
        return None
    assert res.status_code == 200, res.text
    return SignedIn(account.client, account.user_ids[0], cookies)


def _change(device: SignedIn, current: str, new: str) -> Response:
    return device.post(
        "/auth/change-password", json={"current_password": current, "new_password": new}
    )


def _is_signed_in(device: SignedIn) -> bool:
    return device.get("/auth/me").status_code == 200


def test_new_password_replaces_the_old_one_and_ends_every_session(account):
    this_device = _sign_in(account, GIVEN)
    other_device = _sign_in(account, GIVEN)
    assert _is_signed_in(this_device) and _is_signed_in(other_device)

    res = _change(this_device, GIVEN, CHOSEN)

    assert res.status_code == 200, res.text
    cleared = res.headers.get_list("set-cookie")
    assert len(cleared) == 3 and all("Max-Age=0" in cookie for cookie in cleared)
    assert not _is_signed_in(this_device) and not _is_signed_in(other_device)
    assert _sign_in(account, GIVEN) is None
    assert _is_signed_in(_sign_in(account, CHOSEN))

    audit = account.audit_rows("password_changed", account.user_ids[0])
    assert [row.details for row in audit] == [{}]


@pytest.mark.parametrize(
    "current, new",
    [("not-the-password", CHOSEN), (GIVEN, GIVEN)],
    ids=["wrong current password", "same password again"],
)
def test_refused_change_keeps_the_password_and_the_session(account, current, new):
    device = _sign_in(account, GIVEN)

    res = _change(device, current, new)

    # Not 401: the browser answers a 401 by ending the session.
    assert res.status_code == 400
    assert _is_signed_in(device)
    assert _sign_in(account, GIVEN) is not None


def test_guessing_the_current_password_is_limited(account, monkeypatch):
    device = _sign_in(account, GIVEN)
    limiter = AsyncMock(return_value=True)
    monkeypatch.setattr(auth_endpoints, "_auth_rate_limit_exceeded", limiter)

    assert _change(device, GIVEN, CHOSEN).status_code == 429
    limiter.assert_awaited_once_with(f"change-password:{account.user_ids[0]}")


def test_signing_in_comes_first(test_client):
    test_client.cookies.clear()
    res = test_client.post(
        f"{API}/auth/change-password",
        json={"current_password": GIVEN, "new_password": CHOSEN},
    )
    assert res.status_code == 401

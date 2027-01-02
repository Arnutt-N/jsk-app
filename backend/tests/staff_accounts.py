"""Real staff accounts, one per role, signed in through the real login route.

Role rules live in the gates, the handlers and the session cookies together, so
these tests go through all three instead of overriding a dependency.
"""
import secrets
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field

from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import delete, or_, select, update

from app.core.cookie_auth import CSRF_COOKIE
from app.core.security import get_password_hash
from app.db import session as db_session
from app.models.audit_log import AuditLog
from app.models.auth_session import AuthSession
from app.models.request_comment import RequestComment
from app.models.service_request import RequestStatus, ServiceRequest
from app.models.user import User, UserRole
from app.models.ws_ticket import WsTicket

API = "/api/v1"
STAFF_ROLES = ("SUPER_ADMIN", "ADMIN", "DIRECTOR", "HEAD", "AGENT", "VIEWER")


@dataclass
class SignedIn:
    """One signed-in account with its own cookies on the shared client."""

    client: TestClient
    user_id: int
    cookies: dict[str, str]

    def request(self, method: str, path: str, **kwargs: object) -> Response:
        self.client.cookies.clear()
        cookie = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        headers = {"cookie": cookie, "x-csrf-token": self.cookies[CSRF_COOKIE]}
        response = self.client.request(method, f"{API}{path}", headers=headers, **kwargs)
        self.client.cookies.clear()
        return response

    def get(self, path: str) -> Response:
        return self.request("GET", path)

    def post(self, path: str, json: dict | None = None) -> Response:
        return self.request("POST", path, json=json)

    def patch(self, path: str, json: dict) -> Response:
        return self.request("PATCH", path, json=json)


@dataclass
class Staff:
    """Accounts plus the rows a test makes, so the test can remove them again."""

    client: TestClient
    tag: str = field(default_factory=lambda: f"role{uuid.uuid4().hex[:8]}")
    password: str = field(default_factory=lambda: secrets.token_urlsafe(18))
    accounts: dict[str, SignedIn] = field(default_factory=dict)
    user_ids: list[int] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.password_hash = get_password_hash(self.password)

    def __getitem__(self, role: str) -> SignedIn:
        return self.accounts[role]

    def run(self, function, *args):  # noqa: ANN001, ANN002, ANN201 - any coroutine function
        return self.client.portal.call(function, *args)

    def create(self, name: str, role: UserRole) -> int:
        """An account that nobody signs in to."""
        user_id = self.run(self._insert_user, name, role)
        self.user_ids.append(user_id)
        return user_id

    def sign_in_as(self, role: str) -> None:
        user_id = self.create(role, UserRole(role))
        self.client.cookies.clear()
        response = self.client.post(
            f"{API}/auth/login",
            json={"username": self.username(role), "password": self.password},
        )
        assert response.status_code == 200, response.text
        cookies = dict(response.cookies)
        self.client.cookies.clear()
        self.accounts[role] = SignedIn(self.client, user_id, cookies)

    def username(self, name: str) -> str:
        return f"{self.tag}-{name.lower()}"

    async def _insert_user(self, name: str, role: UserRole) -> int:
        async with db_session.AsyncSessionLocal() as db:
            user = User(
                username=self.username(name),
                display_name=f"ทดสอบ {name}",
                role=role,
                is_active=True,
                hashed_password=self.password_hash,
            )
            db.add(user)
            await db.commit()
            return user.id

    def change(self, name: str, **values: object) -> None:
        """Change the account row directly, as another server process would."""
        self.run(self._update_user, self[name].user_id, values)

    async def _update_user(self, user_id: int, values: dict[str, object]) -> None:
        async with db_session.AsyncSessionLocal() as db:
            await db.execute(update(User).where(User.id == user_id).values(**values))
            await db.commit()

    def new_case(
        self, assigned_to: str | None, status: RequestStatus = RequestStatus.PENDING
    ) -> int:
        agent_id = self[assigned_to].user_id if assigned_to else None
        return self.run(self._insert_case, agent_id, status)

    async def _insert_case(self, agent_id: int | None, status: RequestStatus) -> int:
        async with db_session.AsyncSessionLocal() as db:
            case = ServiceRequest(
                firstname=self.tag, lastname="ทดสอบ", phone_number="0800000000",
                topic_category="ทดสอบ", status=status, assigned_agent_id=agent_id,
            )
            db.add(case)
            await db.commit()
            return case.id

    def audit_rows(self, action: str, resource_id: int | str | None) -> list[AuditLog]:
        return self.run(self._audit_rows, action, None if resource_id is None else str(resource_id))

    async def _audit_rows(self, action: str, resource_id: str | None) -> list[AuditLog]:
        query = select(AuditLog).where(
            AuditLog.action == action, AuditLog.admin_id.in_(self.user_ids)
        ).order_by(AuditLog.id)
        if resource_id is not None:
            query = query.where(AuditLog.resource_id == resource_id)
        async with db_session.AsyncSessionLocal() as db:
            return list((await db.execute(query)).scalars().all())

    def remove(self) -> None:
        self.run(self._remove)

    async def _remove(self) -> None:
        async with db_session.AsyncSessionLocal() as db:
            await db.execute(delete(AuditLog).where(AuditLog.admin_id.in_(self.user_ids)))
            await db.execute(delete(RequestComment).where(RequestComment.user_id.in_(self.user_ids)))
            await db.execute(delete(ServiceRequest).where(
                or_(ServiceRequest.firstname == self.tag, ServiceRequest.assigned_agent_id.in_(self.user_ids))
            ))
            await db.execute(update(AuthSession).where(AuthSession.user_id.in_(self.user_ids)).values(replaced_by_id=None))
            await db.execute(delete(AuthSession).where(AuthSession.user_id.in_(self.user_ids)))
            await db.execute(delete(WsTicket).where(WsTicket.user_id.in_(self.user_ids)))
            await db.execute(delete(User).where(User.id.in_(self.user_ids)))
            await db.commit()


def staff_accounts(client: TestClient) -> Iterator[Staff]:
    """Body of a fixture: one signed-in account per staff role, removed afterwards."""
    staff = Staff(client)
    try:
        for role in STAFF_ROLES:
            staff.sign_in_as(role)
        yield staff
    finally:
        staff.remove()

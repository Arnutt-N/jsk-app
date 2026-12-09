"""The staff reminder claim must return the lease timestamp, never an id.

CI run 47966355294 logged `(4, 4, 'CONFIRMED', ...)` for a query whose second
parameter should have been a datetime: the claim returned the booking id and
the next statement failed with `timestamp with time zone = integer`. These
tests pin the contract and the compile-time choice that removes the ORM
primary-key path from the claim's RETURNING.
"""
from datetime import datetime, timezone

import pytest

from app.services import booking_service
from app.services.booking_service import ReminderClaimTokenError


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeDB:
    def __init__(self, value):
        self.value = value
        self.statements = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _Result(self.value)


@pytest.mark.asyncio
async def test_claim_raises_when_the_token_is_not_a_datetime():
    db = _FakeDB(4)

    with pytest.raises(ReminderClaimTokenError) as excinfo:
        await booking_service.claim_reminder_for_staff(db, 4)

    assert "int" in str(excinfo.value)
    assert "datetime" in str(excinfo.value)


@pytest.mark.asyncio
async def test_claim_passes_a_datetime_through():
    token = datetime.now(timezone.utc)
    db = _FakeDB(token)

    assert await booking_service.claim_reminder_for_staff(db, 4) == token


@pytest.mark.asyncio
async def test_claim_returns_none_when_no_row_was_claimed():
    db = _FakeDB(None)

    assert await booking_service.claim_reminder_for_staff(db, 4) is None


@pytest.mark.asyncio
async def test_claim_update_does_not_use_the_orm_sync_strategy():
    """synchronize_session=False keeps RETURNING to the one requested column."""
    db = _FakeDB(datetime.now(timezone.utc))

    await booking_service.claim_reminder_for_staff(db, 4)

    options = db.statements[0].get_execution_options()
    assert options.get("synchronize_session") is False

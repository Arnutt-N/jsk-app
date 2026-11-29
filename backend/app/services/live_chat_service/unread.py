"""Unread-count helpers for live chat conversations."""
import logging
from datetime import datetime
from typing import Any, Union

from sqlalchemy import DateTime, Integer, String, column, func, select, values
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis_client import redis_client
from app.core.websocket_manager import ConnectionManager
from app.models.message import Message, MessageDirection
from app.services.user_identity_service import (
    child_column,
    child_filter,
    resolve_by_line_id,
    resolve_many_by_line_id,
)

logger = logging.getLogger(__name__)


class UnreadCountsMixin:
    async def get_unread_count(
        self,
        line_user_id: str,
        admin_id: Union[int, str],
        db: AsyncSession,
        user: Any = None,
    ) -> int:
        """Compute unread incoming messages for one admin and conversation.

        ``user`` may be a pre-resolved User row to avoid re-resolving the
        same line_user_id repeatedly (e.g. once per admin in a broadcast
        fan-out). When None, it is resolved here — same behavior as before.
        """
        admin_id_str = str(admin_id)
        raw_read = await redis_client.get(
            ConnectionManager.build_read_key(admin_id_str, line_user_id)
        )
        read_at = None
        if raw_read:
            try:
                read_at = datetime.fromisoformat(raw_read)
            except ValueError:
                read_at = None

        if user is None:
            user = await resolve_by_line_id(db, line_user_id)
        unread_stmt = select(func.count(Message.id)).where(
            child_filter(Message, line_user_id, user.id if user else None),
            Message.direction == MessageDirection.INCOMING,
        )
        if read_at:
            unread_stmt = unread_stmt.where(Message.created_at > read_at)
        return (await db.scalar(unread_stmt)) or 0

    async def get_unread_counts_for_admins(
        self,
        line_user_id: str,
        admin_ids: list[Union[int, str]],
        db: AsyncSession,
        user: Any = None,
        user_id: int | None = None,
    ) -> dict[Union[int, str], int]:
        """Unread counts for one conversation across many admins.

        Parses Redis markers first, skips the full-history count whenever every
        connected admin holds a valid marker, and uses a single scalar count when
        all valid markers share one timestamp (with a ``min_read_at`` lower bound
        otherwise). Returns zero DB work if the LINE user has no persisted row.
        """
        unique_admins = list(dict.fromkeys(admin_ids))
        if not unique_admins:
            return {}

        read_keys = [
            ConnectionManager.build_read_key(str(admin_id), line_user_id)
            for admin_id in unique_admins
        ]
        raw_markers = await redis_client.mget(read_keys)

        parsed_markers: list[tuple[Union[int, str], str, datetime]] = []
        missing_admins: list[Union[int, str]] = []
        for admin_id, raw_marker in zip(unique_admins, raw_markers):
            if raw_marker:
                try:
                    parsed_markers.append(
                        (admin_id, str(admin_id), datetime.fromisoformat(raw_marker))
                    )
                    continue
                except ValueError:
                    pass
            missing_admins.append(admin_id)

        if user is not None:
            owner_id = getattr(user, "id", None)
        elif user_id is not None:
            owner_id = user_id
        else:
            resolved = await resolve_by_line_id(db, line_user_id)
            owner_id = resolved.id if resolved else None

        if owner_id is None:
            return {admin_id: 0 for admin_id in unique_admins}

        counts: dict[Union[int, str], int] = {}

        if missing_admins:
            total = (
                await db.scalar(
                    select(func.count(Message.id)).where(
                        child_filter(Message, line_user_id, owner_id),
                        Message.direction == MessageDirection.INCOMING,
                    )
                )
            ) or 0
            for admin_id in missing_admins:
                counts[admin_id] = int(total)

        if not parsed_markers:
            return counts

        distinct_timestamps = {read_at for _, _, read_at in parsed_markers}
        if len(distinct_timestamps) == 1 and not missing_admins:
            only_read_at = next(iter(distinct_timestamps))
            unread_count = (
                await db.scalar(
                    select(func.count(Message.id)).where(
                        child_filter(Message, line_user_id, owner_id),
                        Message.direction == MessageDirection.INCOMING,
                        Message.created_at > only_read_at,
                    )
                )
            ) or 0
            for admin_id, _, _ in parsed_markers:
                counts[admin_id] = int(unread_count)
            return counts

        min_read_at = min(distinct_timestamps)
        marker = (
            values(
                column("admin_id", String()),
                column("read_at", DateTime(timezone=True)),
                name="admin_read_markers",
            )
            .data([(admin_key, read_at) for _, admin_key, read_at in parsed_markers])
            .alias("admin_read_markers")
        )
        result = await db.execute(
            select(
                marker.c.admin_id,
                func.count(Message.id).label("unread_count"),
            )
            .select_from(Message, marker)
            .where(
                child_filter(Message, line_user_id, owner_id),
                Message.direction == MessageDirection.INCOMING,
                Message.created_at > min_read_at,
                Message.created_at > marker.c.read_at,
            )
            .group_by(marker.c.admin_id)
        )
        by_admin = {str(key): int(value) for key, value in result.all()}
        for admin_id, admin_key, _read_at in parsed_markers:
            counts[admin_id] = by_admin.get(admin_key, 0)

        return counts

    async def get_unread_counts(
        self,
        line_user_ids: list[str],
        admin_id: Union[int, str],
        db: AsyncSession,
    ) -> dict[str, int]:
        """Compute unread incoming messages for multiple conversations in batches."""
        unique_line_user_ids = [line_user_id for line_user_id in dict.fromkeys(line_user_ids) if line_user_id]
        if not unique_line_user_ids:
            return {}

        admin_id_str = str(admin_id)
        read_keys = [
            ConnectionManager.build_read_key(admin_id_str, line_user_id)
            for line_user_id in unique_line_user_ids
        ]
        raw_markers = await redis_client.mget(read_keys)

        counts = {line_user_id: 0 for line_user_id in unique_line_user_ids}
        ids_without_markers: list[str] = []
        ids_with_markers: list[tuple[str, datetime]] = []

        for line_user_id, raw_marker in zip(unique_line_user_ids, raw_markers):
            if not raw_marker:
                ids_without_markers.append(line_user_id)
                continue

            try:
                ids_with_markers.append((line_user_id, datetime.fromisoformat(raw_marker)))
            except ValueError:
                ids_without_markers.append(line_user_id)

        id_to_user: dict[str, int] = await resolve_many_by_line_id(
            db,
            ids_without_markers + [line_user_id for line_user_id, _ in ids_with_markers],
        )
        user_to_id: dict[int, str] = {user_id: line_user_id for line_user_id, user_id in id_to_user.items()}

        msg_col = child_column(Message)

        if ids_without_markers:
            owner_cond = msg_col.in_(
                [id_to_user[line_user_id] for line_user_id in ids_without_markers if line_user_id in id_to_user]
            )
            result = await db.execute(
                select(
                    msg_col,
                    func.count(Message.id).label("unread_count"),
                )
                .where(
                    owner_cond,
                    Message.direction == MessageDirection.INCOMING,
                )
                .group_by(msg_col)
            )
            for key, unread_count in result.all():
                counts[user_to_id.get(key, key)] = int(unread_count)

        if ids_with_markers:
            id_column = column("user_id", Integer())
            marker_rows = [
                (id_to_user[line_user_id], read_at)
                for line_user_id, read_at in ids_with_markers
                if line_user_id in id_to_user
            ]
            if marker_rows:
                marker_values = (
                    values(
                        id_column,
                        column("read_at", DateTime(timezone=True)),
                        name="read_markers",
                    )
                    .data(marker_rows)
                    .alias("read_markers")
                )
                result = await db.execute(
                    select(
                        msg_col,
                        func.count(Message.id).label("unread_count"),
                    )
                    .select_from(Message)
                    .join(
                        marker_values,
                        msg_col == marker_values.c[id_column.name],
                    )
                    .where(
                        Message.direction == MessageDirection.INCOMING,
                        Message.created_at > marker_values.c.read_at,
                    )
                    .group_by(msg_col)
                )
                for key, unread_count in result.all():
                    counts[user_to_id.get(key, key)] = int(unread_count)

        return counts

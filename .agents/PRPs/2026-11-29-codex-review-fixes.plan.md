# PRP Implementation Plan: Codex Codebase Review Fixes (2026-11-29)

> **PRD:** `.agents/PRPs/2026-11-29-codex-review-fixes.prd.md`  
> **Source Review:** `project-log-md/codex/jskapp-codebase-review-20261129.md` (against `main` at `4ac6ba0`, Alembic single head `u1u2v3w4x5y6`)  
> **Rule:** Never merge to `main` automatically (`cd.yml` deploys on push to `main`). Keep PRs stacked/ready with green CI and pause for operator confirmation.

---

## Delivery Architecture (4 Sequential / Stacked PR Units)

### PR 1: `fix/review-p1-email-broadcast-integrity` (Base: `main`)
**Scope:** `#01`, `#02`, Perf (`Due broadcast discovery`, `Schedule writes`), `#16`, pre-existing ruff `I001` in `test_derive_migration_head.py`.

1. **`#01` Email whitespace & PG16 `\v` expression parity**
   - `backend/app/core/email.py`: Define `EMAIL_WHITESPACE_SQL = "chr(32) || chr(9) || chr(10) || chr(13) || chr(12) || chr(11)"`. Use `literal_column(EMAIL_WHITESPACE_SQL)` inside `email_matches()` so PG16 generic plans never degrade `uq_users_email_lower` to `Seq Scan`. Strip with `raw.strip(EMAIL_WHITESPACE).lower()` in `normalize_email()`.
   - `backend/app/models/user.py`: Mirror `literal_column(EMAIL_WHITESPACE_SQL)` in `uq_users_email_lower` index definition for fresh-install parity.
   - `backend/app/api/v1/endpoints/auth.py` & `backend/app/schemas/access_request.py`: Route `_find_admin_by_identifier` through `email_matches()`, `request_access` through `normalize_email()`, and normalize `AccessRequestCreate.email` before `_EMAIL_RE` validation.
   - `backend/scripts/check_review_preflight.py`: Read-only count-only rollout preflight (zero PII).
2. **`#02` + Perf (`Due broadcast discovery`, `Schedule writes`) + `#16` LINE validation**
   - `backend/app/services/line_message_validation.py`: Shared LINE validation (`utf16_length <= 5000`, `https://` URLs `<= 2000`, `alt_text <= 400`, `FlexContainer.from_dict` error trapping, and resolved `OBJECT_REF` message validation).
   - `backend/app/models/broadcast.py`: Add partial index `ix_broadcasts_scheduled_due` on `(scheduled_at, id) WHERE status = 'SCHEDULED' AND scheduled_at IS NOT NULL`.
   - `backend/app/services/broadcast_service.py`: Require `scheduled_content_snapshot` when `status == BroadcastStatus.SCHEDULED` (mark `INVALID` if absent), serialize `_snapshot(snapshot_messages)` once in `schedule_broadcast`, use `.execution_options(synchronize_session=False)` + `_commit_cas_update()` so ORM `UPDATE` executes once (`version` increments `1 -> 2`), and project `select(Broadcast.id)` only in `get_due_scheduled`.
   - `backend/app/tasks/broadcast_scheduler.py` & `backend/scripts/seed_broadcasts.py`: Consume `list[int]` IDs and populate `scheduled_content_snapshot` on seeded scheduled items.
   - `backend/app/api/v1/endpoints/admin_broadcast.py`: Surface `validation_error` on `BroadcastDryRunResponse` without 500s and enforce `validate_draft_payload` across preview, create, edit, schedule, and send.
   - `backend/alembic/versions/20261129_01_fix_email_v_index_and_broadcast_integrity.py` (`revision = "20261129_01_email_bc"`, `down_revision = "u1u2v3w4x5y6"`): Safe duplicate check, backfill `\x0b`/whitespace/case, recreate `uq_users_email_lower`, quarantine un-snapshotted `SCHEDULED` broadcasts to `INVALID`, create `ix_broadcasts_scheduled_due`.
   - `frontend/app/admin/chatbot/broadcast/new/page.tsx` (+ extracted pure validation helper): Enforce text `<= 5000` UTF-16 units, `https://` image URLs, strict Flex JSON `bubble`/`carousel` + `alt_text`, fail closed in `buildContent()`, check `data.messages_valid` in `handleDryRun`, and gate actions accordingly.

**Validation:** Fresh-install + incremental PG16 tests (`vera@x.com`, `era@x.com`, `verav@x.com`, `\x0b`), PG16 `EXPLAIN` (`uq_users_email_lower`, `ix_broadcasts_scheduled_due`), legacy `SCHEDULED` `OBJECT_REF` hold proof, single-`UPDATE` / `version==2` ORM check, `#16` 5000 vs 5001 UTF-16 + Flex + `OBJECT_REF` + Vitest specs, full PR1 pytest/ruff/lint/tsc/vitest.

---

### PR 2: `fix/review-webhook-livechat-recovery` (Stacked on PR 1)
**Scope:** `#03`, `#04`, `#05`, `#12`, `#13`, `#14`, `#17`, Perf (`Live-chat fan-out`).  
**Design Selection (Arena Cross-Judge Winner):** Candidate 2 (`InboundEffectSnapshot` + single-row `WebhookEffect` per-target columns + deep `webhook_effect_service` + DB-free WS/Pub/Sub path) with 3 Candidate 1 grafts:
- Graft 1: Pre-stamped `inbound_claimed_at` on `SKIP LOCKED` batches inside `_recover_pending` before commit so multi-worker recovery never double-dispatches.
- Graft 2: Instance-level `ConnectionManager._fanout_semaphore` acquired **after** `self._socket_locks[ws]` + strict `Outbox(list[OutboxItem])` rejecting untagged callables at `append()`/`extend()` with 4 clean `OutboxKind` values (`REPLY`, `EFFECT_ROOM`, `EFFECT_SIDEBAR`, `EPHEMERAL`, zero `other()` alias).
- Graft 3: `unread.py` `admin_ids` dedup / `owner_id is None` fast-return / single-timestamp scalar `COUNT`, batched `Message`+`User` loading in `recover_pending_effects`, pre-snapshotted Telegram snippets in `live_chat_service/handoff.py`, and `staleForSidebar` guard on `acknowledgeVisibleIncoming`.

**Files & Migration:**
- `backend/alembic/versions/20261129_02_webhook_effect_targets_and_recovery_indexes.py` (`revision = "20261129_02_wh_fx"`, `down_revision = "20261129_01_email_bc"`): Add `room_delivered_at`, `room_attempts`, `room_last_error`, `sidebar_delivered_at`, `sidebar_attempts`, `sidebar_last_error`, `next_attempt_at` on `webhook_effects`; backfill non-null `processed_at` rows cleanly; add ordered/purge indexes (`ix_webhook_events_pending_ordered`, `ix_webhook_effects_pending_claim`, `ix_webhook_effects_created_at`, `ix_messages_unread_count` on `messages` matching `(line_user_id, created_at, id) WHERE direction = 'INCOMING'`).
- `backend/app/core/webhook_timing.py` & `backend/app/core/config.py`: Centralize positive duration bounds and recovery margin validator (`ttl >= grace + claim + 2 * poll_interval`, zero secret values in validation errors).
- `backend/app/models/webhook_effect.py`, `backend/app/models/message.py`, `backend/app/services/webhook_effect_service.py`: Single-source `InboundEffectSnapshot`, atomic `pg_insert(...).on_conflict_do_nothing`, pure SQL positional `func.make_interval(0, 0, 0, 0, 0, 0, ...)` bounded backoff (`10, 20, 40, 60, 60, 60`), separate room vs sidebar outcome recording, batched recovery (`LIMIT` + `FOR UPDATE SKIP LOCKED` with `execution_options(synchronize_session=False)`).
- `backend/app/services/outbox.py`, `backend/app/api/v1/endpoints/webhook.py`, `backend/app/services/message_intake/*`, `backend/app/services/handoff_service.py`, `backend/app/services/live_chat_service/handoff.py`, `backend/app/api/v1/endpoints/admin_live_chat.py`: Strict `Outbox`, typed internal handlers (`reply_status=None` on human chat), explicit `inbound_claimed_at` claim token handoff into `process_webhook_events`.
- `backend/app/tasks/webhook_recovery.py` & `backend/app/api/v1/endpoints/health.py`: Deterministic oldest-first bounded recovery (`has_more` only on immediately claimable / forward progress, never hot-spinning on backoff-deferred rows), batched purge (`DELETE ... ORDER BY`), recovery metrics snapshot + admin-gated `/health/webhook-recovery` & `/health/detailed`.
- `backend/app/services/live_chat_service/unread.py`: Marker-first Redis read, skip full count when all connected admins hold valid markers, scalar count shortcut for 1 distinct timestamp, `VALUES` + `min_read_at` bound when mixed.
- `backend/app/core/websocket_manager.py`, `backend/app/services/message_intake/broadcast.py`, `backend/app/core/pubsub_manager.py`, `backend/app/services/ws_session/handlers.py`: Cross-worker sidebar event routing over Pub/Sub, per-admin personalized `unread_count` omitted on registration-race miss (never zeroed), `disconnect()` cleanup (`_socket_locks`, `_last_presence_touch`), monotonic pre-filter on `touch_presence`, bounded WS fan-out benchmarked against mixed slow/fast sockets, DB session released before network I/O.
- `frontend/app/admin/live-chat/_hooks/useMessageFlow.ts`, `_hooks/useConversationSync.ts`, `_store/liveChatStore.ts`: Early `seenIdsRef` + `httpKnownMessageIds` deduplication before sound/preview side effects, functional Zustand `set((s) => ...)` ordered upsert (`(created_at, id)`), `resetTransient()` cleanup.

**Validation:** PG16 two-worker race test (`recover_pending_effects` & `webhook_recovery`), PG16 `EXPLAIN` plans on pending/purge/unread queries, partial failure matrix (room ok + sidebar fail, sidebar ok + room fail, human-mode zero LINE reply), cross-worker Pub/Sub sidebar test + bounded WS fan-out benchmark, Vitest same-tick/out-of-order/dedup specs.

---

### PR 3: `fix/review-booking-auth-concurrency` (Stacked on PR 2)
**Scope:** `#06`, `#07`, `#10`, `#11`, Perf (`Reminder eligibility`).  
**Design Selection (Arena Cross-Judge Winner):** Candidate 2 (`BookingReminderChannel` per `(booking_id, channel)`, `execute_scheduled_reminder` + `execute_staff_reminder_resend` -> `_run_claimed_channels`, DB-backed settings merge, canonical lock ordering + `rotate_refresh_session` deadlock fix) with 3 Candidate 1 grafts:
- Graft 1: UUID cache version token (`uuid4().hex` via `redis_client.set`) + `BookingConfigCache` class + `BookingConfig | BookingSettingsUpdate` union in `save_booking_config`.
- Graft 2: Scalar per-channel outcome projection (`reminder_email_outcome`, `reminder_email_sent_at`, `reminder_line_outcome`, `reminder_line_sent_at`) on `BookingOut` + UI `channelSummary` when channels diverge.
- Graft 3: 60s `REMINDER_STAFF_COOLDOWN_SECONDS` enforced on `reminder_latest_outcome == 'UNKNOWN'` as well as `SENT`, plus preserving `DeliveryOutcome.SENT` in `attempt_outcomes` when multi-channel retry skips an already-sent channel.

**Files & Migration:**
- `backend/alembic/versions/20261129_03_per_channel_reminder_outcomes.py` (`revision = "20261129_03_bk_rem"`, `down_revision = "20261129_02_wh_fx"`): Create `booking_reminder_channels` (`UniqueConstraint("booking_id", "channel")`, explicit indexes), add scalar summary columns (`reminder_latest_outcome`, `reminder_latest_at`, `reminder_email_outcome`, `reminder_email_sent_at`, `reminder_line_outcome`, `reminder_line_sent_at`), drop `bookings.reminder_attempt_id` (`downgrade()` restores it cleanly), accurate backfill (`reminder_failed_at > reminder_sent_at -> 'NOT_SENT'`, `<= -> 'UNKNOWN'`), preserve `Booking.reminder_sent_at` nullability & `ix_bookings_slot` / `ix_bookings_reminder_due` / no `line_user_id`.
- `backend/app/services/settings_service.py`, `booking_settings.py`, `api/v1/endpoints/admin_bookings.py`, `main.py`: Key-sorted PG `INSERT ... ON CONFLICT (key) DO UPDATE` (`SECRET_DENY_LIST` checked), omit unset channel flags, in-transaction authoritative `_read_booking_config(db)`, strictly post-commit `BookingConfigCache` invalidation + Redis Pub/Sub wiring in `main.py` lifespan.
- `backend/app/models/booking.py`, `schemas/booking.py`, `services/booking_service.py`, `booking_notifications.py`, `tasks/booking_reminder.py`: Pure outbound senders (`send_email_channel`, `send_line_channel`, `build_line_reminder_snapshot`), migrate all unit tests and remove duplicate legacy wrappers (`verify_reminder_lease`, `send_booking_reminder_outcome`, `send_booking_reminder`), explicit handling for walk-in bookings with no LINE identity (`NOT_SENT ("no_line_identity")`), frozen `recipient_encrypted` + `payload_snapshot` + `first_submitted_at` with `23h55m` safety window and `confirm_uncertain=true` 409 gate.
- `backend/app/services/auth_session_service.py`, `api/v1/endpoints/auth.py`, `admin_users.py`: Canonical lock order using `FOR NO KEY UPDATE` (`.with_for_update(key_share=True)`) on non-delete `User` locks across `forgot_password`, `reset_password`, `admin_users.reset_password`, `admin_users.update_user`, plus `rotate_refresh_session` safety against PG16 FK `FOR KEY SHARE` deadlocks; commit `PasswordResetToken` + audit log before post-commit `send_booking_email` (logging `ERROR` cleanly if SMTP fails while still returning 200); explicit `password_reset_failed` audit + commit on invalid tokens.
- `frontend/lib/booking.ts`, `frontend/app/admin/bookings/page.tsx`: Independent `reminder_latest_outcome` + `reminder_latest_at` vs last `reminder_sent_at` badge/label, `confirm_uncertain` modal gate & copy.

**Validation:** PG16 two-session concurrent first settings save, pre-commit barrier cache read, two-worker cache invalidation; PG16 email+LINE interruption, `23h55m` LINE retry key expiry, appointment contact edit during retry, walk-in missing LINE identity; PG16 concurrent `forgot_password` + `reset_password` + `auth.refresh` stress test + aborted txn never emails; Vitest specs (`bookings/__tests__`).

---

### PR 4: `fix/review-broadcast-ui-e2e` (Stacked on PR 3)
**Scope:** `#08`, `#09`, `#15`, Perf (`Browser test efficiency`).

1. **`#08` Action-scoped broadcast reconciliation (`frontend/app/admin/chatbot/broadcast/new/page.tsx` + pure reconciler helper)**
   - Reconcile lost/errored responses strictly by the initiated action (`'schedule'` vs `'send'`) and recorded `scheduledAt` transition:
     - `'schedule'`: succeed (`reconciled: true`) when `stored.status === 'scheduled' && sameInstant(stored.scheduled_at, scheduledAt)`, OR when `stored.scheduled_at` matches `scheduledAt` and status already progressed past draft into `'sending' | 'completed' | 'failed' | 'unknown'` (`'scheduled_and_progressed'`), never mistaking `'cancelled'` or mismatched `scheduled_at` as success.
     - `'send'`: succeed (`reconciled: true`) ONLY when `stored.status` entered an immediate-send outcome (`'sending' | 'completed' | 'failed' | 'unknown'`) that was not a prior schedule/cancellation (`stored.status !== 'draft' && stored.status !== 'scheduled' && stored.status !== 'cancelled'`); when `stored.status === 'scheduled' | 'cancelled'`, fail cleanly and stay on wizard!
2. **`#09` Active-query identity invalidation (`broadcast/page.tsx`, `broadcast/[id]/page.tsx`, `bookings/page.tsx`, plus extracted pure query-guard helper)**
   - Tag every list/detail fetch with active query key (`JSON.stringify({ statusFilter, startDate, endDate, page })` / `broadcastId`) + epoch token (`queryEpochRef`).
   - An action (`handleDelete`, `handleSendNow`, `handleCancel`, resend/status updates in `bookings/page.tsx`) captures the active `queryEpochRef.current`; when the action finishes, it ONLY calls `fetch...()` if `queryEpochRef.current === actionEpoch`. Changing filters/page bumps `queryEpochRef`, dropping stale action refreshes while preserving the existing `requestRef` stale-response guard.
   - Guard dismissible send/cancel modals (`onClose={() => { if (!actionLoading) setSendTarget(null); }}`) and disable cancel button while `actionLoading` is true.
3. **`#15` + Perf (`Browser test efficiency`) (`frontend/e2e/utils/request-fixture.ts`, `frontend/e2e/global-teardown.ts`, `frontend/playwright.config.ts`)**
   - Generate a run-scoped fixture identity (`E2E_RUN_ID`) and persist created fixture records (IDs + API path + run ID) under `.e2e-artifacts/fixtures-${E2E_RUN_ID}.json` across workers and Playwright retries (storing auth storage state or re-acquiring admin CSRF in `globalTeardown` to clean leftovers across crashed/retried workers).
   - Retry transient HTTP `>= 500` / network errors in `cleanupRequestFixtures` before `page` closes.
   - Surface cleanup failures & first-attempt failure signature (`testInfo.title`, error summary, git revision, cleanup failure count) visibly via annotations / step attachment + `globalTeardown` verification output even when retry passes.

**Validation:** Vitest specs covering lost responses, schedule->completed progression, stale `'scheduled'`/`'cancelled'` send rejection, `#09` filter change during slow delete/send across `broadcast/page.tsx`, `broadcast/[id]/page.tsx`, and `bookings/page.tsx`, modal lock during `actionLoading`; Playwright E2E spec verifying failed assertion + injected DELETE failure cleans up in retry/`globalTeardown` with zero leaked DB rows + full build/lint/test suite.

---

## Cross-Cutting Self-Review (Agents + Standards Compliance)
- Linear Alembic chain: `u1u2v3w4x5y6 -> 20261129_01_email_bc -> 20261129_02_wh_fx -> 20261129_03_bk_rem` (1 head, no `COMMIT` in migrations unless explicit `autocommit_block()` is justified and tested against `test_migration_transaction_boundaries.py`).
- Zero emoji anywhere in UI, copy, comments, logs, JSON.
- No native `<select>`, no 1-sided colored borders in any touched UI.
- Why-only comments (`/no-comments`), clean helper extraction (`/deslop`), zero printed secrets/PII, pause before any merge to `main`.

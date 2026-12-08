# PRD — LINE brand colors, auth lock invariant, LINE API gaps

Date: 2026-12-07 · Branch base: `main` @ `e630996`

## Problem

1. LINE Flex cards shipped to citizens use `#1DB446` (a LINE-green variant that is not the JSK brand), `#aaaaaa` secondary text (~2.3:1 on white), and the admin preview uses a fourth green `#17c950`. Design tokens define `--color-brand-500 #3C83F6`, `--color-brand-600 #2463EB`, `--color-brand-text #1D4FD7`, `--color-text-secondary #4B5563`.
2. The password-reset lock ordering was reported as a deadlock risk (codex review 20261129, finding 10). PR #391 changed issuance to lock the account first; the invariant has no regression test.
3. Three LINE Messaging API defects from the 20261130 audit: `TextMessageV2` payloads are downgraded to plain text so substitutions/emoji render as literal braces; imagemaps built by the seed script point at a public-file URL that LINE requests as `{base_url}/{width}`, which 404s; the handoff after-hours bubble hardcodes "จันทร์-ศุกร์ 08:00-17:00" while the configured schedule is available.

## Requirements

- Unit 1: every citizen-facing Flex bubble uses JSK brand blue for headers/emphasis and `#4B5563` for secondary text. One source of truth per layer (backend module constant, frontend module constant).
- Unit 2: lock order stays account-first for issuance, completion, and staff reset. A test fails if the account-first lock is removed from issuance.
- Unit 3: `text_v2` reply objects keep their `substitution` map; public-file route answers `{token}/{width}`; the after-hours message contains no hardcoded schedule.

## Out of scope

`strip_flex_body` legacy semantics, `Sender` / `quote_token` / `mark_messages_as_read` adoption, `LineFlexRenderer` layout-fidelity parity (`bubble.styles`, `aspectRatio`), CSAT star-button restyle, English system strings (none found in live-chat services).

## Acceptance

Unit tests for each unit pass; frontend vitest preview tests pass; `tsc --noEmit` clean; no remaining `#1DB446`, `#aaaaaa`, `#17c950` in the touched files.

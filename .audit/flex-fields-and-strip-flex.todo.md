# Todo — Flex renderer field coverage + strip_flex_body contract

Playbooks: prototype-not-needed (premise attacked), visual-parity (partially inapplicable), refactoring (unit 2).
Branch: fix/line-preview-fields-and-strip-flex

## Premise attacked (principle-attack-the-premise)

My earlier claim was "layout fidelity needs a baseline image diff first." True for *pixel parity*. False
for the proved fact: the renderer does not consume fields LINE consumes. That is a DOM assertion,
checkable without a screenshot of LINE (which is unobtainable anyway). So this work is **field
coverage + tests**, and the report will not claim pixel parity.

## Unit 3 — Flex renderer consumes the fields it already types

Evidence (read, not guessed):
- `message-types.ts:59` types `FlexImage.aspectRatio`; `LineFlexRenderer.tsx` renderImage never reads it.
- `message-types.ts:105-106` types `FlexBox.paddingStart`/`paddingEnd`; renderBox reads paddingAll/top/bottom only.
- `message-types.ts:136` types `FlexBubble.styles`; FlexBubbleView never reads it.
- Contrast: `renderImage` DOES read `aspectMode`, so the omission is partial, not a deliberate subset.

Decision per principle-laziness-protocol: implement the three that carry real information and have
zero backend cost. Gradient (`box.background.type: linearGradient`) is **skipped** — no backend
payload produces gradients (grep over backend/scripts + backend/app: 0 hits), so it would be
speculative rendering for a shape that never arrives.

- [x] Failing tests first: aspectRatio maps to CSS aspect-ratio; paddingStart/End apply when set; bubble.styles.body.backgroundColor paints the bubble body
- [x] Implement in LineFlexRenderer
- [x] Reuse the existing style-token approach, no new abstraction
- [x] Verify: vitest 13 passed (renderer), 92 passed (reply-objects dir), tsc exit 0, eslint exit 0

### Review round (independent reviewer)

- [x] Finding: `parseAspectRatio` crashed on a non-string aspectRatio (`TypeError: value.trim is not a function`), reproducing proof recorded, fixed by typing the parameter `unknown` and rejecting non-strings
- [x] Finding: carousel column header/footer stripping was untested; test now pins all three dropped keys
- [x] Reviewer's relative-URL note: pre-existing in image-message and Flex paths, not widened here; recorded in the PR comment, not fixed

## Unit 4 — strip_flex_body semantics written down and pinned

Evidence:
- One caller: `message_intake/message_handler.py:220`. It strips the payload before building a
  FlexMessage because the same `res.text_content` is sent as a **separate** TextMessage.
- Grep for `IntentResponse(payload=...)` writers: none. The seed sets `payload=None`; the model field
  is `nullable`. So inline intent payloads are legacy/import-only surface.
- `_strip_bubble` keeps hero, size, styles and drops header/body/footer — for a carousel payload
  whose bubbles carry only a hero (seed's `build_flex_carousel_payload`), stripping is a no-op.

Decision: no behaviour change. Keep hero-only stripping, the docstring states why, and a
characterization test pins it so a future edit cannot silently drop a body.

- [ ] Characterization test: bubble with header/body/hero/footer keeps only hero+size+styles; carousel strips each column; a body-only bubble degrades to an empty bubble
- [ ] Docstring states the intent and the one caller
- [ ] Verify: pytest

## Skip lines

- skip: baseline image diff — visual-parity step 1 asks for pixel equivalence; this work asserts
  field consumption, not pixels. Stated in the PR body so no parity is claimed.
- skip: gradient support — no producer exists (0 grep hits); would be speculative.
- skip: interpolated value strings (`%`, `px`) in Flex size/spacing — LINE supports them; the
  renderer's numeric parsers already drop the unit. Out of scope, unproduced by any seed.
- skip: architect — no function-boundary or contract change; both units stay inside existing shapes.

## Opening a PR

- [x] /deslop over the diff
- [x] no-comments pass over any comment I add (second review round removed two over-claiming comments)
- [x] PR #402 ready (not draft), merged at 7f83dc1
- [x] CI on head 87c1643: Backend Pytest 1m44s, Frontend Lint 3m29s, Playwright 4m1s, Encoding 7s, Vercel pass

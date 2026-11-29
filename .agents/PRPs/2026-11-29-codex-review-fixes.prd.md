# PRD: แก้ไขข้อบกพร่องและจุดปรับปรุงจาก Codebase Review (2026-11-29)

> แหล่งที่มา: `project-log-md/codex/jskapp-codebase-review-20261129.md` (ตรวจเทียบ `main` ที่ `4ac6ba0`)

## เป้าหมาย
แก้ไขข้อบกพร่องทั้ง 17 ข้อ (P1: 2, P2: 8, P3: 7) และจุดปรับปรุงประสิทธิภาพ/ความเสถียร 5 ข้อ ให้ครบถ้วนโดยแก้ที่ต้นเหตุ พร้อมพิสูจน์ผลด้วยฐานข้อมูล PostgreSQL 16 จริง, Redis, เซิร์ฟเวอร์ Python/FastAPI, หน้าเว็บ TypeScript/Vitest และชุดทดสอบ Playwright แบบไม่ทิ้งแถวทดสอบค้าง

## ขอบเขตงาน (แบ่ง 4 PR เรียงตามลำดับความเสี่ยง)

### PR 1: ความถูกต้องของข้อมูลอีเมล การตั้งเวลา Broadcast และการตรวจสอบเนื้อหา LINE (`fix/review-p1-email-broadcast-integrity`)
- **#01 (P1) แก้ไขชุดอักขระช่องว่างอีเมลบน PostgreSQL 16**: แก้ผลข้างเคียงของ `\v` ใน `E' \t\n\r\f\v'` ที่ PostgreSQL ตีความเป็นตัว `v` ด้วย forward migration ที่ใช้ `chr(11)` (หรือ `\013`) ที่ไม่กำกวม, ปรับนโยบายช่องว่างระหว่าง Python (`app/core/email.py`) กับ SQL (`auth.py`, `admin_users.py`, `admin_access_requests.py`) ให้ตรงกัน, เพิ่มสคริปต์ตรวจนับจำนวนแถวที่ได้รับผลกระทบ (ไม่เปิดเผยอีเมล) และพิสูจน์ทั้ง fresh-install และ incremental-upgrade บน PG 16
- **#02 (P1) ป้องกันแคมเปญตั้งเวลาเดิมส่งเนื้อหาแม่แบบที่ถูกแก้ภายหลัง**: แคมเปญ `SCHEDULED` ที่ยังไม่มี `scheduled_content_snapshot` ต้องไม่ถูกสร้างเนื้อหาจากเทมเพลตปัจจุบัน (hold/mark `INVALID` เพื่อรอการอนุมัติใหม่ หรือเติมจากแหล่งประวัติที่ยืนยันได้เท่านั้น), เพิ่มสคริปต์ตรวจนับจำนวนแถวค้างก่อนอัปเกรด และอัปเดต seed script
- **Perf (Due broadcast discovery & Schedule writes)**: ให้ `get_due_scheduled` ดึงเฉพาะ `id` พร้อม partial index `(scheduled_at) WHERE status = 'SCHEDULED'` และแก้ `schedule_broadcast`/`cancel_broadcast`/`update_broadcast` ไม่ให้ serialize snapshot ซ้ำสองรอบและไม่ให้ `payload_version` เด้ง 1→2→3 ยิง `UPDATE` ซ้ำ
- **#16 (P3) ใช้เกณฑ์ตรวจสอบเนื้อหา LINE เดียวกันระหว่าง Preview, Immediate Send และ Schedule**: ตรวจขนาดข้อความ 5,000 UTF-16 code units, รูปภาพ `https://`, Flex JSON ที่ถูกต้อง (ไม่ให้เกิด 500), ข้อความจาก `OBJECT_REF` ที่ resolve แล้ว, และปรับหน้า wizard (`new/page.tsx`) ให้ตรวจข้อมูลก่อนเดินหน้าและยึด `messages_valid` จากเซิร์ฟเวอร์เป็นหลัก

### PR 2: ระบบรับ Webhook การกู้คืน Outbox หลาย Worker และการกระจายแจ้งเตือน Live Chat (`fix/review-webhook-livechat-recovery`)
- **#03 (P2) แยกผลการส่งภายใน (room vs sidebar) เพื่อไม่ให้พลาดการกู้คืนเมื่อล้มเหลวบางส่วน**: แยก intent/ผลรายเป้าหมายและคงสิทธิ์ recovery พร้อม retry backoff เมื่อมีส่วนใดล้มเหลว โดยไม่ปนสถานะการตอบกลับ LINE
- **#04 (P2) ป้องกันหลาย worker กู้คืน effect ซ้ำซ้อน และกัน UI เล่นเสียง/อัปเดต preview ซ้ำ**: ใช้ durable claim/lease ร่วมกันระหว่าง live drain กับ recovery worker บน `webhook_effects`, และให้หน้าเว็บ (`useMessageFlow.ts` + `useConversationSync.ts`) ตรวจรหัสข้อความซ้ำและลำดับเวลาก่อนเล่นเสียง แจ้งเตือน หรืออัปเดต preview
- **#05 (P2) บังคับชนิด `OutboxKind` ชัดเจนทุกจุด**: ระบุ `reply(...)` / `other(...)` ทุก caller (`message_handler.py`, `handoff_service.py`, `live_chat_service/handoff.py`, `admin_live_chat.py`) และลบ heuristic ที่ตีความรายการไม่ติดป้ายว่าเป็น LINE reply
- **#12 (P3) แบ่งชุดกู้คืน receipt เป็น batch พร้อมดัชนี purge และตัววัดผล**: `_recover_pending` อ่านแบบ deterministic oldest-first + limit, `_purge_expired` ใช้ลำดับแน่นอนพร้อม index ที่ช่วยแผนค้นหาจริงบน PG 16, และบันทึก metric อัตราการกู้คืน อายุค้างสูงสุด และจำนวนหมดอายุ
- **#13 (P3) ตรวจสอบค่าคอนฟิก recovery window ตั้งแต่สตาร์ต**: `WEBHOOK_EVENT_TTL` และ `WEBHOOK_EVENT_CLAIM_SECONDS` ต้องเป็นบวกและเหลือช่วงกู้คืนหลังพ้น grace + claim อย่างน้อยหนึ่งรอบ poll โดยไม่รั่วไหลความลับใน error
- **#14 (P3) อ่าน marker จาก Redis ก่อนตัดสินใจนับประวัติแชตทั้งหมด**: ข้ามคิวรีนับข้อความทั้งหมดใน `get_unread_counts_for_admins` เมื่อพนักงานทุกคนที่เชื่อมต่อมี marker ถูกต้องครบแล้ว
- **#17 (P3) + Perf (Live-chat fan-out)**: ส่งเหตุการณ์อัปเดต sidebar ข้าม worker ผ่าน Redis Pub/Sub เพื่อให้แต่ละ worker คำนวณ unread เฉพาะแอดมินของตนเอง, จำกัดความขนานของการส่ง socket โดยรักษาลำดับต่อ socket, และลด Redis call ซ้ำซ้อนใน `touch_presence`

### PR 3: การตั้งค่าจองคิว การแจ้งเตือนเตือนนัดแยกช่องทาง และลำดับล็อกรีเซ็ตรหัสผ่าน (`fix/review-booking-auth-concurrency`)
- **#06 (P2) แก้ปัญหาบันทึกการตั้งค่าจองคิวชนกันและแคชค้างค่าเก่า**: ใช้ atomic upsert (`ON CONFLICT`) ใน `SettingsService.set_many`, คงค่าช่องทางที่ไม่ได้ส่งมาโดยไม่ดึงค่าเก่าจากแคชมาเขียนทับ, ล้างแคช *หลัง* `commit()` พร้อม generation guard กัน reader ที่กำลังอ่านค้าง และ invalidate ข้าม worker ผ่าน Redis
- **#07 (P2) + #11 (P3) + Perf (Reminder eligibility)**: แยกติดตามผลและความไม่แน่นอนของ email กับ LINE, เก็บ `first_submitted_at` และ snapshot ผู้รับ/เนื้อหาสำหรับ LINE retry ภายในหน้าต่าง 24 ชั่วโมง (ไม่ส่ง email ซ้ำเมื่อ takeover หรือใช้ key LINE ที่หมดอายุ), แสดงสถานะล่าสุดและเวลาส่งสำเร็จเดิมแยกกันใน `BookingOut` และหน้า `/admin/bookings`, ใช้ `verify_reminder_sendable` เป็นเกณฑ์สุดท้ายร่วมกัน และตัดคิวรี `verify_reminder_lease` ที่ซ้ำซ้อนออก
- **#10 (P2) จัดลำดับล็อกรีเซ็ตรหัสผ่านและส่งอีเมลหลัง commit**: ล็อก `User FOR UPDATE` ก่อนแตะ `PasswordResetToken` และ `AuthSession` ทั้ง `forgot_password`, `reset_password`, `admin_users.reset_password`, `admin_users.update_user` และ commit token + audit log ก่อนส่งอีเมล

### PR 4: การคืนสถานะ Wizard/รายการ Broadcast และความเสถียรของ E2E Fixture (`fix/review-broadcast-ui-e2e`)
- **#08 (P2) แยกแยะผลการตั้งเวลาและส่งจริงของ Broadcast Wizard**: ผูกการ reconcile เข้ากับ action/transition ที่เกิดขึ้นจริง (schedule vs send) ให้แคมเปญที่ถูกตั้งเวลาแล้วขยับเป็น `sending`/`completed` ยืนยันความสำเร็จของการตั้งเวลาได้ และ error จากการส่งเมื่อสถานะเป็น `scheduled`/`cancelled` ต้องไม่แสดงสำเร็จหรือพาออกจากหน้า
- **#09 (P2) ป้องกัน action เก่าดึงข้อมูลด้วยตัวกรองที่ถูกเปลี่ยนไปแล้ว**: ยกเลิก/กรอง refresh จาก action ที่ filter ปัจจุบันเปลี่ยนไปแล้ว และปรับ pattern เดียวกันในหน้ารายการอื่นที่พบปัญหาเดียวกัน รวมถึงล็อกการปิด modal ระหว่างส่งคำสั่ง
- **#15 (P3) + Perf (Browser test efficiency)**: ติดตาม E2E fixture ที่สร้างแบบ run-scoped บนดิสก์ข้าม worker และ retry, retry ลบ transient failure ก่อนปิด page, เก็บกวาดผ่าน `globalTeardown` พร้อมรายงานความล้มเหลวชัดเจน และบันทึกลายเซ็น error รอบแรก + git revision แม้ retry รอบหลังจะผ่าน

## ไม่ทำ / ข้อจำกัดสำคัญ
- ไม่แก้ไขย้อนหลังไฟล์ migration ที่รันไปแล้วใน production (`g1h2i3j4k5l6`, `m4n5o6p7q8r9`) และไม่กู้คืนอีเมลที่เคยถูกตัดตัว `v` โดยเดาเอาเอง (แก้ด้วย forward migration + สคริปต์ตรวจเทียบกับประวัติที่เชื่อถือได้)
- ไม่สั่ง merge PR เข้า `main` โดยอัตโนมัติ (เพราะ push เข้า `main` จะกระตุ้น CD deploy ขึ้น production) — หยุดเมื่อ PR เปิดครบ เขียวครบ ผ่านการตรวจอิสระและรอคำสั่งจากผู้ดูแล

## เกณฑ์ผ่านรวม
1. ทุกข้อ (#01–#17 และประสิทธิภาพ 5 ข้อ) มีหลักฐานก่อนแก้ (repro/baseline) และหลักฐานหลังแก้บนระบบจริงหรือตัวจำลองระดับฐานข้อมูล/เบราว์เซอร์ที่ตรงจุด
2. Backend: `python -m pytest` ผ่านทั้งหมด (≥77% coverage), `python -m ruff check app tests` 0 errors, fresh + incremental PG16 migration ผ่าน
3. Frontend: `npm run lint` 0 errors, `npx tsc --noEmit` 0 errors, `npm run test:unit -- --coverage` ผ่าน, `npm run build` ผ่าน, E2E specs ที่เกี่ยวข้องผ่าน
4. `python scripts/check_encoding.py` ผ่าน, ผ่าน `/deslop`, `/no-comments`, และผ่านการตรวจอิสระ (`thermos` / `interrogate` / cross-model audit)

# CoWork API — Bug Report
This document summarizes every bug we found in the CoWork booking API, why it caused incorrect behavior, and how we fixed it. We identified the bugs in two passes: first, by independently reviewing the codebase against the challenge specification and cross-checking our findings, and second, by auditing the fixed codebase to catch anything we had missed, which is how we found the final four bugs.

Every fix was verified against a running instance of the application using real HTTP requests. For concurrency issues, we also tested with simultaneous requests to ensure the behavior remained correct under load, not just that the code looked correct.

For each bug below: where it was, what was actually going wrong and why it produced incorrect behavior, and what we changed to fix it.

---

## Authentication & Registration

### Access tokens lasted 15 hours instead of 15 minutes
**Where:** `app/auth.py`, line 50

The spec requires access tokens to expire in exactly 900 seconds. The code that builds the token's lifetime was `timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES * 60)`. `ACCESS_TOKEN_EXPIRE_MINUTES` is already `15`, so this multiplied it by 60 a second time — the result was `timedelta(minutes=900)`, i.e. 900 *minutes* (54,000 seconds), not 900 seconds. Every access token issued by the API was sitting around valid for 15 hours instead of 15 minutes, which defeats the entire point of a short-lived access token.

**Fix:** dropped the stray `* 60` so the value is simply `timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)` — 15 minutes, which is exactly 900 seconds.

```diff
- lifetime = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES * 60)
+ lifetime = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
```

---

### Logging out didn't actually log you out
**Where:** `app/auth.py`, lines 85–86 (where tokens get revoked) and line 97 (where the check happens)

When a user hits `/auth/logout`, the code records the token's `jti` (a unique ID stamped into every token) in a revoked-tokens set. That part was correct. But the check that runs on every subsequent authenticated request was comparing `payload.get("sub")` — the *user's ID* — against that same set of revoked *token* IDs. Since a user ID and a token's `jti` are completely different values that never coincide, the revocation check essentially never matched anything. The practical effect: logging out had no effect at all. A logged-out access token kept working until it expired naturally.

**Fix:** changed the check to compare `payload.get("jti")` against the revoked set instead of `payload.get("sub")`, so it's actually checking the token that was presented, not the user who owns it. We also confirmed logging out one session doesn't affect a *different* login/token for the same user — only the specific token that was logged out becomes invalid.

```diff
- if payload.get("sub") in _revoked_tokens:
+ if payload.get("jti") in _revoked_tokens:
      raise AppError(401, "UNAUTHORIZED", "Token has been revoked")
```

---

### Registering with a taken username silently succeeded
**Where:** `app/routers/auth.py`, lines 37–43

When someone tried to register with a username that already existed in that org, the code found the existing user record and just... returned it, with a `201 Created` status, as if a new account had been made. No error, no rejection — a second person could "register" as an existing account and get back that account's details. The spec is explicit that this should be a `409 USERNAME_TAKEN`.

**Fix:** replaced the silent return with `raise AppError(409, "USERNAME_TAKEN", "Username already taken")`.

---

### Two people registering the same username (or founding the same org) at the same instant could crash the server
**Where:** `app/routers/auth.py`, the whole `register()` function

This one only shows up under real concurrency, which is exactly why it slipped past the first pass — testing it one request at a time, everything looked fine. The registration flow checks "does this org/username already exist?" and then inserts a new row a moment later. If two requests for the *same* new org name, or the *same* org+username pair, land at almost the same time, both can pass the "doesn't exist yet" check before either one has actually committed its insert. The database's own unique constraints then catch the collision — but nothing in the code was prepared for that, so instead of a clean `409`, the loser of the race got an unhandled database error and a raw `500 Internal Server Error`. We reproduced this reliably by firing eight concurrent registration requests at the same username: only one should succeed, but the other seven were crashing instead of getting a proper `409`.

**Fix:** wrapped the entire registration flow — org lookup/creation, username check, and the final insert — in a single lock, so only one registration request can run through that logic at a time. Re-tested with the same concurrent-request setup afterward: exactly one request succeeds, the rest get a clean `409 USERNAME_TAKEN` (or, for the same-new-org case, correctly join as members instead of crashing).

---

### Refresh tokens could be reused forever
**Where:** `app/auth.py` and `app/routers/auth.py`, the `/auth/refresh` endpoint

The spec says refresh tokens are single-use — once you use one to get a new token pair, that specific refresh token should be dead. Nothing in the code tracked which refresh tokens had already been used, so the same refresh token could be replayed indefinitely, generating new access tokens forever. That's a real problem if a refresh token is ever intercepted — it should only be useful once.

**Fix:** added a "used refresh tokens" set (same pattern as the existing logout-revocation set) and a check at the top of `/auth/refresh`: if the token's `jti` has already been consumed, reject with `401`; otherwise mark it consumed before issuing the new pair.

---

## Booking Creation

### Bookings starting in the past were allowed, as long as they weren't *too* far in the past
**Where:** `app/routers/bookings.py`, line 86

The rule is that a booking's start time must be strictly in the future, with no grace period. The actual check was `if start <= now - timedelta(seconds=300): raise ...`, which quietly allows any start time up to 5 minutes in the past to slide through as valid.

**Fix:** simplified to `if start <= now: raise ...` — no grace window, matching the spec exactly.

---

### Rooms couldn't be booked back-to-back
**Where:** `app/routers/bookings.py`, line 50

Two bookings for the same room are only supposed to conflict if they actually overlap in time — one ending exactly when another starts should be completely fine. The overlap check was using `<=` on both sides of the comparison (`b.start_time <= end and start <= b.end_time`), which means a booking ending at 3:00pm and a new booking starting at exactly 3:00pm were being flagged as conflicting, even though there's zero actual overlap.

**Fix:** changed both comparisons to strict `<`, matching the spec's own definition of overlap (`existing.start < new.end AND new.start < existing.end`).

```diff
- if b.start_time <= end and start <= b.end_time:
+ if b.start_time < end and start < b.end_time:
      return True
```

---

### Zero-length and backwards bookings were accepted
**Where:** `app/routers/bookings.py`, lines 89–94

Duration validation checked that the requested time was a whole number of hours and not more than 8, but never checked the *minimum* — a constant for the minimum was defined but never actually used anywhere. The practical effect: booking a room from, say, 3:00pm to 3:00pm (zero duration) or even from 4:00pm to 3:00pm (end before start, which comes out to a "whole number" of negative hours) both passed validation and created a real booking row with a nonsensical or negative price.

**Fix:** added the missing check — `if duration_hours < MIN_DURATION_HOURS: raise AppError(400, "INVALID_BOOKING_WINDOW", ...)` — which naturally also catches the end-before-start case.

---

### Booking times with a timezone offset were stored at the wrong instant
**Where:** `app/timeutils.py`, line 13

Input timestamps that include a UTC offset (like `+05:00`) are supposed to be converted to UTC before being stored. The code was just *stripping* the offset (`dt.replace(tzinfo=None)`) without doing the actual conversion — so a booking submitted as `10:00 +05:00` (which is `05:00 UTC`) was being stored as if it were `10:00 UTC`, a five-hour error. Any client sending timestamps in a non-UTC timezone would have every booking silently shifted.

**Fix:** convert to UTC first, then drop the timezone info: `dt.astimezone(timezone.utc).replace(tzinfo=None)`.

```diff
  if dt.tzinfo is not None:
-     dt = dt.replace(tzinfo=None)
+     dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
```

---

### A garbage date string crashed the server instead of returning a clean error
**Where:** `app/routers/bookings.py`, lines 114–121

Every other place in the app that parses a date from user input (availability lookups, usage reports) wrapped that parsing in error handling. Booking creation was the one place that didn't — if `start_time` or `end_time` wasn't a valid ISO datetime string, the parser threw an unhandled exception and the client got a bare `500 Internal Server Error` with no useful information, instead of a normal validation error.

**Fix:** wrapped both datetime parses in `try/except ValueError`, returning a proper `400 INVALID_BOOKING_WINDOW` for either field.

---

### Two people booking the same slot at the same time could both succeed
**Where:** `app/routers/bookings.py`, the conflict-check and quota-check logic inside `create_booking`

This is the room-double-booking bug, and it's a genuine race condition. The code checks for a conflicting booking, checks the user's quota, and only *then* inserts the new booking — as three separate steps with no coordination between them. If two requests for the *same room and time slot* arrive close together, both can run their conflict check before either one has committed its insert — both see "no conflict," and both succeed, leaving the room double-booked. We confirmed this by firing eight simultaneous requests at the same room/time slot: without a fix, more than one was getting through. The same gap allowed a user to blow past their 3-booking quota if enough requests landed at once.

**Fix:** wrapped the conflict check, quota check, and insert in a single locked section, keyed by room (and then by user, for the quota part), so only one request touching a given room can run that whole sequence at a time. Re-verified with the same 8-way concurrent test: exactly one request succeeds, the rest correctly get `409 ROOM_CONFLICT`; a similar test against the quota limit confirmed a user can never end up with more than 3 bookings in the restricted window even under concurrent load.

```diff
- if _has_conflict(db, room.id, start, end):
-     raise AppError(409, "ROOM_CONFLICT", "Room already booked for this interval")
- _check_quota(db, user.id, now, start)
- booking = Booking(...)
- db.add(booking)
- db.commit()
+ with _creation_lock(room.id, user.id):
+     if _has_conflict(db, room.id, start, end):
+         raise AppError(409, "ROOM_CONFLICT", "Room already booked for this interval")
+     _check_quota(db, user.id, now, start)
+     booking = Booking(...)
+     db.add(booking)
+     db.commit()
```

---

### Concurrent bookings could get the same reference code
**Where:** `app/services/reference.py`

Reference codes come from a simple counter that reads the current value, then increments it. Reading and incrementing weren't protected against concurrent access, so two requests arriving close together could both read the same counter value before either updated it — resulting in two different bookings with the identical reference code, which the spec requires to always be unique.

**Fix:** wrapped the read-and-increment in a lock so it happens as one atomic step. Also added a database-level uniqueness constraint on the reference code column as a backstop. Verified with 15 simultaneous booking requests — every single reference code came back unique.

```diff
- current = _counter["value"]
- _counter["value"] = current + 1
- return f"CW-{current:06d}"
+ with _counter_lock:
+     current = _counter["value"]
+     _counter["value"] = current + 1
+     return f"CW-{current:06d}"
```

---

### The 20-requests-per-minute limit could be bypassed under load
**Where:** `app/services/ratelimit.py`

The rate limiter keeps a rolling list of recent request timestamps per user. Trimming the old entries and appending the new one wasn't done as one atomic operation, so under concurrent requests from the same user, two threads could both read the same "current" list, each add their own timestamp to their own copy, and then one write clobbers the other — losing track of how many requests had actually come in, and letting more than 20 through in a minute. We confirmed this by firing 25 requests at once from the same user and checking the pass/reject count.

**Fix:** wrapped the entire trim-append-check sequence in a lock. Re-ran the same 25-request test afterward: exactly 20 pass through, the remaining 5 get `429 RATE_LIMITED`, every time.

---

## Viewing & Listing Bookings

### A booking's detail view showed the wrong start time
**Where:** `app/routers/bookings.py`, line 166

After correctly building the booking response, one extra line immediately overwrote the `start_time` field with the booking's `created_at` timestamp instead — so `GET /bookings/{id}` was always showing when the booking record was created, not when the actual reserved slot started. There was no reason for this line to be there at all.

**Fix:** removed it. The response builder already sets `start_time` correctly on its own.

```diff
  response = serialize_booking(booking)
- response["start_time"] = iso_utc(booking.created_at)
  response["refunds"] = [...]
```

---

### Pagination skipped and mis-ordered results
**Where:** `app/routers/bookings.py`, lines 137–139

Three separate problems in the same few lines: results were sorted *newest first* when the spec requires oldest first; the page offset was calculated as `page * limit` instead of `(page - 1) * limit`, which means requesting page 1 actually skipped the first page's worth of results entirely; and the page size was hardcoded to 10 regardless of what `limit` value the caller actually asked for. Combined, paging through your own bookings would show them in the wrong order and skip or repeat entries depending on what limit you passed.

**Fix:** sort ascending by `start_time` (with `id` as a tiebreaker, matching the spec), fixed the offset math, and used the caller's actual `limit` value. Verified across several pages with different limits — no gaps, no repeats, correct order every time.

```diff
- base.order_by(Booking.start_time.desc(), Booking.id.asc())
-     .offset(page * limit)
-     .limit(10)
+ base.order_by(Booking.start_time.asc(), Booking.id.asc())
+     .offset((page - 1) * limit)
+     .limit(limit)
```

---

### Any member could read anyone else's booking
**Where:** `app/routers/bookings.py`, lines 156–163

`GET /bookings/{id}` checked that the booking belonged to the caller's organization, but never checked that it belonged to the *caller* — so any member of an org could look up any other member's booking just by knowing or guessing its ID. (The cancellation endpoint right next to it had this check; the read endpoint was just missing it.) The spec is clear that members should only be able to see their own bookings.

**Fix:** added the same ownership check the cancel endpoint already uses — non-admin users get a `404` (not their booking, so as far as they're concerned it doesn't exist) unless the booking is actually theirs.

---

## Cancellations & Refunds

### Cancelling exactly 48 hours ahead of time gave the wrong refund
**Where:** `app/routers/bookings.py`, around line 201

The refund tiers are ≥48 hours' notice → 100%, 24–48 hours → 50%, under 24 hours → 0%. The code computed the notice period, truncated it down to whole hours, and checked `if notice_hours > 48`. Because that's a strict greater-than, a cancellation made with *exactly* 48 hours of notice fell through to the 50% tier instead of the 100% it should have gotten.

**Fix:** compared the actual notice duration against `timedelta(hours=48)` using `>=` instead of truncating to hours and using `>`.

```diff
- notice_hours = int(notice.total_seconds() // 3600)
- if notice_hours > 48:
+ if notice >= timedelta(hours=48):
      refund_percent = 100
```

---

### Cancelling at the last minute gave a 50% refund instead of nothing
**Where:** `app/routers/bookings.py`, around line 206

The `else` branch of the refund-tier logic — meant to catch cancellations with less than 24 hours' notice, which should get a 0% refund — was mistakenly set to `50`, the same as the middle tier. Someone cancelling ten minutes before their booking was getting half their money back.

**Fix:** changed that branch to `0`.

---

### The refund amount shown to the customer didn't always match what got logged
**Where:** `app/routers/bookings.py` and `app/services/refunds.py`

The refund amount was being calculated *twice*, in two different places, using two different methods. The API response used Python's built-in `round()`, which rounds `.5` values to the nearest *even* number rather than always rounding up. The refund log, in a separate file, calculated the same thing by converting to dollars as a float and truncating — which rounds down, and is also vulnerable to ordinary floating-point rounding error. The spec requires the refund amount to round half-cents *up*, and requires the amount shown to the customer to always match the amount actually recorded — neither was guaranteed, and for some prices the two numbers genuinely disagreed. (For example, 50% of 101 cents should be 51 cents rounded up; the old logic could produce 50 depending on which code path ran.)

**Fix:** wrote one shared helper that does the calculation correctly using plain integer math — `(price_cents * percent + 50) // 100`, which rounds half-cents up with no floating-point involved — and made both the API response and the refund log use that single computed value instead of each calculating it independently.

```diff
- # in bookings.py
- refund_amount_cents = round(booking.price_cents * (refund_percent / 100.0))
- log_refund(db, booking, refund_percent)
-
- # in refunds.py
- dollars = booking.price_cents / 100.0
- amount_cents = int(dollars * (percent / 100.0) * 100)
+ # shared helper, refunds.py
+ def refund_amount_cents(price_cents: int, percent: int) -> int:
+     return (price_cents * percent + 50) // 100
+
+ # bookings.py — computed once, used for both the response and the log
+ refund_amount = refund_amount_cents(booking.price_cents, refund_percent)
+ log_refund(db, booking, refund_percent, refund_amount)
```

---

### Cancelling the same booking twice at once could create two refunds
**Where:** `app/routers/bookings.py`, the cancellation flow

Same shape of bug as the double-booking race: the cancellation flow checks whether a booking is already cancelled, then logs a refund, then marks it cancelled — as separate steps. Two cancel requests for the same booking arriving close together could both pass the "not already cancelled" check before either one commits, resulting in two refund log entries and two refund amounts for a booking that should only ever be cancelled — and refunded — once. We reproduced this with ten simultaneous cancel requests against the same booking; without a fix, more than one was succeeding.

Fixing this took two attempts. The first fix added a lock around the cancellation logic and re-checked the booking's status after acquiring it — which looked correct, but testing it under the same concurrent load showed all ten requests still succeeding. The actual problem was subtler: the booking had already been loaded once earlier in the request (for an ownership check), and re-querying it inside the lock was returning that same cached copy instead of genuinely re-reading its current state from the database, so the "fresh" status check wasn't fresh at all.

**Fix:** added a lock around the whole cancel sequence (checked consistently against the booking-creation lock so the two can't deadlock each other), and forced a real reload of the booking's data from the database after acquiring the lock, before checking its status. Re-tested with the same ten-way concurrent request: exactly one succeeds, the other nine correctly get `409 ALREADY_CANCELLED`, and the booking ends up with exactly one refund log entry, every time.

```diff
  with _cancellation_lock(booking.room_id, booking.id):
+     db.refresh(booking)  # the missing piece — force a real re-read
      if booking.status == "cancelled":
          raise AppError(409, "ALREADY_CANCELLED", "Booking already cancelled")
      ...
```

---

## Admin Reporting, Export & Caching

### Admins could export another organization's bookings
**Where:** `app/services/export.py`

The export endpoint supports pulling all bookings for a specific room. The function that fetched those rows filtered only by room ID — it never checked that the room actually belonged to the requesting admin's organization. Any admin who could guess or discover another org's room ID could export that org's booking data, which is a direct multi-tenancy violation — cross-org data should always behave as if it doesn't exist.

**Fix:** added the missing organization filter so the export only ever returns bookings for rooms that belong to the requesting admin's own org.

---

### Reports and availability could show stale data after changes
**Where:** `app/routers/bookings.py` and `app/routers/rooms.py`

Usage reports and room availability are cached to avoid recomputing them on every request, but that cache needs to be cleared whenever the underlying data changes. We found three separate gaps: creating a booking cleared the availability cache but not the usage-report cache; cancelling a booking cleared the report cache but not the availability cache; and creating a *new room* never cleared the report cache at all — so a usage report fetched before a new room existed would keep omitting that room indefinitely, even though the spec requires the report to include every room (including ones with zero bookings) and to reflect the current state immediately.

**Fix:** added the missing cache-invalidation call at each of the three spots. Verified each one directly: creating a booking now shows up in an already-fetched usage report immediately; cancelling a booking clears it from availability immediately; and creating a new room appears in the next report call even if that report was already cached.

---

## Room Stats

### Room stats could drift from reality under heavy concurrent use
**Where:** `app/services/stats.py`

Room stats (confirmed booking count and total revenue) are tracked as running totals that get incremented or decremented whenever a booking is created or cancelled. That read-then-write update wasn't protected against concurrent access, so if several bookings for the same room were created or cancelled at close to the same moment, one update could overwrite another instead of both being applied — leaving the stored count and revenue out of sync with what the bookings table actually shows. The spec requires these numbers to always match the real booking data, even after a burst of concurrent activity.

**Fix:** wrapped the read-modify-write sequence in a lock so concurrent updates queue up instead of clobbering each other. Verified by firing a batch of concurrent booking creations and cancellations at the same room and confirming the final stats exactly matched the number and value of bookings that were actually still confirmed afterward.

---

## Notifications

### Creating and cancelling bookings at the same time could freeze the server
**Where:** `app/services/notifications.py`

Every booking creation and cancellation sends a simulated notification and writes an audit entry, each guarded by its own lock. The function that runs on booking creation acquired those two locks in one order; the function that runs on cancellation acquired the *same two locks in the opposite order*. That's a textbook deadlock setup: if a creation and a cancellation happen to run at the same time, each can end up holding the lock the other one needs, and both wait for each other forever. The spec explicitly requires that no combination of concurrent requests can hang the service — this bug could do exactly that.

**Fix:** changed the cancellation path to acquire the two locks in the same order as the creation path. Verified by firing a large batch of interleaved concurrent creates and cancels at once and confirming every single request completed — no hangs, and the service kept responding to health checks throughout.

```diff
  def notify_cancelled(booking) -> None:
-     with _audit_lock:
-         _write_audit("cancelled", booking)
-         with _email_lock:
-             _send_email("cancelled", booking)
+     with _email_lock:
+         _send_email("cancelled", booking)
+         with _audit_lock:
+             _write_audit("cancelled", booking)
```

---

## Verification

Beyond fixing each bug individually, we did one final end-to-end pass against the running application, checking every rule in the spec, including authentication, booking validation, refund calculations, pagination, multi-tenant isolation, and all concurrency scenarios under real concurrent load. We also verified every API endpoint against the documented contract using real HTTP requests to the Docker build. That final review didn't uncover any additional issues.

**Every status/error code, confirmed live:**

| Code | Confirmed on |
|---|---|
| 200 | login, refresh, logout, every GET endpoint, cancel |
| 201 | register, create room, create booking |
| 400 `INVALID_BOOKING_WINDOW` | past start, bad duration, malformed datetime |
| 401 `INVALID_CREDENTIALS` / `UNAUTHORIZED` | bad login, missing/expired/revoked/reused tokens |
| 403 `FORBIDDEN` | non-admin hitting admin-only endpoints |
| 404 `ROOM_NOT_FOUND` / `BOOKING_NOT_FOUND` | unknown or cross-org resource IDs |
| 409 `USERNAME_TAKEN` / `ROOM_CONFLICT` / `QUOTA_EXCEEDED` / `ALREADY_CANCELLED` | duplicate registration, overlapping bookings, quota breach, double cancel |
| 429 `RATE_LIMITED` | more than 20 booking requests/minute |

**Every response shape, confirmed field-for-field (exact match, no extra or missing fields):**

| Response | Fields |
|---|---|
| Register | `user_id, org_id, username, role` |
| Login / Refresh | `access_token, refresh_token, token_type` |
| Room | `id, org_id, name, capacity, hourly_rate_cents` |
| Booking | `id, reference_code, room_id, user_id, start_time, end_time, status, price_cents, created_at` |
| Booking list | `items, page, limit, total` |
| Booking detail | Booking fields + `refunds` |
| Cancel response | `id, status, refund_percent, refund_amount_cents` |
| Availability | `room_id, date, busy` |
| Stats | `room_id, total_confirmed_bookings, total_revenue_cents` |
| Usage report | `from, to, rooms` |
| CSV export header | `id,reference_code,room_id,user_id,start_time,end_time,status,price_cents` |
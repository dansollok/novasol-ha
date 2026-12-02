# Changelog

## [1.4.0] — 2026-12-02

Novasol has moved owner accounts to its new web app. For those accounts the old Drupal key-figures route (`/awaze-owner-login` → `/novasol/api/key_figures`) always fails with "Bad Gateway. Extranet might be down!", even with a fresh MFA login. Annual figures now come from the same bearer-token API the web app uses.

### Changed

- **Annual income and guest days** come from `/v1/property/{id}/performance`. Annual income is now income for stays in the current year, matching the portal's performance page.
- **Annual occupancy** is calculated from the booking list: guest nights in the current year as a percentage of the days not blocked by the owner, including future bookings this year. It now updates every 6 hours with the bookings.
- The Drupal SSO bridge and key-figures code are removed.

### Added

- **Dynamic pricing**, **Short breaks** and **Flexible arrival** status sensors (24 h), from the performance response.
- **Unread notifications** sensor (6 h): unseen notifications in the owner portal.

### Removed

- **Income 1–4 years ago** and **Annual electricity cost** sensors. The new API has no equivalent data. Their entities are removed from the entity registry automatically on upgrade; update any dashboards or automations that used them.

---

## [1.3.1] — 2026-12-01

### Fixed

- **Drupal SSO bridge retries upstream errors.** Novasol wraps extranet failures in an HTTP 200 with a JSON body like `{"data":"Bad Gateway. Extranet might be down!","status":502}`. The body status is now checked, and 502/503/504 are retried (2 s, 5 s). If login is still not confirmed, the key-figures fetch fails with a clear error instead of a misleading "redirected to login" message.
- **A failed stats fetch no longer blanks sensors.** Key figures, reviews and property detail each keep their last successful values when a fetch fails, instead of turning to unknown. Failed sections are retried hourly rather than after the normal 24 h interval. If all three fail, the update is marked failed and the entities show unavailable.

### Changed

- Historical income sensors keep their previous values during a key-figures outage instead of showing unavailable. They are only unavailable when key figures have never been fetched since HA started.

---

## [1.3.0] — 2026-12-01

### Added

- **Email MFA login** — Novasol now emails an 8-digit confirmation code at login. The setup dialog has a new code step (with *Send a new code* for expired codes). Uses `/api/auth/login` → `/api/auth/verify-mfa`.
- **Re-authentication flow** — when the stored refresh token is rejected, HA shows *Re-authentication required*; confirming the password sends a new code. Entities and history are kept.

### Changed

- **No password login on startup.** The session (tokens, full token payload and auth cookies) is stored in the config entry and resumed with a token refresh, so HA restarts do not trigger MFA emails. Rotated tokens are persisted on every refresh.
- A failed refresh no longer falls back to a password login (it would need an MFA code); it starts re-authentication instead. Network errors during refresh are retried as normal update failures and do not trigger re-auth.
- The Drupal SSO bridge (`/awaze-owner-login`) now receives the full token payload, matching the Novasol web frontend.
- Password fields are masked.

### Upgrade notes

- Existing entries keep working as long as their stored refresh token is still accepted. Otherwise a re-authentication notice appears.
- Entries created before 1.3.0 lack the full token payload; if the key-figure sensors are unavailable after upgrading, remove and re-add the integration once.

---

## [1.2.2] — 2026-05-25

### Added

- **Historical income sensors** — four new 24h sensors expose owner income for the previous four calendar years: `income_1_year_ago`, `income_2_years_ago`, `income_3_years_ago`, `income_4_years_ago`. Data comes from the `hire` dict already present in the key figures response — no extra API call. A year absent from the response (data not available) returns **0**; a full API failure (502/503/504) returns **None** so the sensor shows as unavailable rather than silently zeroing out.

---

## [1.2.0] — 2026-05-24

### Added

#### Key-box code sensor
- `keybox_code` — the property's key-box door code, read from `/v1/property/{id}` and updated every 24 hours.

#### Review detail sensors (14 new, all updated every 24 hours)

**Overall category averages** — aggregated across all reviews:
- `review_score_value_for_money`
- `review_score_location`
- `review_score_facilities`
- `review_score_comfort`
- `review_score_cleanliness`

**Most recent individual review:**
- `latest_review_score` — overall score for the newest review
- `latest_review_date` — date of the stay being reviewed
- `latest_review_text` — the full review text
- `latest_reviewer` — reviewer's first name (None if anonymous)

**Most recent review — per-category scores:**
- `latest_review_score_value_for_money`
- `latest_review_score_location`
- `latest_review_score_facilities`
- `latest_review_score_comfort`
- `latest_review_score_cleanliness`

### Improved

- **Transient error retry** — API calls to `/v1/property/{id}`, `/v1/properties/{id}/customerReviews`, and `/novasol/api/key_figures` now retry up to 3 times (after 2 s then 5 s) when the server returns 502, 503, or 504. This addresses intermittent gateway errors observed in production.

---

## [1.1.1] — 2026-05-24

### Added

- **Key-box code sensor** — `sensor.novasol_XXXXX_keybox_code` exposes the property's key-box code, read from the `/v1/property/{id}` endpoint. Updated every 24 hours alongside the other annual stats sensors.

---

## [1.1.0] — 2026-05-24

### Fixed

- **Annual / review sensors now reliable** — resolved the long-standing `key_figures redirected` error that kept the 24-hour sensors unavailable.

  The root cause was a three-part authentication problem with the Drupal-based `/novasol/api/` namespace:

  1. **Shared session discarded cookies.** The integration was using HA's shared `aiohttp` session (`async_get_clientsession`), which uses a `DummyCookieJar` that silently discards `Set-Cookie` headers. Switching to a dedicated `aiohttp.ClientSession()` with a private cookie jar fixes this.
  2. **Stale token restore skipped cookie setup.** On startup, `load_tokens()` only restored the JWT strings — it never re-authenticated with the server, so the Drupal-required cookies (`idToken`, `expiresAt`, etc.) were never present. The fix is to always call `authenticate()` on startup so the server populates the full cookie jar.
  3. **SSO bridge redirect was being blocked.** The `POST /awaze-owner-login` bridge (which establishes the Drupal `SSESS` session cookie) was called with `allow_redirects=False`. This stopped `aiohttp` before the server-side redirect chain completed, so the `SSESS` cookie was never written into the session. Removing the flag lets the full handshake finish.

  No configuration change or re-setup is needed — existing installations will pick up the fix automatically after a HA restart.

---

## [1.0.1] — 2026-04-30 *(superseded by 1.1.0)*

### Fixed

- **Annual / review sensors unavailable** — partial fix: added the `POST /awaze-owner-login` SSO bridge call before every key-figures request. This was necessary but not sufficient on its own; the remaining issues (shared session, startup cookie loss, redirect blocking) were resolved in 1.1.0.

---

## [1.0.0] — 2026-04-30

### Added

#### New sensors — current stay
- `current_guest` — name of the guest currently checked in (None when vacant)
- `current_checkout` — checkout date of the active stay
- `current_booking_nights` — length of the current stay in nights

#### New sensor — booking history
- `next_booking_booked_on` — date the next booking was originally placed

#### Annual performance sensors (updated every 24 hours)
Six new sensors sourced from the Novasol key-figures and reviews APIs:
- `annual_income` — total owner hire income for the current calendar year (DKK)
- `annual_guest_days` — total guest nights for the current calendar year
- `annual_electricity` — electricity cost charged to the owner this year (DKK)
- `annual_occupancy` — occupancy rate: guest days as a percentage of available days (%)
- `review_score` — overall Feefo guest review score (0–5)
- `review_count` — total number of guest reviews

#### Dual update cycle
A second `NovaSolStatsCoordinator` runs every 24 hours alongside the existing 6-hour booking coordinator. Booking sensors, the calendar, and the binary sensor are unaffected. Stats sensors degrade gracefully — if either the key-figures or reviews endpoint is unreachable, the affected sensors return `None` rather than making the whole integration unavailable.

### Changed
- Sensor entity list grows from 14 to 24 (plus the existing binary sensor).

---

## [0.99.4] — 2026-04-27

- Next booking detail sensors: nationality, country, party size, income.

## [0.99.0] — prior

- Initial release: calendar, occupancy binary sensor, next check-in/out dates, days until check-in, upcoming bookings count, YTD income, last-poll timestamp.

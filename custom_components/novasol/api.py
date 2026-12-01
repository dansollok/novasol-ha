"""Novasol API client — pure aiohttp, no browser dependency."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import Callable
from datetime import date, timedelta

import aiohttp
from yarl import URL

from .const import BASE_URL

_LOGGER = logging.getLogger(__name__)

# How many seconds before expiry we proactively refresh
_REFRESH_BUFFER_SECONDS = 300

# Transient HTTP errors worth retrying (gateway/upstream blips)
_TRANSIENT_ERRORS = frozenset({502, 503, 504})
# Seconds to wait before retry attempts 2 and 3
_RETRY_DELAYS = (2, 5)


class AuthError(Exception):
    """Raised when login or refresh fails with bad credentials or dead tokens."""


class MfaRequired(Exception):
    """Raised by authenticate() when Novasol has emailed an MFA code.

    Carries the opaque MFA session that must be passed to verify_mfa().
    """

    def __init__(self, session: str) -> None:
        super().__init__("MFA code required")
        self.session = session


class MfaError(AuthError):
    """Raised by verify_mfa().  `reason` is a config-flow error key."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# verify-mfa HTTP status → config-flow error key (mapping from the Novasol web frontend)
_MFA_STATUS_ERRORS = {
    400: "invalid_code",
    401: "expired_session",
    409: "locked_account",
}


class NovaSolApiClient:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
    ) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._access_token: str = ""
        self._refresh_token: str = ""
        self._token_expiry: float = 0.0  # unix timestamp
        # Full token payload from login / verify-mfa (accessToken, idToken, …),
        # forwarded to the Drupal SSO bridge exactly like the web frontend does.
        self._auth_payload: dict = {}
        # Cookies set by the auth endpoints, persisted so the Drupal bridge
        # still works after an HA restart without a fresh (MFA) login.
        self._cookies: dict[str, str] = {}
        self._token_lock = asyncio.Lock()
        self.on_tokens_updated: Callable[[dict], None] | None = None

    # ── Token management ──────────────────────────────────────────────────────

    def load_tokens(
        self,
        access_token: str,
        refresh_token: str,
        expiry: float,
        auth_payload: dict | None = None,
        cookies: dict[str, str] | None = None,
    ) -> None:
        """Restore tokens (and auth cookies) persisted in the config entry."""
        self._access_token = access_token
        self._refresh_token = refresh_token
        self._token_expiry = expiry
        self._auth_payload = dict(auth_payload or {})
        self._auth_payload.setdefault("accessToken", access_token)
        self._auth_payload.setdefault("refreshToken", refresh_token)
        self._cookies = dict(cookies or {})
        if self._cookies:
            self._session.cookie_jar.update_cookies(self._cookies, URL(BASE_URL))

    def dump_tokens(self) -> dict:
        """Return tokens for persistence in the config entry (keys = CONF_* constants)."""
        return {
            "access_token":  self._access_token,
            "refresh_token": self._refresh_token,
            "token_expiry":  self._token_expiry,
            "auth_payload":  self._auth_payload,
            "cookies":       self._cookies,
        }

    def _token_needs_refresh(self) -> bool:
        return time.time() > self._token_expiry - _REFRESH_BUFFER_SECONDS

    @staticmethod
    def _parse_expiry(access_token: str) -> float:
        """Decode the JWT payload (no signature verification needed) to get exp."""
        try:
            parts = access_token.split(".")
            payload = parts[1] + "=" * (-len(parts[1]) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload))
            return float(claims["exp"])
        except Exception:
            # Fall back to 55 minutes from now
            return time.time() + 3300

    def _store_tokens(self, data: dict, resp: aiohttp.ClientResponse, *, merge: bool) -> None:
        """Store a token response (login, verify-mfa or refresh) and notify the owner."""
        _LOGGER.debug("Token response keys: %s", sorted(data))
        payload = {k: v for k, v in data.items() if k not in ("mfaRequired", "mfaSession")}
        self._auth_payload = {**self._auth_payload, **payload} if merge else payload
        self._access_token = data["accessToken"]
        if data.get("refreshToken"):
            self._refresh_token = data["refreshToken"]
        self._token_expiry = self._parse_expiry(self._access_token)
        for name, morsel in resp.cookies.items():
            self._cookies[name] = morsel.value
        if self.on_tokens_updated:
            self.on_tokens_updated(self.dump_tokens())

    async def authenticate(self) -> None:
        """Username + password login.

        Raises MfaRequired when Novasol has emailed a code (call verify_mfa()
        next), AuthError on bad credentials.
        """
        async with self._session.post(
            f"{BASE_URL}/api/auth/login?locale=da",
            json={"username": self._username, "password": self._password},
            headers={"Content-Type": "application/json"},
        ) as resp:
            if resp.status in (400, 401):
                raise AuthError("Invalid username or password")
            resp.raise_for_status()
            data = await resp.json(content_type=None)
            if data.get("mfaRequired"):
                _LOGGER.debug("Login accepted — MFA code emailed")
                raise MfaRequired(data.get("mfaSession") or "")
            self._store_tokens(data, resp, merge=False)
        _LOGGER.debug("Login successful (no MFA), token expires at %s", self._token_expiry)

    async def verify_mfa(self, code: str, mfa_session: str) -> None:
        """Confirm the emailed MFA code. Raises MfaError on failure."""
        async with self._session.post(
            f"{BASE_URL}/api/auth/verify-mfa",
            json={"mfaCode": code, "session": mfa_session, "username": self._username},
            headers={"Content-Type": "application/json"},
        ) as resp:
            if resp.status not in (200, 201):
                body = await resp.text()
                _LOGGER.debug("verify-mfa failed: HTTP %s — %s", resp.status, body[:200])
                raise MfaError(_MFA_STATUS_ERRORS.get(resp.status, "unknown"))
            data = await resp.json(content_type=None)
            if not data.get("accessToken"):
                raise MfaError("unknown")
            self._store_tokens(data, resp, merge=False)
        _LOGGER.debug("MFA verified, token expires at %s", self._token_expiry)

    async def _refresh_access_token(self) -> bool:
        """Use the refresh token to get a new access token.

        Returns False when the server rejects the refresh token (it is dead and a
        new MFA login is needed).  Network / server errors propagate so a
        temporary outage does not trigger re-authentication.
        """
        async with self._session.post(
            f"{BASE_URL}/api/auth/refresh",
            json={
                "accessToken":  self._access_token,
                "refreshToken": self._refresh_token,
            },
            headers={"Content-Type": "application/json"},
        ) as resp:
            if resp.status in (400, 401, 403):
                body = await resp.text()
                _LOGGER.warning("Token refresh rejected: HTTP %s — %s", resp.status, body[:200])
                return False
            resp.raise_for_status()
            data = await resp.json(content_type=None)
            if not data.get("accessToken"):
                _LOGGER.warning("Token refresh response had no accessToken (keys: %s)", sorted(data))
                return False
            self._store_tokens(data, resp, merge=True)
        _LOGGER.debug("Token refreshed, expires at %s", self._token_expiry)
        return True

    async def ensure_valid_token(self) -> None:
        """Ensure we have a valid access token.

        Never falls back to a password login: with MFA that would email a code
        nobody is there to enter.  Raises AuthError so HA starts a re-auth flow.
        """
        async with self._token_lock:
            if not self._token_needs_refresh():
                return
            if not self._refresh_token:
                raise AuthError("No refresh token stored — re-authentication required")
            if not await self._refresh_access_token():
                raise AuthError("Refresh token expired — re-authentication required")

    # ── HTTP helpers ──────────────────────────────────────────────────────────

    async def _get_json(self, url: str, **kwargs) -> dict:
        """GET JSON with up to 3 attempts, backing off on 502/503/504."""
        for attempt in range(len(_RETRY_DELAYS) + 1):
            if attempt:
                delay = _RETRY_DELAYS[attempt - 1]
                _LOGGER.warning("GET %s: transient error, retry %d/%d in %ds", url, attempt, len(_RETRY_DELAYS), delay)
                await asyncio.sleep(delay)
            async with self._session.get(url, **kwargs) as resp:
                if resp.status in _TRANSIENT_ERRORS and attempt < len(_RETRY_DELAYS):
                    continue
                resp.raise_for_status()
                return await resp.json()

    # ── API calls ─────────────────────────────────────────────────────────────

    def _auth_headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self._access_token}",
            "Content-Type":  "application/json",
        }

    async def get_properties(self) -> list[dict]:
        """Return the list of properties owned by this account."""
        await self.ensure_valid_token()
        async with self._session.get(
            f"{BASE_URL}/v1/users/properties",
            headers=self._auth_headers(),
        ) as resp:
            resp.raise_for_status()
            data = await resp.json()

        properties = []
        for site in data.get("sites", []):
            for prop in site.get("siteProperties", []):
                for unit in prop.get("propertyUnits", []):
                    properties.append({
                        "property_id":   prop["propertyId"],
                        "unit_id":       unit["unitId"],
                        "name":          prop.get("propertyName", prop["propertyId"]),
                        "link":          prop.get("link", ""),
                        "thumbnail":     prop.get("thumbnail", ""),
                        "max_adults":    prop.get("propertyCapacity", {}).get("maxAdults", 0),
                        "contract_end":  unit.get("endDateTime", ""),
                    })
        return properties

    async def get_bookings(
        self,
        property_id: str,
        unit_id: str = "1",
        from_date: date | None = None,
        to_date: date | None = None,
    ) -> list[dict]:
        """Fetch the full booking list for a property."""
        _LOGGER.debug("GET bookinglist %s/%s %s→%s", property_id, unit_id, from_date, to_date)
        await self.ensure_valid_token()

        today = date.today()
        if from_date is None:
            from_date = today.replace(month=1, day=1)
        if to_date is None:
            to_date = (today + timedelta(days=730)).replace(month=12, day=31)

        params = {
            "propertyId": property_id,
            "unitId":     unit_id,
            "fromDate":   from_date.isoformat(),
            "toDate":     to_date.isoformat(),
            "searchBy":   "arrival",
            "searchType": "calendar",
        }
        async with self._session.get(
            f"{BASE_URL}/v1/properties/bookinglist",
            params=params,
            headers=self._auth_headers(),
        ) as resp:
            resp.raise_for_status()
            data = await resp.json()

        return [_parse_booking(b) for b in data.get("bookings", [])]

    async def _ensure_drupal_session(self) -> None:
        """Call the Awaze SSO bridge to establish a Drupal session.

        The web frontend POSTs {username, ...full token payload}; we do the same.  GET and
        query-param approaches return 422 "User parameters missing".  On success
        the server sets a Drupal SSESS cookie; allow_redirects is left enabled so
        any server-side redirect chain completes and the cookie is stored.

        Drupal wraps upstream failures in an HTTP 200 whose JSON body carries the
        real status (e.g. {"data":"Bad Gateway...","status":502}), so the body
        status is checked for transient errors too.  Raises RuntimeError if login
        is not confirmed, since key_figures would only redirect to the login page.
        """
        for attempt in range(len(_RETRY_DELAYS) + 1):
            if attempt:
                delay = _RETRY_DELAYS[attempt - 1]
                _LOGGER.warning(
                    "Drupal SSO bridge: transient error, retry %d/%d in %ds",
                    attempt, len(_RETRY_DELAYS), delay,
                )
                await asyncio.sleep(delay)
            async with self._session.post(
                f"{BASE_URL}/awaze-owner-login",
                json={"username": self._username, **self._auth_payload},
            ) as resp:
                try:
                    body = await resp.text()
                except Exception:
                    body = ""
                http_status = resp.status
            _LOGGER.debug("Drupal SSO bridge: HTTP %s — %s", http_status, body[:200])
            if "User login success" in body:
                return
            status = http_status
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict) and isinstance(parsed.get("status"), int):
                    status = parsed["status"]
            except ValueError:
                pass
            if status in _TRANSIENT_ERRORS and attempt < len(_RETRY_DELAYS):
                continue
            raise RuntimeError(
                f"Drupal SSO bridge did not confirm login (HTTP {http_status},"
                f" body status {status}): {body[:200]}"
            )

    async def get_key_figures(self, property_id: str) -> dict:
        """Fetch annual key figures from the Drupal API namespace.

        Uses session cookies (auth cookies + the SSO bridge's Drupal cookie) rather
        than Bearer tokens — no Authorization header is sent.
        """
        await self.ensure_valid_token()
        await self._ensure_drupal_session()
        url = f"{BASE_URL}/novasol/api/key_figures"
        for attempt in range(len(_RETRY_DELAYS) + 1):
            if attempt:
                delay = _RETRY_DELAYS[attempt - 1]
                _LOGGER.warning("key_figures: transient error, retry %d/%d in %ds", attempt, len(_RETRY_DELAYS), delay)
                await asyncio.sleep(delay)
            async with self._session.get(
                url,
                params={"rentalId": property_id},
                allow_redirects=False,
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    raise RuntimeError(
                        f"key_figures redirected to {resp.headers.get('location', '?')}"
                        " — Drupal session not established"
                    )
                if resp.status in _TRANSIENT_ERRORS and attempt < len(_RETRY_DELAYS):
                    continue
                resp.raise_for_status()
                return await resp.json()

    async def get_property_detail(self, property_id: str) -> dict:
        """Fetch the property detail page, which contains the key-box code."""
        await self.ensure_valid_token()
        return await self._get_json(
            f"{BASE_URL}/v1/property/{property_id}",
            params={"lang": "da"},
            headers=self._auth_headers(),
        )

    async def get_reviews(self, property_id: str) -> dict:
        """Fetch guest review summary from Feefo via the v1 API."""
        await self.ensure_valid_token()
        return await self._get_json(
            f"{BASE_URL}/v1/properties/{property_id}/customerReviews",
            params={"language": "da"},
            headers=self._auth_headers(),
        )

    async def get_booking_detail(self, booking_id: str) -> dict | None:
        """Fetch rich detail for a single customer booking."""
        await self.ensure_valid_token()
        async with self._session.get(
            f"{BASE_URL}/v1/bookings/{booking_id}",
            headers=self._auth_headers(),
        ) as resp:
            if resp.status == 404:
                return None
            resp.raise_for_status()
            data = await resp.json()

        return data[0] if data else None


# ── Parsing helpers ───────────────────────────────────────────────────────────

def _parse_booking(raw: dict) -> dict:
    return {
        "booking_id":        raw["bookingId"],
        "state":             raw["state"],
        "property_id":       raw["propertyId"],
        "check_in":          raw["startDate"],
        "check_out":         raw["endDate"],
        "nights":            raw["nights"],
        "guest_name":        raw.get("leadGuest") or None,
        "guest_nationality": raw.get("leadGuestNationality") or None,
        "adults":            raw.get("adultsCount", 0),
        "children":          raw.get("combinedChildAndInfantsCount", 0),
        "pets":              raw.get("petsCount", 0),
        "booked_on":         raw.get("bookedOnDate") or None,
        "owner_income_dkk":  raw.get("ownerIncome") or None,
        "currency":          raw.get("currency") or None,
        "is_owner_block":    raw["state"] == "Owner",
        "extras_ordered":    raw.get("extrasOrdered", False),
    }

"""DataUpdateCoordinator for Novasol bookings."""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import AuthError, NovaSolApiClient
from .const import (
    DOMAIN,
    SCAN_INTERVAL_HOURS,
    SCAN_INTERVAL_STATS_HOURS,
)

_LOGGER = logging.getLogger(__name__)


class NovaSolCoordinator(DataUpdateCoordinator):
    """Fetches bookings.  Token persistence is handled by the client callback."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: NovaSolApiClient,
        property_id: str,
        unit_id: str,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(hours=SCAN_INTERVAL_HOURS),
        )
        self._entry = entry
        self._client = client
        self.property_id = property_id
        self.unit_id = unit_id

    async def _async_update_data(self) -> dict:
        _LOGGER.debug("Fetching bookings for property %s", self.property_id)
        try:
            bookings = await self._client.get_bookings(
                self.property_id,
                self.unit_id,
                from_date=date.today().replace(month=1, day=1),
                to_date=(date.today() + timedelta(days=730)).replace(month=12, day=31),
            )
        except AuthError as exc:
            raise ConfigEntryAuthFailed(str(exc)) from exc
        except Exception as exc:
            raise UpdateFailed(f"Error fetching bookings: {exc}") from exc

        customer = [b for b in bookings if not b["is_owner_block"]]
        owner    = [b for b in bookings if     b["is_owner_block"]]
        _LOGGER.debug(
            "Fetched %d bookings (%d customer, %d owner blocks)",
            len(bookings), len(customer), len(owner),
        )

        today = date.today()

        # Next upcoming customer booking
        future_customer = sorted(
            [b for b in customer if date.fromisoformat(b["check_out"]) > today],
            key=lambda b: b["check_in"],
        )
        next_booking = future_customer[0] if future_customer else None
        if next_booking:
            _LOGGER.debug(
                "Next booking: %s (%s) checking in %s",
                next_booking.get("guest_name", "unknown"),
                next_booking["booking_id"],
                next_booking["check_in"],
            )
        else:
            _LOGGER.debug("No upcoming customer bookings found")

        # Is the property occupied right now?
        occupied_booking = next(
            (
                b for b in customer
                if date.fromisoformat(b["check_in"]) <= today < date.fromisoformat(b["check_out"])
            ),
            None,
        )
        if occupied_booking:
            _LOGGER.info(
                "Property currently occupied by %s (checkout %s)",
                occupied_booking.get("guest_name", "unknown"),
                occupied_booking["check_out"],
            )

        # YTD income
        ytd_income = sum(
            b["owner_income_dkk"] or 0
            for b in customer
            if b["booked_on"] and b["booked_on"].startswith(str(today.year))
        )
        _LOGGER.debug("YTD income: %d DKK", ytd_income)

        # Occupancy for the calendar year: guest nights as a share of the days
        # not blocked by the owner (includes future bookings this year).
        year = today.year
        guest_days = sum(_days_in_year(b["check_in"], b["check_out"], year) for b in customer)
        owner_days = sum(_days_in_year(b["check_in"], b["check_out"], year) for b in owner)
        available = (date(year + 1, 1, 1) - date(year, 1, 1)).days - owner_days
        occupancy = round(guest_days / available * 100, 1) if available > 0 else None

        # Unseen portal notifications; optional, so a failure never fails bookings.
        try:
            unseen = await self._client.get_unseen_notifications()
        except AuthError as exc:
            raise ConfigEntryAuthFailed(str(exc)) from exc
        except Exception as exc:
            _LOGGER.warning("Failed to fetch notification count: %s", exc)
            unseen = None

        return {
            "bookings":         bookings,
            "customer":         customer,
            "owner_blocks":     owner,
            "next_booking":     next_booking,
            "occupied_booking": occupied_booking,
            "is_occupied":      occupied_booking is not None,
            "ytd_income_dkk":   ytd_income,
            "upcoming_count":   len(future_customer),
            "annual_occupancy": occupancy,
            "unseen_notifications": unseen,
            "last_poll":        datetime.now(timezone.utc),
        }


class NovaSolStatsCoordinator(DataUpdateCoordinator):
    """Fetches slowly-changing data: annual key figures and review scores (every 24 h)."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: NovaSolApiClient,
        property_id: str,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_stats",
            update_interval=timedelta(hours=SCAN_INTERVAL_STATS_HOURS),
        )
        self._client = client
        self.property_id = property_id
        # Last successful raw responses, reused when a fetch fails so one outage
        # doesn't blank sensors that held good values.
        self._last_performance: dict | None = None
        self._last_reviews: dict | None = None
        self._last_property_detail: dict | None = None

    async def _async_update_data(self) -> dict:
        # Check auth once up front: a dead refresh token must start re-auth
        # rather than being swallowed by the per-endpoint warnings below.
        try:
            await self._client.ensure_valid_token()
        except AuthError as exc:
            raise ConfigEntryAuthFailed(str(exc)) from exc
        except Exception as exc:
            raise UpdateFailed(f"Error refreshing token: {exc}") from exc

        failed: list[str] = []

        try:
            self._last_performance = await self._client.get_performance(self.property_id)
        except Exception as exc:
            failed.append("performance")
            _LOGGER.warning(
                "Failed to fetch performance: %s%s", exc,
                " (keeping previous values)" if self._last_performance is not None else "",
            )

        try:
            self._last_reviews = await self._client.get_reviews(self.property_id)
        except Exception as exc:
            failed.append("reviews")
            _LOGGER.warning("Failed to fetch reviews: %s", exc)

        try:
            self._last_property_detail = await self._client.get_property_detail(self.property_id)
        except Exception as exc:
            failed.append("property detail")
            _LOGGER.warning("Failed to fetch property detail: %s", exc)

        # Retry failed sections hourly rather than waiting the full stats interval.
        normal = timedelta(hours=SCAN_INTERVAL_STATS_HOURS)
        retry = min(timedelta(hours=1), normal)
        self.update_interval = retry if failed else normal

        if len(failed) == 3:
            # Nothing fetched: fail the update so entities go unavailable instead
            # of reporting success with stale or empty data.
            raise UpdateFailed(
                "Failed to fetch performance, reviews and property detail; retrying in 1 h"
            )

        performance = self._last_performance or {}
        reviews = self._last_reviews or {}
        property_detail = self._last_property_detail or {}

        keybox_code = (
            property_detail.get("location", {}).get("keyBoxCode")
            or property_detail.get("arrival", {}).get("keyLocation", {}).get("keyCode")
        )

        # Category aggregate scores (keyed by Feefo category id)
        cats = {c["id"]: c["score"] for c in reviews.get("overallCategories", [])}

        # Most recent individual review (API returns newest first)
        latest = (reviews.get("reviews") or [None])[0]
        latest_cats = {c["id"]: c["score"] for c in (latest or {}).get("reviewCategories", [])}

        return {
            "annual_income":                        performance.get("income"),
            "annual_guest_days":                    performance.get("daysBooked"),
            "dynamic_pricing":                      _status(performance, "dynamicPricing"),
            "short_breaks":                         _status(performance, "shortBreaks"),
            "flexible_arrival":                     _status(performance, "flexibleArrival"),
            "review_score":                         reviews.get("averageScore"),
            "review_count":                         reviews.get("numberOfReviews"),
            "review_cat_value_for_money":           cats.get("value-for-money"),
            "review_cat_location":                  cats.get("location"),
            "review_cat_facilities":                cats.get("facilities"),
            "review_cat_comfort":                   cats.get("comfort"),
            "review_cat_cleanliness":               cats.get("cleanliness"),
            "latest_review_score":                  latest["score"] if latest else None,
            "latest_review_date":                   latest["holidayDate"] if latest else None,
            "latest_review_text":                   (latest.get("review") or None) if latest else None,
            "latest_reviewer":                      (latest.get("reviewedBy", {}).get("name") or None) if latest else None,
            "latest_review_cat_value_for_money":    latest_cats.get("value-for-money"),
            "latest_review_cat_location":           latest_cats.get("location"),
            "latest_review_cat_facilities":         latest_cats.get("facilities"),
            "latest_review_cat_comfort":            latest_cats.get("comfort"),
            "latest_review_cat_cleanliness":        latest_cats.get("cleanliness"),
            "keybox_code":                          keybox_code,
        }


def _status(performance: dict, key: str) -> str | None:
    """Plan-setting status from the performance response, e.g. 'active'."""
    status = (performance.get(key) or {}).get("status")
    return status.lower() if isinstance(status, str) else None


def _days_in_year(start: str, end: str, year: int) -> int:
    """Nights of a stay [start, end) that fall within the given calendar year."""
    lo = max(date.fromisoformat(start), date(year, 1, 1))
    hi = min(date.fromisoformat(end), date(year + 1, 1, 1))
    return max((hi - lo).days, 0)

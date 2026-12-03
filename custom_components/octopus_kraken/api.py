"""Octopus Energy API client: REST (HTTP basic auth) and GraphQL (JWT)."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any

import aiohttp

from .const import (
    GRAPHQL_URL,
    METER_INFO_MAX_AGE,
    REST_BASE,
    SLUG_POWER_DOWN,
    SLUG_POWER_UP,
)
from .models import MeterInfo, parse_meter_info

_LOGGER = logging.getLogger(__name__)
_TIMEOUT = aiohttp.ClientTimeout(total=30)
_MAX_PAGES = 10

# Error codes (from the Kraken docs) that mean "your token is no good".
#   KT-CT-1111 Unauthorized, KT-CT-1112 Authorization header not provided.
# KT-CT-1124 (JWT expired) is from memory, not the docs.
_AUTH_ERROR_CODES = {"KT-CT-1111", "KT-CT-1112", "KT-CT-1124"}


class OctopusError(Exception):
    """Base class."""


class OctopusAuthError(OctopusError):
    """Bad API key / not allowed."""


class OctopusApiError(OctopusError):
    """Anything else that went wrong talking to Octopus."""


class OctopusNotFoundError(OctopusApiError):
    """HTTP 404 (for example an unknown account number)."""


# --------------------------------------------------------------------------
# GraphQL documents
# --------------------------------------------------------------------------
_EVENT_FIELDS = (
    "edges { node { code name startAt endAt isEventParticipant } } "
    "pageInfo { hasNextPage endCursor }"
)

OBTAIN_TOKEN = """
mutation ObtainKrakenToken($input: ObtainJSONWebTokenInput!) {
  obtainKrakenToken(input: $input) { token refreshToken refreshExpiresIn }
}
"""

# One request for everything GraphQL-based: both campaigns, Octoplus status and
# our own API points budget. Total complexity is well under the 200 limit.
FLEX_QUERY = (
    """
query OctopusKraken($account: String!, $mpan: String!, $slugUp: String!,
                    $slugDown: String!, $first: Int!) {
  powerUp: customerFlexibilityCampaignEvents(
      accountNumber: $account, campaignSlug: $slugUp,
      supplyPointIdentifier: $mpan, first: $first) { #EVENTS# }
  powerDown: customerFlexibilityCampaignEvents(
      accountNumber: $account, campaignSlug: $slugDown,
      supplyPointIdentifier: $mpan, first: $first) { #EVENTS# }
  octoplusAccountInfo(accountNumber: $account) {
    enrollmentStatus isLoyaltyPointsUser shouldUseV2
  }
  rateLimitInfo {
    pointsAllowanceRateLimit { isBlocked limit remainingPoints ttl usedPoints }
  }
}
""".replace("#EVENTS#", _EVENT_FIELDS)
)

# Follow-up page for a campaign if it has more than one page of events.
EVENTS_PAGE_QUERY = (
    """
query OctopusKrakenPage($account: String!, $mpan: String!, $slug: String!,
                        $first: Int!, $after: String) {
  customerFlexibilityCampaignEvents(
      accountNumber: $account, campaignSlug: $slug,
      supplyPointIdentifier: $mpan, first: $first, after: $after) { #EVENTS# }
}
""".replace("#EVENTS#", _EVENT_FIELDS)
)

_PAGE_SIZE = 100  # the API rejects first > 100
_MAX_EVENT_PAGES = 5


def _iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class OctopusApi:
    """Thin async client. Also counts calls so the API sensor can report them."""

    def __init__(self, session: aiohttp.ClientSession, account_number: str, api_key: str) -> None:
        self._session = session
        self.account_number = account_number
        self._api_key = api_key

        # GraphQL token state (token lasts 60 min, refresh token ~7 days).
        self._token: str | None = None
        self._token_expiry = 0.0
        self._refresh_token: str | None = None
        self._refresh_expiry = 0.0
        self._token_lock = asyncio.Lock()

        # Cached account discovery.
        self._meter: MeterInfo | None = None
        self._meter_fetched: datetime | None = None
        self._meter_lock = asyncio.Lock()
        self._working_serial: str | None = None

        # Diagnostics surfaced by the API usage sensor.
        self.rest_calls = 0
        self.graphql_calls = 0
        self.last_success: datetime | None = None
        self.last_error: str | None = None

    # ---------------------------------------------------------------- REST
    async def _rest_get(self, url: str, params: dict[str, Any] | None = None) -> Any:
        self.rest_calls += 1
        try:
            async with self._session.get(
                url,
                params=params,
                auth=aiohttp.BasicAuth(self._api_key, ""),
                timeout=_TIMEOUT,
            ) as resp:
                if resp.status in (401, 403):
                    raise OctopusAuthError(f"Octopus REST API refused the request ({resp.status})")
                if resp.status == 404:
                    raise OctopusNotFoundError(f"Not found: {url}")
                resp.raise_for_status()
                data = await resp.json()
        except OctopusError as err:
            self.last_error = str(err)
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            self.last_error = f"REST request failed: {err}"
            raise OctopusApiError(self.last_error) from err
        self.last_success = datetime.now(timezone.utc)
        return data

    async def _rest_get_all(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """Fetch every page of a paginated REST list."""
        results: list[dict[str, Any]] = []
        url: str | None = f"{REST_BASE}{path}"
        query: dict[str, Any] | None = params
        for _ in range(_MAX_PAGES):
            data = await self._rest_get(url, query)
            results.extend(data.get("results", []))
            url = data.get("next")
            if not url:
                break
            query = None  # "next" is already a full URL with its own query string
        return results

    async def async_get_meter_info(self, force: bool = False) -> MeterInfo:
        """Find our import MPAN / meter serial(s) / tariff. Cached for a few hours."""
        async with self._meter_lock:
            now = datetime.now(timezone.utc)
            if (
                not force
                and self._meter is not None
                and self._meter_fetched is not None
                and now - self._meter_fetched < METER_INFO_MAX_AGE
            ):
                return self._meter
            account = await self._rest_get(f"{REST_BASE}/accounts/{self.account_number}/")
            try:
                self._meter = parse_meter_info(account, now)
            except ValueError as err:
                raise OctopusApiError(str(err)) from err
            self._meter_fetched = now
            return self._meter

    async def async_get_rates(self, meter: MeterInfo, start: datetime, end: datetime) -> list[dict]:
        if meter.tariff_code.startswith("E-2R"):
            raise OctopusApiError(
                f"Tariff {meter.tariff_code} has separate day/night registers (Economy 7 style); "
                "this version only supports single-rate / half-hourly tariffs"
            )
        path = (
            f"/products/{meter.product_code}/electricity-tariffs/"
            f"{meter.tariff_code}/standard-unit-rates/"
        )
        return await self._rest_get_all(
            path,
            {"period_from": _iso_utc(start), "period_to": _iso_utc(end), "page_size": 500},
        )

    async def async_get_standing_charges(
        self, meter: MeterInfo, start: datetime, end: datetime
    ) -> list[dict]:
        path = (
            f"/products/{meter.product_code}/electricity-tariffs/"
            f"{meter.tariff_code}/standing-charges/"
        )
        return await self._rest_get_all(
            path,
            {"period_from": _iso_utc(start), "period_to": _iso_utc(end), "page_size": 500},
        )

    async def async_get_consumption(
        self, meter: MeterInfo, start: datetime, end: datetime
    ) -> list[dict]:
        """Half-hourly consumption. Tries each meter serial until one returns data."""
        serials = list(meter.serials)
        if self._working_serial in serials:  # try the one that worked last time first
            serials.remove(self._working_serial)
            serials.insert(0, self._working_serial)
        params = {
            "period_from": _iso_utc(start),
            "period_to": _iso_utc(end),
            "page_size": 250,
            "order_by": "period",
        }
        for serial in serials:
            path = f"/electricity-meter-points/{meter.mpan}/meters/{serial}/consumption/"
            try:
                results = await self._rest_get_all(path, params)
            except OctopusNotFoundError:
                continue
            if results:
                self._working_serial = serial
                return results
        return []

    # ------------------------------------------------------------- GraphQL
    async def _post(self, query: str, variables: dict[str, Any], token: str | None) -> dict:
        self.graphql_calls += 1
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = token  # the raw token, no "Bearer" prefix
        try:
            async with self._session.post(
                GRAPHQL_URL,
                json={"query": query, "variables": variables},
                headers=headers,
                timeout=_TIMEOUT,
            ) as resp:
                resp.raise_for_status()  # GraphQL normally answers 200 even for errors
                payload = await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            self.last_error = f"GraphQL request failed: {err}"
            raise OctopusApiError(self.last_error) from err
        self.last_success = datetime.now(timezone.utc)
        return payload

    async def _obtain_token(self, token_input: dict[str, str]) -> None:
        payload = await self._post(OBTAIN_TOKEN, {"input": token_input}, token=None)
        result = (payload.get("data") or {}).get("obtainKrakenToken")
        if not result or not result.get("token"):
            self.last_error = "Octopus refused the API key"
            raise OctopusAuthError(self.last_error)
        self._token = result["token"]
        self._token_expiry = time.time() + 3600
        self._refresh_token = result.get("refreshToken")
        self._refresh_expiry = float(result.get("refreshExpiresIn") or 0)  # unix timestamp

    async def _async_get_token(self) -> str:
        async with self._token_lock:
            now = time.time()
            if self._token and now < self._token_expiry - 300:  # renew 5 min early
                return self._token
            if self._refresh_token and now < self._refresh_expiry - 60:
                try:
                    await self._obtain_token({"refreshToken": self._refresh_token})
                    return self._token  # type: ignore[return-value]
                except OctopusAuthError:
                    self._refresh_token = None
            await self._obtain_token({"APIKey": self._api_key})
            return self._token  # type: ignore[return-value]

    @staticmethod
    def _is_auth_error(error: dict[str, Any]) -> bool:
        return (error.get("extensions") or {}).get("errorCode") in _AUTH_ERROR_CODES

    async def _graphql(self, query: str, variables: dict[str, Any]) -> dict:
        """Run an authenticated query; retry once with a fresh token if it was rejected."""
        for attempt in (1, 2):
            token = await self._async_get_token()
            payload = await self._post(query, variables, token)
            errors = payload.get("errors") or []
            if not payload.get("data") and errors:
                if attempt == 1 and any(self._is_auth_error(e) for e in errors):
                    self._token = None  # force a new token and try again
                    continue
                message = "; ".join(e.get("message", "?") for e in errors)
                self.last_error = f"GraphQL error: {message}"
                if any(self._is_auth_error(e) for e in errors):
                    raise OctopusAuthError(self.last_error)
                raise OctopusApiError(self.last_error)
            return payload
        raise OctopusApiError("GraphQL authentication retry failed")  # pragma: no cover

    async def async_validate(self) -> MeterInfo:
        """Used by the config flow: check the key works on both REST and GraphQL."""
        meter = await self.async_get_meter_info(force=True)
        await self._async_get_token()
        return meter

    async def async_get_flex_data(self, mpan: str) -> dict[str, Any]:
        """Campaign events + Octoplus + API budget in one go.

        Returns raw edge lists / dicts plus a list of per-field error messages;
        a failing field (e.g. not enrolled in Octoplus) does not sink the rest.
        """
        variables = {
            "account": self.account_number,
            "mpan": mpan,
            "slugUp": SLUG_POWER_UP,
            "slugDown": SLUG_POWER_DOWN,
            "first": _PAGE_SIZE,
        }
        payload = await self._graphql(FLEX_QUERY, variables)
        data = payload.get("data") or {}
        errors = [
            f"{'.'.join(str(p) for p in e.get('path') or [])}: {e.get('message', '?')}"
            for e in payload.get("errors") or []
        ]

        result: dict[str, Any] = {"errors": errors}
        for key, slug in (("powerUp", SLUG_POWER_UP), ("powerDown", SLUG_POWER_DOWN)):
            block = data.get(key) or {}
            edges = list(block.get("edges") or [])
            page_info = block.get("pageInfo") or {}
            pages = 1
            while page_info.get("hasNextPage") and pages < _MAX_EVENT_PAGES:
                more = await self._graphql(
                    EVENTS_PAGE_QUERY,
                    {
                        "account": self.account_number,
                        "mpan": mpan,
                        "slug": slug,
                        "first": _PAGE_SIZE,
                        "after": page_info.get("endCursor"),
                    },
                )
                block = (more.get("data") or {}).get("customerFlexibilityCampaignEvents") or {}
                edges.extend(block.get("edges") or [])
                page_info = block.get("pageInfo") or {}
                pages += 1
            result[key] = edges

        result["octoplus"] = data.get("octoplusAccountInfo")
        result["rate_limit"] = (data.get("rateLimitInfo") or {}).get("pointsAllowanceRateLimit")
        return result

"""Asynchronous Sensus portal API for electric, gas and water meters."""

import asyncio
from datetime import datetime, time
from urllib.parse import quote, urljoin, urlsplit

import aiohttp

from .const import LOGGER, UTILITIES


class SensusAnalyticsApiClientError(Exception):
    """A portal response cannot be used."""


class AuthenticationError(SensusAnalyticsApiClientError):
    """The portal rejected the supplied credentials."""


class MeterSummaryUnavailable(SensusAnalyticsApiClientError):
    """The portal recognizes the account but has no meter summary."""


class SensusAnalyticsApiClient:
    """One isolated cookie session per configured meter."""

    def __init__(self, session, settings):
        self.session = session
        self.settings = settings
        self.utility = settings["utility"]
        self._login_lock = asyncio.Lock()
        self._session_generation = 0
        if self.utility not in UTILITIES:
            raise ValueError("Unsupported utility")

    def url(self, path):
        """Keep any portal path prefix."""
        return urljoin(self.settings["base_url"].rstrip("/") + "/", path)

    async def async_authenticate(self):
        """Spring redirects both successful and failed logins."""
        try:
            async with self.session.post(
                self.url("j_spring_security_check"),
                data={"j_username": self.settings["username"], "j_password": self.settings["password"]},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                location = urlsplit(response.headers.get("Location", ""))
                marker = (location.path + location.query + location.fragment).lower()
                if response.status in (200, 401) or (
                    response.status == 302 and any(s in marker for s in ("error", "fail", "login"))
                ):
                    raise AuthenticationError("Portal rejected credentials")
                if response.status != 302:
                    raise SensusAnalyticsApiClientError("Portal login unavailable")
        except (aiohttp.ClientError, TimeoutError) as err:
            raise SensusAnalyticsApiClientError("Unable to contact portal") from err

    async def request(self, method, path, **kwargs):
        """Reuse the login, renewing it once if the portal expires the cookie."""
        generation = self._session_generation
        if not generation:
            await self._async_refresh_session(generation)
            generation = self._session_generation
        try:
            return await self._async_request_json(method, path, **kwargs)
        except AuthenticationError:
            await self._async_refresh_session(generation)
        try:
            return await self._async_request_json(method, path, **kwargs)
        except AuthenticationError as err:
            raise SensusAnalyticsApiClientError("Portal session unavailable after login") from err

    async def _async_refresh_session(self, generation):
        async with self._login_lock:
            if generation == self._session_generation:
                await self.async_authenticate()
                self._session_generation += 1

    async def _async_request_json(self, method, path, **kwargs):
        """Read JSON without logging account details or response bodies."""
        try:
            async with self.session.request(
                method, self.url(path), timeout=aiohttp.ClientTimeout(total=20), allow_redirects=False, **kwargs
            ) as response:
                if response.status in (301, 302, 401):
                    raise AuthenticationError("Portal session expired")
                response.raise_for_status()
                payload = await response.json(content_type=None)
                if not isinstance(payload, dict):
                    raise ValueError("Expected an object")
                return payload
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise SensusAnalyticsApiClientError("Invalid or unavailable portal response") from err

    async def async_get_data(self, *, account_number, meter_number, target_date=None):
        """Fetch meter summary; delayed hourly data is best effort."""
        payload = await self.request(
            "POST",
            f"{self.utility}/widget/byPage",
            json={"group": "meters", "accountNumber": account_number, "deviceId": meter_number},
        )
        widgets = [
            w["data"] for w in payload.get("widgetList", []) if isinstance(w, dict) and isinstance(w.get("data"), dict)
        ]
        if (
            payload.get("operationSuccess") is True
            and len(widgets) == 1
            and widgets[0].get("nodata") is True
            and not widgets[0].get("devices")
            and str(widgets[0].get("accountNumber")) == str(account_number)
        ):
            raise MeterSummaryUnavailable("Portal returned an empty meter summary")
        devices = [d for widget in widgets for d in widget.get("devices") or [] if isinstance(d, dict)]
        matching = [d for d in devices if str(d.get("meterId")) == str(meter_number)]
        if matching:
            data = dict(matching[0])
        elif len(devices) == 1:
            data = dict(devices[0])
        else:
            raise SensusAnalyticsApiClientError("Requested meter missing or ambiguous")
        if target_date is None:
            return data
        try:
            data["hourly_usage_data"] = await self.async_get_hourly_data(
                account_number=account_number, meter_number=meter_number, target_date=target_date
            )
        except AuthenticationError:
            raise
        except SensusAnalyticsApiClientError:
            LOGGER.debug("Hourly data unavailable for %s meter", self.utility)
        return data

    async def async_get_hourly_data(self, *, account_number, meter_number, target_date, require_meter_id=False):
        """Fetch one local day's actual hourly readings, including DST days."""
        start = datetime.combine(target_date.date(), time.min, tzinfo=target_date.tzinfo)
        end = datetime.combine(target_date.date(), time.max, tzinfo=target_date.tzinfo)
        path = f"{self.utility}/usage/{quote(str(account_number), safe='')}/{quote(str(meter_number), safe='')}"
        payload = await self.request(
            "GET",
            path,
            params={
                "start": int(start.timestamp() * 1000),
                "end": int(end.timestamp() * 1000),
                "zoom": "day",
                "page": "null",
                "weather": "1",
            },
        )
        data = payload.get("data")
        if require_meter_id and (not isinstance(data, dict) or str(data.get("deviceId")) != str(meter_number)):
            raise SensusAnalyticsApiClientError("Hourly data did not confirm the requested meter")
        return self.parse_hourly(payload)

    def parse_hourly(self, payload):
        """Water includes rainfall before temperature; gas/electric do not."""
        if not payload.get("operationSuccess") or not isinstance(payload.get("data"), dict):
            raise SensusAnalyticsApiClientError("Hourly request unsuccessful")
        rows = payload["data"].get("usage", [])
        if not isinstance(rows, list):
            raise SensusAnalyticsApiClientError("Invalid hourly usage")
        if not rows:
            return []
        units = rows[0]
        temp_index = 3 if self.utility == "water" else 2
        if not isinstance(units, list) or len(units) < temp_index:
            raise SensusAnalyticsApiClientError("Missing hourly units")
        result = []
        for row in rows[1:]:
            if not isinstance(row, list) or len(row) <= temp_index:
                continue
            result.append(
                {
                    "timestamp": row[0],
                    "usage": row[1],
                    "usage_unit": units[0],
                    "temp": row[temp_index],
                    "temp_unit": units[temp_index - 1],
                    "rain": row[2] if self.utility == "water" else None,
                    "rain_unit": units[1] if self.utility == "water" else None,
                }
            )
        return result

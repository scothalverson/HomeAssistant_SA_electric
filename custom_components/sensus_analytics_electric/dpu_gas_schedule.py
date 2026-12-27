"""Refresh the residential gas tariff from the county's published schedule."""

import asyncio
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import urljoin, urlsplit

import aiohttp
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.json import save_json
from homeassistant.helpers.recorder import get_instance
from homeassistant.util.json import load_json
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .const import DOMAIN
from .dpu import RATE_FILE, ZONE, DpuTariffs

RATES_PAGE = "https://www.losalamosnm.gov/Services/Public-Utilities/Rates-and-Fees"
COUNTY_HOST = "www.losalamosnm.gov"
MONTHS = "January February March April May June July August September October November December".split()
MONEY = r"-?\s*\$\s*-?\d+\.\d{2}"
RESIDENTIAL_ROW = re.compile(
    rf"^\s*({'|'.join(MONTHS)})\s+(\d{{4}})\s+7A\s*&\s*7E\s+(\d+\.\d+)"
    rf"\s+({MONEY})\s+({MONEY})\s+({MONEY})\s+({MONEY})(?:\s|$)"
)


class ScheduleLink(HTMLParser):
    """Find the county's PDF link even as the website changes its revision URL."""

    url = None

    def handle_starttag(self, tag, attrs):
        if tag != "a" or self.url is not None:
            return
        values = dict(attrs)
        url = urljoin(RATES_PAGE, values.get("href") or "")
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != COUNTY_HOST:
            return
        if parts.path.endswith("/dpu-cost-of-gas-sched.pdf") or (
            parts.path.endswith(".pdf") and values.get("title") == "DPU's Monthly Cost of Gas Schedule"
        ):
            self.url = url


def effective_date(day):
    """Return the opening date of the gas price window containing this day."""
    if day.day < 8:
        day = day.replace(day=1) - timedelta(days=1)
    return day.replace(day=8)


def next_rate_date(day):
    """Advance from one monthly rate window to the next."""
    return (day.replace(day=28) + timedelta(days=4)).replace(day=8)


def parse_residential_rates(pages, required):
    """Extract requested 7A rates and verify the sum of the published charges."""
    rates = {}
    for page in pages:
        for line in page.splitlines():
            if not (match := RESIDENTIAL_ROW.match(line)):
                continue
            month, year, heat, *charges = match.groups()
            start = date(int(year), MONTHS.index(month) + 1, 8)
            if start not in required:
                continue
            fixed, variable, adjustment, total = [Decimal("".join(value.replace("$", "").split())) for value in charges]
            if (
                fixed + variable + adjustment != total
                or total <= 0
                or not Decimal("0.8") <= Decimal(heat) <= Decimal("1.3")
            ):
                raise ValueError(f"DPU published inconsistent charges or heat content for {start}")
            rate = {"start": start.isoformat(), "price": float(total), "heat_content": float(heat)}
            if start in rates and rates[start] != rate:
                raise ValueError(f"DPU published conflicting residential gas rates for {start}")
            rates[start] = rate
        if rates.keys() >= required:
            break
    if missing := required - rates.keys():
        raise ValueError(f"DPU has no verified residential gas rate for {min(missing)}")
    return rates


def merge_rates(gas, published, effective):
    """Extend coverage only when the entire gap has a published rate."""
    end = date.fromisoformat(gas["rates_end"])
    if end.day != 8:
        raise ValueError("DPU gas coverage must end on the 8th")
    while end <= effective:
        if end not in published:
            raise ValueError(f"DPU gas schedule has a gap at {end}")
        end = next_rate_date(end)
    existing = {date.fromisoformat(row["start"]): row for row in gas["rates"]}
    for day, row in sorted(published.items()):
        # Preserve local charges when a county price is refreshed or extended.
        previous = max((d for d in existing if d <= day), default=None)
        existing[day] = {**existing.get(previous, {}), **row}
    return {**gas, "rates": [existing[day] for day in sorted(existing)], "rates_end": end.isoformat()}


async def async_download_schedule(hass):
    """Read the currently linked county PDF over HTTPS."""
    session = async_get_clientsession(hass)
    timeout = aiohttp.ClientTimeout(total=20)
    async with session.get(RATES_PAGE, timeout=timeout, allow_redirects=False) as response:
        if response.status != 200:
            raise ValueError(f"County rates page returned HTTP {response.status}")
        parser = ScheduleLink()
        parser.feed(await response.text())
    if parser.url is None:
        raise ValueError("The county rates page did not link the gas schedule")
    async with session.get(parser.url, timeout=timeout, allow_redirects=False) as response:
        if response.status != 200:
            raise ValueError(f"County gas schedule returned HTTP {response.status}")
        document = await response.read()
    if not document.startswith(b"%PDF-"):
        raise ValueError("The county gas schedule was not a PDF")
    return document


def read_pdf_rates(document, required):
    """Parse the PDF off the Home Assistant event loop."""
    pages = PdfReader(BytesIO(document)).pages
    return parse_residential_rates((page.extract_text(extraction_mode="layout") for page in pages), required)


def profile_lock(hass):
    """Serialize rate editor and county schedule writes."""
    return hass.data.setdefault(f"{DOMAIN}_profile_lock", asyncio.Lock())


async def async_refresh_gas_schedule(hass, importers, force):
    async with profile_lock(hass):
        return await _refresh_schedule(hass, importers, force)


async def _refresh_schedule(hass, importers, force):
    """Keep the local profile and recorded gas costs current."""
    path = hass.config.path(RATE_FILE)
    today = datetime.now(ZONE).date()
    effective = effective_date(today)
    try:
        profile = await hass.async_add_executor_job(load_json, path)
        tariffs = DpuTariffs(profile)
        if tariffs.gas.get("updates") == "manual" and not force:
            return {"checked_published": False, "updated": False, "manual": True}
        configured = {date.fromisoformat(row["start"]): row for row in tariffs.gas["rates"]}
        checked = force or effective not in configured or tariffs.gas_end <= effective
        # Try the next window early without changing the current month's configured price.
        preview = not checked and 0 < (tariffs.gas_end - today).days <= 3
        if checked or preview:
            required = {tariffs.gas_end} if preview else {effective}
            overdue = tariffs.gas_end
            while overdue <= effective:
                required.add(overdue)
                overdue = next_rate_date(overdue)
            document = await async_download_schedule(hass)
            published = await hass.async_add_executor_job(read_pdf_rates, document, required)
            # Read again after the network request so a local profile edit is preserved.
            profile = await hass.async_add_executor_job(load_json, path)
            new_gas = merge_rates(profile["gas"], published, tariffs.gas_end if preview else effective)
            updated = new_gas != profile["gas"]
            profile["gas"] = new_gas
            tariffs = DpuTariffs(profile)
            if updated:
                await hass.async_add_executor_job(partial(save_json, path, profile, atomic_writes=True))
            rate = configured[effective] if preview else published[effective]
        else:
            updated = False
            rate = configured[effective]
    except (aiohttp.ClientError, TimeoutError, PyPdfError, HomeAssistantError, KeyError, TypeError, ValueError) as err:
        raise ServiceValidationError(f"Could not update the Los Alamos DPU gas schedule: {err}") from err

    for importer in importers:
        async with importer.lock:
            costs = importer.costs
            if tariffs.gas_rates != costs.tariffs.gas_rates or tariffs.gas_end != costs.tariffs.gas_end:
                costs.tariffs = tariffs
                # Force the next normal import to retry pricing if a recorder write fails.
                costs.day = None
                await costs.async_refresh(get_instance(hass), True)
    return {
        **rate,
        "rates_end": tariffs.gas_end.isoformat(),
        "checked_published": checked or preview,
        "updated": updated,
    }

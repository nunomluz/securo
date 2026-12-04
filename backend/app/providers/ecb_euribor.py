import csv
import io
from datetime import date
from decimal import Decimal, InvalidOperation

import httpx

BASE_URL = "https://data-api.ecb.europa.eu/service/data/"

# Securo's index code -> the tenor in the ECB series key.
_SERIES_TENOR = {
    "EURIBOR_1M": "1M",
    "EURIBOR_3M": "3M",
    "EURIBOR_6M": "6M",
    "EURIBOR_12M": "1Y",
}


class EcbEuriborProvider:
    """Monthly Euribor averages from the ECB Data Portal (public, no key)."""

    async def fetch_monthly(self, index_code: str, start: date) -> dict[date, Decimal]:
        """Return {first day of month: percent} for the months from ``start``."""
        tenor = _SERIES_TENOR.get(index_code)
        if tenor is None:
            raise ValueError(f"{index_code} is not an ECB Euribor index")
        url = f"{BASE_URL}FM/M.U2.EUR.RT.MM.EURIBOR{tenor}D_.HSTA"
        params = {"format": "csvdata", "startPeriod": f"{start.year:04d}-{start.month:02d}"}
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(url, params=params)
                resp.raise_for_status()
                text = resp.text
        except httpx.HTTPError:
            raise ValueError("Euribor provider request failed") from None

        rates: dict[date, Decimal] = {}
        for row in csv.DictReader(io.StringIO(text)):
            try:
                year, month = row["TIME_PERIOD"].split("-")
                value = Decimal(row["OBS_VALUE"])
                if not value.is_finite():
                    continue  # "NaN" parses as a Decimal but is not a rate
                rates[date(int(year), int(month), 1)] = value
            except (KeyError, ValueError, InvalidOperation, AttributeError, TypeError):
                continue  # a gap, a short row or a row in another shape is not a rate
        return rates

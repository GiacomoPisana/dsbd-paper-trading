"""Adapter for the external source of prices: Twelve Data, /time_series with daily bars.

The rest of the service sees only Series, Bar and the four SourceError kinds: replacing the source
means replacing this module.

One call costs one credit whatever its size, so a call asks for as many days as it needs at once.
A failed call is not retried here: each attempt would spend a credit, and the collection loop
already comes back to a symbol that is behind on its next pass.
"""

import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

import httpx

log = logging.getLogger(__name__)

MAX_OUTPUTSIZE = 5000  # the most bars Twelve Data returns in one call


@dataclass(frozen=True)
class Bar:
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int


@dataclass(frozen=True)
class Series:
    symbol: str
    exchange: str | None
    currency: str | None
    bars: list[Bar]  # oldest first


class SourceError(Exception):
    pass


class SymbolNotFound(SourceError):
    """The source does not know the symbol: no point in asking again."""


class RateLimited(SourceError):
    """The source refused the call for exceeding the credits of the plan (429)."""


class SourceUnavailable(SourceError):
    """No usable answer: refused connection, timeout, 5xx, malformed body. Worth trying later."""


class SourceRejected(SourceError):
    """The source refused our request (invalid key, plan limits, bad parameters): a configuration problem."""


class TwelveDataClient:
    def __init__(self, api_key: str, base_url: str, *, timeout: float = 10.0, transport: httpx.BaseTransport | None = None):
        self.configured = bool(api_key.strip())
        # The key travels in a header, never in the URL: URLs end up in logs and proxies.
        self._client = httpx.Client(
            base_url=base_url,
            timeout=timeout,
            headers={"Authorization": f"apikey {api_key.strip()}"} if self.configured else {},
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def daily_bars(self, symbol: str, *, days: int) -> Series:
        """The last `days` daily bars of `symbol`, oldest first (one credit)."""
        if not self.configured:
            raise SourceRejected("no Twelve Data API key configured")
        params = {
            "symbol": symbol,
            "interval": "1day",
            "outputsize": max(1, min(days, MAX_OUTPUTSIZE)),
            "order": "asc",
            "timezone": "Exchange",  # dates in the time zone of the exchange, as its sessions are
        }
        try:
            response = self._client.get("/time_series", params=params)
            body = response.json()
        except httpx.TransportError as exc:
            raise SourceUnavailable(f"{type(exc).__name__} calling Twelve Data") from exc
        except ValueError as exc:
            raise SourceUnavailable(f"malformed reply from Twelve Data (HTTP {response.status_code})") from exc

        # Errors come as {"status": "error", "code": ..., "message": ...}, usually with the same HTTP status.
        if not isinstance(body, dict):
            raise SourceUnavailable("malformed reply from Twelve Data")
        code = body.get("code", response.status_code) if body.get("status") == "error" else response.status_code
        if code != 200:
            raise _error_for(code, str(body.get("message", "")), symbol)
        return _parse(symbol, body)


def _error_for(code: int, message: str, symbol: str) -> SourceError:
    if code == 429:
        return RateLimited(message or "too many requests")
    if code == 404 or (code == 400 and "symbol" in message.lower()):
        return SymbolNotFound(f"unknown symbol {symbol}")
    if code >= 500:
        return SourceUnavailable(f"Twelve Data answered {code}")
    log.error("Twelve Data rejected the request", extra={"code": code, "source_message": message[:200]})
    return SourceRejected(f"Twelve Data answered {code}")


def _parse(symbol: str, body: dict) -> Series:
    meta = body.get("meta") or {}
    bars = []
    try:
        for value in body.get("values") or []:
            bars.append(
                Bar(
                    trade_date=date.fromisoformat(value["datetime"][:10]),
                    open=Decimal(value["open"]),
                    high=Decimal(value["high"]),
                    low=Decimal(value["low"]),
                    close=Decimal(value["close"]),
                    volume=int(Decimal(value.get("volume") or "0")),
                )
            )
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise SourceUnavailable("malformed bar in the reply from Twelve Data") from exc
    bars.sort(key=lambda bar: bar.trade_date)
    return Series(symbol=symbol, exchange=meta.get("exchange"), currency=meta.get("currency"), bars=bars)

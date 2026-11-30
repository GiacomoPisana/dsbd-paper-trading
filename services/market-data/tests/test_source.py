from datetime import date
from decimal import Decimal

import httpx
import pytest

from app.source import RateLimited, SourceRejected, SourceUnavailable, SymbolNotFound, TwelveDataClient

SERIES = {
    "meta": {"symbol": "AAPL", "exchange": "NASDAQ", "currency": "USD"},
    "values": [
        {"datetime": "2026-11-27", "open": "358.20999", "high": "359.5", "low": "355.64001", "close": "358.54001", "volume": "22683900"},
        {"datetime": "2026-11-25", "open": "353.48001", "high": "356.75", "low": "345.13", "close": "355.57999", "volume": "54285300"},
    ],
    "status": "ok",
}


def client_answering(status: int, body, seen: list | None = None) -> TwelveDataClient:
    def handler(request: httpx.Request):
        if seen is not None:
            seen.append(request)
        if isinstance(body, Exception):
            raise body
        return httpx.Response(status, json=body) if not isinstance(body, str) else httpx.Response(status, text=body)

    return TwelveDataClient("secret-key", "https://source.test", transport=httpx.MockTransport(handler))


def test_parses_bars_oldest_first_with_exact_decimals():
    series = client_answering(200, SERIES).daily_bars("AAPL", days=30)
    assert series.exchange == "NASDAQ" and series.currency == "USD"
    assert [bar.trade_date for bar in series.bars] == [date(2026, 11, 25), date(2026, 11, 27)]
    assert series.bars[1].close == Decimal("358.54001") and series.bars[1].volume == 22683900


def test_the_key_travels_in_a_header_not_in_the_url():
    seen = []
    client_answering(200, SERIES, seen).daily_bars("AAPL", days=30)
    assert seen[0].headers["Authorization"] == "apikey secret-key"
    assert "secret-key" not in str(seen[0].url)
    assert seen[0].url.params["interval"] == "1day" and seen[0].url.params["outputsize"] == "30"


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (429, {"status": "error", "code": 429, "message": "You have run out of API credits"}, RateLimited),
        (200, {"status": "error", "code": 429, "message": "too many"}, RateLimited),  # error inside a 200
        (400, {"status": "error", "code": 400, "message": "**symbol** not found: ZZZZ"}, SymbolNotFound),
        (404, {"status": "error", "code": 404, "message": "not found"}, SymbolNotFound),
        (401, {"status": "error", "code": 401, "message": "invalid api key"}, SourceRejected),
        (503, {"status": "error", "code": 503, "message": "maintenance"}, SourceUnavailable),
        (502, "<html>bad gateway</html>", SourceUnavailable),
        (200, {"values": [{"datetime": "2026-11-27", "open": "x"}]}, SourceUnavailable),
    ],
)
def test_errors_are_classified(status, body, error):
    with pytest.raises(error):
        client_answering(status, body).daily_bars("ZZZZ", days=30)


def test_transport_errors_mean_unavailable():
    with pytest.raises(SourceUnavailable):
        client_answering(0, httpx.ConnectTimeout("timed out")).daily_bars("AAPL", days=30)


def test_without_a_key_the_source_is_not_called():
    seen = []
    client = TwelveDataClient("  ", "https://source.test", transport=httpx.MockTransport(lambda r: seen.append(r)))
    assert not client.configured
    with pytest.raises(SourceRejected, match="no Twelve Data API key"):
        client.daily_bars("AAPL", days=30)
    assert seen == []

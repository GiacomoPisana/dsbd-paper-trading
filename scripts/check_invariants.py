#!/usr/bin/env python3
"""Checks the three invariants of the platform on the running stack, under concurrent and repeated requests.

For a few new users it opens a portfolio, then sends bursts of orders at the same time: more buys
than the cash allows, more sells than the shares held, and every order several times with the
same Idempotency-Key (a client retrying). Then it checks, crossing what orders and portfolio say:

  1. non-negative balances    cash >= 0 and every position >= 0
  2. one application per order every repeat got the same order; portfolio applied exactly the
                               orders that orders reports EXECUTED; late repeats change nothing
  3. conservation of cash      cash = initial capital - executed buys + executed sells, with the
                               amounts taken from orders, and positions = bought - sold

Only the standard library: runs with any Python 3.11+.

    ./scripts/check_invariants.py                          # a symbol with a price, AAPL by default
    ./scripts/check_invariants.py --symbol MSFT --users 5
    ./scripts/check_invariants.py --seed-price             # no Twelve Data key: a test symbol
                                                           # with a price written in market-data
"""

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

SEED_SYMBOL = "E2E-TEST"
PASSWORD = "invariants-check-password"


class Api:
    def __init__(self, base: str, timeout: float = 60):
        self.base = base
        self.timeout = timeout

    def call(self, method: str, path: str, body=None, token=None, headers=None) -> tuple[int, dict, dict]:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, json.loads(response.read() or b"null"), dict(response.headers)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, json.loads(raw) if raw else None, dict(exc.headers)


class Check:
    def __init__(self):
        self.results: list[tuple[bool, str]] = []

    def __call__(self, ok: bool, what: str) -> None:
        self.results.append((bool(ok), what))
        print(f"  {'✓' if ok else '✗'} {what}")

    @property
    def passed(self) -> bool:
        return all(ok for ok, _ in self.results)


def last_closed_session(now: datetime | None = None) -> date:
    """The last NYSE session already collectable: the same rule as market-data (after 16:30 in New
    York, Monday to Friday; holidays are not known here, and do not matter for a test price)."""
    local = (now or datetime.now(UTC)).astimezone(ZoneInfo("America/New_York"))
    day = local.date()
    if local.weekday() >= 5 or local.time() < dtime(16, 30):
        day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def seed_price(symbol: str) -> None:
    """Write a test symbol with the close of the last session in market-data's database.

    For a stack without a Twelve Data key (the CI): with a key, use a real symbol instead. A test
    symbol that someone puts in a watchlist would be asked to the source, which does not know it.
    The data is coherent with what the collection would write: a bar of the last closed session,
    the symbol checked through it, so that its price is not stale.
    """
    session = last_closed_session().isoformat()
    sql = (f"INSERT INTO symbols (symbol, status, checked_through) VALUES ('{symbol}', 'ACTIVE', '{session}') "
           f"ON CONFLICT (symbol) DO UPDATE SET status = 'ACTIVE', checked_through = EXCLUDED.checked_through, "
           f"last_error = NULL; "
           f"DELETE FROM prices WHERE symbol = '{symbol}' AND trade_date > '{session}'; "
           f"INSERT INTO prices (symbol, trade_date, open, high, low, close, volume) "
           f"VALUES ('{symbol}', '{session}', 186, 188, 185, 187.254999, 1000) ON CONFLICT DO NOTHING;")
    subprocess.run(["docker", "compose", "exec", "-T", "market-data-db", "psql", "-q", "-U", "market_data",
                    "-d", "market_data", "-c", sql], check=True, cwd=Path(__file__).resolve().parents[1])


def new_user(users: Api, portfolio: Api) -> tuple[str, str]:
    email = f"invariants-{uuid.uuid4().hex[:10]}@example.com"
    status, body, _ = users.call("POST", "/v1/users", {"email": email, "password": PASSWORD},
                                 headers={"Idempotency-Key": str(uuid.uuid4())})
    assert status == 201, f"registration failed: {status} {body}"
    status, body, _ = users.call("POST", "/v1/auth/login", {"email": email, "password": PASSWORD})
    assert status == 200, f"login failed: {status} {body}"
    token = body["access_token"]
    status, body, _ = portfolio.call("POST", "/v1/portfolios", token=token)
    assert status == 201, f"portfolio not opened: {status} {body}"
    return email, token


def burst(orders: Api, token: str, plan: list[tuple[str, dict]], repeats: int) -> dict[str, list]:
    """Send every order of the plan `repeats` times, all at the same time, mixed together."""
    sends = [(key, body) for key, body in plan for _ in range(repeats)]
    with ThreadPoolExecutor(max_workers=min(32, len(sends))) as pool:
        replies = list(pool.map(
            lambda send: (send[0], orders.call("POST", "/v1/orders", send[1], token, {"Idempotency-Key": send[0]})),
            sends,
        ))
    by_key = defaultdict(list)
    for key, (status, body, _) in replies:
        by_key[key].append((status, body))
    return by_key


def wait_completed(orders: Api, token: str, deadline: float = 120) -> list[dict]:
    """The orders of the user, once none is PENDING (a pending one is completed by the worker)."""
    started = time.monotonic()
    while True:
        status, listed, _ = orders.call("GET", "/v1/orders?limit=200", token=token)
        assert status == 200, f"cannot list orders: {status}"
        if not any(o["status"] == "PENDING" for o in listed) or time.monotonic() - started > deadline:
            return listed
        time.sleep(2)


def check_user(n: int, args, api: dict[str, Api], price: Decimal, check: Check) -> None:
    email, token = new_user(api["users"], api["portfolio"])
    print(f"\nuser {n}: {email}")
    capital = Decimal(api["portfolio"].call("GET", "/v1/portfolios/me", token=token)[1]["initial_capital"])

    # Buys: each about 15% of the capital, so that only some of them fit in the cash.
    buy_qty = max(1, int(capital * Decimal("0.15") / price))
    buys = [(f"buy-{n}-{i}-{uuid.uuid4().hex[:6]}", {"symbol": args.symbol, "side": "BUY", "quantity": buy_qty})
            for i in range(args.orders)]
    replies = burst(api["orders"], token, buys, args.repeats)
    held = sum(1 for o in wait_completed(api["orders"], token) if o["status"] == "EXECUTED") * buy_qty

    # Sells: each a fifth of the shares held, 6 of them: one more than the shares allow, and some
    # shares left at the end, so that cash and position do not just return to where they started.
    sell_qty = max(1, held // 5)
    sells = [(f"sell-{n}-{i}-{uuid.uuid4().hex[:6]}", {"symbol": args.symbol, "side": "SELL", "quantity": sell_qty})
             for i in range(6)]
    replies |= burst(api["orders"], token, sells, args.repeats)

    listed = wait_completed(api["orders"], token)
    _, mine, _ = api["portfolio"].call("GET", "/v1/portfolios/me", token=token)
    _, audit, _ = api["portfolio"].call("GET", "/v1/portfolios/me/audit", token=token)

    statuses = Counter(status for answers in replies.values() for status, _ in answers)
    outcomes = Counter(o["status"] + (f"/{o['reject_reason']}" if o["reject_reason"] else "") for o in listed)
    print(f"  {len(buys)} buys of {buy_qty} and {len(sells)} sells of {sell_qty}, each sent {args.repeats} times "
          f"at once: HTTP {dict(sorted(statuses.items()))}")
    print(f"  outcomes: {dict(sorted(outcomes.items()))}")

    # --- invariant 1 ------------------------------------------------------------------------------
    cash = Decimal(mine["cash"])
    check(cash >= 0, f"inv. 1  cash is not negative ({cash})")
    check(all(p["quantity"] >= 0 for p in mine["positions"]), f"inv. 1  no position is negative {mine['positions']}")
    check(not [s for s in statuses if s >= 500], "no request failed with a server error")
    check(not any(o["status"] == "PENDING" for o in listed), "every order is completed (none left PENDING)")

    # --- invariant 2 ------------------------------------------------------------------------------
    same_order = all(len({body["id"] for status, body in answers if status in (200, 201, 202)}) == 1
                     for answers in replies.values())
    check(same_order, "inv. 2  all the repeats of an order got the same order")
    check(len(listed) == len(buys) + len(sells),
          f"inv. 2  one order per Idempotency-Key ({len(listed)} orders for {len(buys) + len(sells)} keys)")
    executed = [o for o in listed if o["status"] == "EXECUTED"]
    check(audit["orders_applied"] == len(executed),
          f"inv. 2  portfolio applied exactly the executed orders ({audit['orders_applied']} = {len(executed)})")

    # A client retrying long after: nothing must change.
    before = mine["cash"]
    late = burst(api["orders"], token, buys[:3] + sells[:3], 1)
    after = api["portfolio"].call("GET", "/v1/portfolios/me", token=token)[1]["cash"]
    check(all(answers[0][0] == 200 and answers[0][1]["id"] == replies[key][0][1]["id"] for key, answers in late.items())
          and before == after, "inv. 2  late repeats return the same orders and leave the cash unchanged")

    # --- invariant 3 ------------------------------------------------------------------------------
    bought = sum((Decimal(o["amount"]) for o in executed if o["side"] == "BUY"), Decimal(0))
    sold = sum((Decimal(o["amount"]) for o in executed if o["side"] == "SELL"), Decimal(0))
    check(cash == capital - bought + sold,
          f"inv. 3  cash = {capital} - {bought} + {sold} (from the orders service)")
    check(audit["consistent"], "inv. 3  portfolio's own audit agrees")
    shares = sum(o["quantity"] if o["side"] == "BUY" else -o["quantity"] for o in executed)
    position = next((p["quantity"] for p in mine["positions"] if p["symbol"] == args.symbol), 0)
    check(position == shares, f"inv. 3  position = bought - sold shares ({position} = {shares})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--symbol", default="AAPL", help="a symbol with a price in market-data")
    parser.add_argument("--seed-price", action="store_true", help=f"write a test price for {SEED_SYMBOL} and use it")
    parser.add_argument("--users", type=int, default=3, help="users, checked one after the other")
    parser.add_argument("--orders", type=int, default=10, help="buy orders per user, sent together")
    parser.add_argument("--repeats", type=int, default=3, help="times each order is sent, at the same time")
    parser.add_argument("--host", default="http://127.0.0.1")
    args = parser.parse_args()

    api = {name: Api(f"{args.host}:{port}") for name, port in
           (("users", 8001), ("market-data", 8002), ("portfolio", 8003), ("orders", 8004))}
    if args.seed_price:
        args.symbol = SEED_SYMBOL
        seed_price(args.symbol)

    _, token = new_user(api["users"], api["portfolio"])
    status, quote, _ = api["market-data"].call("GET", f"/v1/prices/{args.symbol}/latest", token=token)
    if status != 200:
        print(f"no price for {args.symbol} ({status}): follow it in a watchlist first, or use --seed-price")
        return 2
    price = Decimal(quote["close"])
    print(f"symbol {args.symbol}: last close {price} of {quote['trade_date']}")

    check = Check()
    for n in range(1, args.users + 1):
        check_user(n, args, api, price, check)

    failed = [what for ok, what in check.results if not ok]
    print(f"\n{len(check.results) - len(failed)}/{len(check.results)} checks passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())

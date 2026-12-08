#!/usr/bin/env python3
"""Builds paper-trading.postman_collection.json: the requests are written here once, as code.

    python3 postman/build_collection.py

Each request carries its tests (pm.test), and saves what the next ones need (tokens, ids, keys)
in collection variables: the collection runs from top to bottom with Postman's Runner, or with
    npx newman run postman/paper-trading.postman_collection.json
"""

import json
from pathlib import Path

OUT = Path(__file__).with_name("paper-trading.postman_collection.json")

VARIABLES = {
    "users_url": "http://127.0.0.1:8001",
    "market_data_url": "http://127.0.0.1:8002",
    "portfolio_url": "http://127.0.0.1:8003",
    "orders_url": "http://127.0.0.1:8004",
    # A symbol with a price: with a Twelve Data key any real one, followed in folder 2. Without a
    # key, E2E-TEST, written by `scripts/check_invariants.py --seed-price`.
    "symbol": "AAPL",
    # For the service token request: the content of secrets/orders_client_secret (never committed).
    "orders_client_secret": "",
    "password": "postman-password-123",
}


def test(*lines: str) -> dict:
    return {"listen": "test", "script": {"type": "text/javascript", "exec": list(lines)}}


def pre(*lines: str) -> dict:
    return {"listen": "prerequest", "script": {"type": "text/javascript", "exec": list(lines)}}


SKIP_WITHOUT_SECRET = pre(
    'if (!pm.collectionVariables.get("orders_client_secret")) {',
    '    console.log("skipped: set the collection variable orders_client_secret");',
    '    pm.execution.skipRequest();  // not sent at all, instead of failing with a confusing 401',
    '}')


def request(name, method, url, *, body=None, headers=None, auth="bearer", token="token", events=(), description=""):
    req = {"method": method, "header": [], "url": url, "description": description}
    if body is not None:
        req["header"].append({"key": "Content-Type", "value": "application/json"})
        req["body"] = {"mode": "raw", "raw": json.dumps(body, indent=2), "options": {"raw": {"language": "json"}}}
    for key, value in (headers or {}).items():
        req["header"].append({"key": key, "value": value})
    if auth == "bearer":
        req["auth"] = {"type": "bearer", "bearer": [{"key": "token", "value": "{{" + token + "}}", "type": "string"}]}
    elif auth == "none":
        req["auth"] = {"type": "noauth"}
    elif auth == "basic":
        req["auth"] = {"type": "basic", "basic": [
            {"key": "username", "value": "orders", "type": "string"},
            {"key": "password", "value": "{{orders_client_secret}}", "type": "string"}]}
    return {"name": name, "request": req, "event": list(events)}


def folder(name, description, *items):
    return {"name": name, "description": description, "item": list(items)}


def status(*codes: int) -> str:
    if len(codes) == 1:
        return f'pm.test("status {codes[0]}", () => pm.response.to.have.status({codes[0]}));'
    return f'pm.test("status {" or ".join(map(str, codes))}", () => pm.expect(pm.response.code).to.be.oneOf({list(codes)}));'


PROBLEM = 'pm.test("problem+json", () => pm.expect(pm.response.headers.get("Content-Type")).to.include("application/problem+json"));'


def order_body(side="BUY", quantity=10, symbol="{{symbol}}"):
    return {"symbol": symbol, "side": side, "quantity": quantity}


def order(name, *, key_var=None, new_key=True, body=None, checks=(), description="", expect=(201,)):
    """An order; new_key creates a fresh Idempotency-Key and saves it in key_var."""
    events = []
    if new_key and key_var:
        events.append(pre(f'pm.collectionVariables.set("{key_var}", pm.variables.replaceIn("{{{{$randomUUID}}}}"));'))
    events.append(test(status(*expect), *checks))
    headers = {"Idempotency-Key": "{{" + key_var + "}}"} if key_var else {}
    return request(name, "POST", "{{orders_url}}/v1/orders", body=body or order_body(), headers=headers,
                   events=events, description=description)


ITEMS = [
    folder(
        "1. users: registrazione e login",
        "Un utente nuovo a ogni esecuzione (email casuale). Il token del login vale 15 minuti.",
        request("Registrazione", "POST", "{{users_url}}/v1/users", auth="none",
                body={"email": "{{email}}", "password": "{{password}}"},
                headers={"Idempotency-Key": "{{registration_key}}"},
                events=[
                    pre('pm.collectionVariables.set("email", "postman-" + Date.now() + "@example.com");',
                        'pm.collectionVariables.set("registration_key", pm.variables.replaceIn("{{$randomUUID}}"));'),
                    test(status(201),
                         'const user = pm.response.json();',
                         'pm.test("account ACTIVE, email normalizzata", () => { pm.expect(user.status).to.eql("ACTIVE"); pm.expect(user.email).to.eql(pm.collectionVariables.get("email")); });',
                         'pm.collectionVariables.set("user_id", user.id);'),
                ]),
        request("Registrazione ripetuta (stessa Idempotency-Key)", "POST", "{{users_url}}/v1/users", auth="none",
                body={"email": "{{email}}", "password": "{{password}}"},
                headers={"Idempotency-Key": "{{registration_key}}"},
                description="Un client che ripete la richiesta dopo un timeout: stesso utente, nessun duplicato.",
                events=[test(status(201),
                             'pm.test("stesso utente", () => pm.expect(pm.response.json().id).to.eql(pm.collectionVariables.get("user_id")));',
                             'pm.test("Idempotent-Replayed", () => pm.expect(pm.response.headers.get("Idempotent-Replayed")).to.eql("true"));')]),
        request("Email già registrata → 409", "POST", "{{users_url}}/v1/users", auth="none",
                body={"email": "{{email}}", "password": "{{password}}"},
                events=[test(status(409), PROBLEM,
                             'pm.test("type email-taken", () => pm.expect(pm.response.json().type).to.eql("email-taken"));')]),
        request("Login con password sbagliata → 401", "POST", "{{users_url}}/v1/auth/login", auth="none",
                body={"email": "{{email}}", "password": "wrong-password-000"},
                events=[test(status(401), PROBLEM)]),
        request("Login", "POST", "{{users_url}}/v1/auth/login", auth="none",
                body={"email": "{{email}}", "password": "{{password}}"},
                events=[test(status(200),
                             'pm.test("token Bearer di 15 minuti", () => { pm.expect(pm.response.json().token_type).to.eql("Bearer"); pm.expect(pm.response.json().expires_in).to.eql(900); });',
                             'pm.collectionVariables.set("token", pm.response.json().access_token);')]),
        request("Il mio profilo", "GET", "{{users_url}}/v1/users/me",
                events=[test(status(200),
                             'pm.test("sono io", () => pm.expect(pm.response.json().id).to.eql(pm.collectionVariables.get("user_id")));',
                             'pm.test("X-Request-ID nella risposta", () => pm.expect(pm.response.headers.get("X-Request-ID")).to.be.a("string"));')]),
        request("Senza token → 401", "GET", "{{users_url}}/v1/users/me", auth="none",
                events=[test(status(401), PROBLEM)]),
    ),
    folder(
        "2. market-data: watchlist e prezzi",
        "Il titolo è la variabile {{symbol}}. Un titolo mai seguito prima viene scaricato dalla fonte "
        "(201, o 202 se la fonte non risponde ora: lo recupera la raccolta).",
        request("Segui il titolo", "PUT", "{{market_data_url}}/v1/watchlist/{{symbol}}",
                events=[test(status(200, 201, 202),
                             'pm.test("in watchlist", () => pm.expect(pm.response.json().symbol).to.eql(pm.collectionVariables.get("symbol").toUpperCase()));')]),
        request("Seguilo di nuovo (PUT idempotente) → 200", "PUT", "{{market_data_url}}/v1/watchlist/{{symbol}}",
                events=[test(status(200, 202))]),
        request("La mia watchlist", "GET", "{{market_data_url}}/v1/watchlist",
                events=[test(status(200),
                             'pm.test("contiene il titolo", () => pm.expect(pm.response.json().map(i => i.symbol)).to.include(pm.collectionVariables.get("symbol").toUpperCase()));')]),
        request("Ultima chiusura", "GET", "{{market_data_url}}/v1/prices/{{symbol}}/latest",
                description="close con la sua data; stale=true se la raccolta è indietro rispetto all'ultima seduta.",
                events=[test(status(200),
                             'const p = pm.response.json();',
                             'pm.test("prezzo come stringa esatta", () => pm.expect(p.close).to.be.a("string"));',
                             'pm.test("data e freschezza", () => { pm.expect(p.trade_date).to.match(/^\\d{4}-\\d{2}-\\d{2}$/); pm.expect(p.stale).to.be.a("boolean"); });',
                             'pm.collectionVariables.set("close", p.close);')]),
        request("Media delle chiusure (5 giorni)", "GET", "{{market_data_url}}/v1/prices/{{symbol}}/average?days=5",
                events=[test(status(200),
                             'pm.test("giorni disponibili ≤ richiesti", () => pm.expect(pm.response.json().days_available).to.be.at.most(5));')]),
        request("Storico (ultime 10 candele)", "GET", "{{market_data_url}}/v1/prices/{{symbol}}?limit=10",
                events=[test(status(200), 'pm.test("candele OHLCV", () => pm.expect(pm.response.json()[0]).to.include.keys("open", "high", "low", "close", "volume"));')]),
        request("Stato della raccolta", "GET", "{{market_data_url}}/v1/collections/status",
                description="Seduta attesa, titoli indietro, crediti della fonte usati (minuto/giorno), ultima raccolta.",
                events=[test(status(200), 'pm.test("crediti contati", () => pm.expect(pm.response.json()).to.have.property("credits_used"));')]),
        request("Titolo senza prezzo → 404", "GET", "{{market_data_url}}/v1/prices/NOPRICE/latest",
                events=[test(status(404), PROBLEM)]),
    ),
    folder(
        "3. portfolio: apertura",
        "Un portafoglio per utente, con 10.000 USD.",
        request("Apri il portafoglio → 201", "POST", "{{portfolio_url}}/v1/portfolios",
                events=[test(status(201),
                             'pm.test("10000 USD di cash", () => { pm.expect(pm.response.json().cash).to.eql("10000.0000"); pm.expect(pm.response.json().currency).to.eql("USD"); });')]),
        request("Aprilo di nuovo (idempotente) → 200", "POST", "{{portfolio_url}}/v1/portfolios",
                events=[test(status(200))]),
        request("Il mio portafoglio", "GET", "{{portfolio_url}}/v1/portfolios/me",
                events=[test(status(200), 'pm.test("nessuna posizione", () => pm.expect(pm.response.json().positions).to.eql([]));')]),
    ),
    folder(
        "4. orders: esecuzione, rifiuti, idempotenza",
        "Ogni ordine porta una Idempotency-Key nuova (UUID); le richieste 'ripetute' riusano quella del primo acquisto.",
        order("Acquisto di 10 → 201 EXECUTED", key_var="buy_key", checks=[
            'const o = pm.response.json();',
            'pm.test("EXECUTED", () => pm.expect(o.status).to.eql("EXECUTED"));',
            'pm.test("prezzo = ultima chiusura arrotondata al centesimo", () => pm.expect(Number(o.price)).to.be.closeTo(Number(pm.collectionVariables.get("close")), 0.005));',
            'pm.test("importo = quantità × prezzo", () => pm.expect(Number(o.amount)).to.be.closeTo(10 * Number(o.price), 0.00001));',
            'pm.test("Location", () => pm.expect(pm.response.headers.get("Location")).to.eql("/v1/orders/" + o.id));',
            'pm.collectionVariables.set("order_id", o.id);',
            'pm.collectionVariables.set("cash_after_buy", o.cash_after);',
        ]),
        order("Stesso acquisto, stessa chiave → 200, stesso ordine", key_var="buy_key", new_key=False,
              expect=(200,), description="Il client ripete dopo un timeout: nessun secondo acquisto (invariante 2).",
              checks=[
                  'pm.test("stesso ordine", () => pm.expect(pm.response.json().id).to.eql(pm.collectionVariables.get("order_id")));',
                  'pm.test("Idempotent-Replayed", () => pm.expect(pm.response.headers.get("Idempotent-Replayed")).to.eql("true"));',
              ]),
        request("Cash invariato dopo la ripetizione", "GET", "{{portfolio_url}}/v1/portfolios/me",
                events=[test(status(200),
                             'pm.test("cash come dopo il primo acquisto", () => pm.expect(pm.response.json().cash).to.eql(pm.collectionVariables.get("cash_after_buy")));',
                             'pm.test("10 azioni", () => pm.expect(pm.response.json().positions[0].quantity).to.eql(10));')]),
        order("Stessa chiave, ordine diverso → 422", key_var="buy_key", new_key=False, body=order_body(quantity=11),
              expect=(422,), checks=[PROBLEM, 'pm.test("idempotency-key-reused", () => pm.expect(pm.response.json().type).to.eql("idempotency-key-reused"));']),
        request("Senza Idempotency-Key → 400", "POST", "{{orders_url}}/v1/orders", body=order_body(),
                events=[test(status(400), PROBLEM)]),
        order("Quantità non intera → 422", key_var="k_invalid", body={"symbol": "{{symbol}}", "side": "BUY", "quantity": 1.5},
              expect=(422,)),
        order("Acquisto oltre il cash → REJECTED", key_var="k_big", body=order_body(quantity=100000), checks=[
            'pm.test("INSUFFICIENT_CASH", () => { pm.expect(pm.response.json().status).to.eql("REJECTED"); pm.expect(pm.response.json().reject_reason).to.eql("INSUFFICIENT_CASH"); });']),
        order("Vendita oltre le azioni → REJECTED", key_var="k_oversell", body=order_body(side="SELL", quantity=11), checks=[
            'pm.test("INSUFFICIENT_SHARES", () => pm.expect(pm.response.json().reject_reason).to.eql("INSUFFICIENT_SHARES"));']),
        order("Titolo senza prezzo → REJECTED", key_var="k_noprice", body=order_body(symbol="NOPRICE", quantity=1), checks=[
            'pm.test("NO_PRICE", () => pm.expect(pm.response.json().reject_reason).to.eql("NO_PRICE"));']),
        order("Vendita di 4 → EXECUTED", key_var="k_sell", body=order_body(side="SELL", quantity=4), checks=[
            'pm.test("EXECUTED, restano 6 azioni", () => { pm.expect(pm.response.json().status).to.eql("EXECUTED"); pm.expect(pm.response.json().position_after).to.eql(6); });']),
        request("Un ordine", "GET", "{{orders_url}}/v1/orders/{{order_id}}",
                events=[test(status(200), 'pm.test("data del prezzo usato", () => pm.expect(pm.response.json().price_date).to.match(/^\\d{4}-/));')]),
        request("I miei ordini", "GET", "{{orders_url}}/v1/orders",
                events=[test(status(200),
                             'const orders = pm.response.json();',
                             'pm.test("5 ordini: 2 eseguiti, 3 rifiutati", () => { pm.expect(orders.length).to.eql(5); pm.expect(orders.filter(o => o.status === "EXECUTED").length).to.eql(2); });',
                             'pm.test("dal più recente", () => pm.expect(orders[0].side).to.eql("SELL"));')]),
        request("Solo i rifiutati", "GET", "{{orders_url}}/v1/orders?status=REJECTED",
                events=[test(status(200), 'pm.test("3 rifiutati", () => pm.expect(pm.response.json().length).to.eql(3));')]),
        request("Audit del portafoglio (invariante 3)", "GET", "{{portfolio_url}}/v1/portfolios/me/audit",
                description="cash = capitale iniziale − acquisti eseguiti + vendite eseguite, ricalcolato da portfolio.",
                events=[test(status(200),
                             'const a = pm.response.json();',
                             'pm.test("consistent", () => pm.expect(a.consistent).to.be.true);',
                             'pm.test("2 ordini applicati", () => pm.expect(a.orders_applied).to.eql(2));')]),
    ),
    folder(
        "5. sicurezza e servizi",
        "Un secondo utente non vede gli ordini del primo; gli endpoint interni vogliono un token di servizio. "
        "Le ultime due richieste partono solo se la variabile orders_client_secret è impostata "
        "(contenuto di secrets/orders_client_secret); altrimenti vengono saltate.",
        request("Secondo utente: registrazione", "POST", "{{users_url}}/v1/users", auth="none",
                body={"email": "{{email2}}", "password": "{{password}}"},
                events=[pre('pm.collectionVariables.set("email2", "postman-other-" + Date.now() + "@example.com");'),
                        test(status(201))]),
        request("Secondo utente: login", "POST", "{{users_url}}/v1/auth/login", auth="none",
                body={"email": "{{email2}}", "password": "{{password}}"},
                events=[test(status(200), 'pm.collectionVariables.set("token2", pm.response.json().access_token);')]),
        request("Ordine di un altro utente → 404", "GET", "{{orders_url}}/v1/orders/{{order_id}}", token="token2",
                events=[test(status(404), PROBLEM)]),
        request("Endpoint interno con token utente → 403", "GET", "{{users_url}}/internal/v1/users/{{user_id}}",
                events=[test(status(403), PROBLEM)]),
        request("Token di servizio di orders (client credentials)", "POST", "{{users_url}}/v1/auth/token", auth="basic",
                description="OAuth 2.0 client credentials: utente 'orders', password = secrets/orders_client_secret.",
                events=[SKIP_WITHOUT_SECRET,
                        test(status(200), 'pm.collectionVariables.set("service_token", pm.response.json().access_token);')]),
        request("Endpoint interno con token di servizio → 200", "GET", "{{users_url}}/internal/v1/users/{{user_id}}",
                token="service_token",
                events=[SKIP_WITHOUT_SECRET,
                        test(status(200), 'pm.test("ACTIVE", () => pm.expect(pm.response.json().status).to.eql("ACTIVE"));')]),
    ),
    folder(
        "6. chiusura del conto",
        "DELETING → portafoglio chiuso → watchlist svuotata → DELETED. Il token resta valido fino alla scadenza, "
        "ma ogni azione sensibile ricontrolla lo stato.",
        request("Chiudi il conto → 200 DELETED", "DELETE", "{{users_url}}/v1/users/me",
                headers={"X-Request-ID": "postman-close-{{user_id}}"},
                description="Cerca questo X-Request-ID nei log di users, portfolio e market-data.",
                events=[test(status(200, 202), 'pm.test("DELETED (o DELETING se un servizio è giù)", () => pm.expect(pm.response.json().status).to.be.oneOf(["DELETED", "DELETING"]));')]),
        request("Portafoglio: CLOSED, conservato", "GET", "{{portfolio_url}}/v1/portfolios/me",
                events=[test(status(200),
                             'pm.test("CLOSED", () => pm.expect(pm.response.json().status).to.eql("CLOSED"));',
                             'pm.test("posizioni conservate", () => pm.expect(pm.response.json().positions[0].quantity).to.eql(6));')]),
        request("Watchlist svuotata", "GET", "{{market_data_url}}/v1/watchlist",
                events=[test(status(200), 'pm.test("vuota", () => pm.expect(pm.response.json()).to.eql([]));')]),
        order("Ordine dopo la chiusura → REJECTED", key_var="k_after_close", body=order_body(quantity=1), checks=[
            'pm.test("PORTFOLIO_CLOSED", () => pm.expect(pm.response.json().reject_reason).to.eql("PORTFOLIO_CLOSED"));']),
        request("Login → 401", "POST", "{{users_url}}/v1/auth/login", auth="none",
                body={"email": "{{email}}", "password": "{{password}}"}, events=[test(status(401))]),
        request("Stessa email di nuovo registrabile → 201", "POST", "{{users_url}}/v1/users", auth="none",
                body={"email": "{{email}}", "password": "{{password}}"},
                events=[test(status(201), 'pm.test("nuovo id", () => pm.expect(pm.response.json().id).to.not.eql(pm.collectionVariables.get("user_id")));')]),
    ),
]

FAILURES = folder(
    "7. guasti (a mano, non nel Runner)",
    "Prove da fare una alla volta, spegnendo un servizio dal terminale. Prima esegui le cartelle 1 e 3 "
    "per avere un utente con il portafoglio aperto.",
    order("Ordine con portfolio spento → 202 PENDING", key_var="k_down", expect=(201, 202),
          description="1) docker compose stop portfolio  2) invia: 202, status PENDING, in ~4 s  "
                      "3) docker compose start portfolio  4) 'Segui l'ordine' finché diventa EXECUTED (lo completa il worker).",
          checks=['pm.collectionVariables.set("pending_id", pm.response.json().id);']),
    request("Segui l'ordine in sospeso", "GET", "{{orders_url}}/v1/orders/{{pending_id}}",
            events=[test(status(200))]),
)

collection = {
    "info": {
        "name": "DSBD Paper Trading",
        "description": "Il percorso di un utente sui quattro servizi, con i test sugli esiti attesi. "
                       "Eseguilo dall'alto in basso (Runner): ogni esecuzione crea un utente nuovo. "
                       "Generata da postman/build_collection.py.",
        "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
    },
    "auth": {"type": "bearer", "bearer": [{"key": "token", "value": "{{token}}", "type": "string"}]},
    "variable": [{"key": key, "value": value} for key, value in VARIABLES.items()],
    "item": ITEMS + [FAILURES],
}

OUT.write_text(json.dumps(collection, indent=2, ensure_ascii=False) + "\n")
print(f"written {OUT}")

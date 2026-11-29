# DSBD Paper Trading

Piattaforma di paper trading a microservizi — Homework 1, Distributed Systems & Big Data, a.a. 2026/2027.

Gli utenti si registrano, seguono un insieme di titoli azionari, aprono un portafoglio con capitale simulato
e inseriscono ordini di acquisto e vendita eseguiti ai prezzi di chiusura reali, raccolti ogni giorno da una fonte esterna.

## Servizi

| Servizio      | Responsabilità                                                        |
|---------------|-----------------------------------------------------------------------|
| `users`       | Registrazione e cancellazione degli utenti                            |
| `market-data` | Watchlist, raccolta giornaliera dei prezzi OHLCV, ultima chiusura     |
| `portfolio`   | Portafogli, cash e posizioni; applica gli ordini eseguiti (gRPC)      |
| `orders`      | Ricezione, esecuzione o rifiuto degli ordini e storico degli esiti    |

## Struttura

```
services/   un microservizio per cartella, ciascuno con il proprio database
proto/      contratti gRPC
docs/       diagrammi di architettura e interazioni
```

## Avvio

Requisiti: Docker con Compose v2, `openssl`.

```bash
# 1. Secret locali (password dei database, chiavi JWT, credenziali dei servizi) in secrets/.
#    Rilanciarlo non cambia i file già esistenti.
TWELVE_DATA_API_KEY=<api key> ./scripts/generate-secrets.sh

# 2. Build e avvio: per ogni servizio parte il database, poi le migrazioni, poi il servizio.
docker compose up -d --build
docker compose ps
```

| Servizio | URL locale |
|----------|------------|
| `users`  | http://127.0.0.1:8001 (documentazione OpenAPI su `/docs`) |

## API

### users

| Metodo e path | Accesso | Descrizione |
|---------------|---------|-------------|
| `POST /v1/users` | pubblico | Registrazione `{email, password}`; header `Idempotency-Key` facoltativo |
| `POST /v1/auth/login` | pubblico | Login `{email, password}` → token JWT (15 minuti) |
| `GET /v1/users/me` | utente | Profilo dell'utente autenticato |
| `DELETE /v1/users/me` | utente | Avvia la chiusura del conto (202) |
| `POST /v1/auth/token` | servizi | Token di servizio (OAuth 2.0 client credentials) |
| `GET /internal/v1/users/{id}` | servizi | Stato di un utente, per gli altri servizi |

Esempio:

```bash
curl -X POST http://127.0.0.1:8001/v1/users -H 'Content-Type: application/json' \
     -H "Idempotency-Key: $(uuidgen)" -d '{"email":"ada@example.org","password":"correct-horse-battery"}'
TOKEN=$(curl -s -X POST http://127.0.0.1:8001/v1/auth/login -H 'Content-Type: application/json' \
     -d '{"email":"ada@example.org","password":"correct-horse-battery"}' | jq -r .access_token)
curl http://127.0.0.1:8001/v1/users/me -H "Authorization: Bearer $TOKEN"
```

Gli errori seguono il formato Problem Details (RFC 9457) e riportano il `request_id`, presente anche
nell'header `X-Request-ID` della risposta e in ogni riga di log del servizio.

## Sviluppo e test

```bash
python3 -m venv .venv
.venv/bin/pip install -e libs/chassis -r services/users/requirements-dev.txt
.venv/bin/python -m pytest libs/chassis/tests
(cd services/users && ../../.venv/bin/python -m pytest)   # PostgreSQL reale via Testcontainers
./scripts/lock.sh   # dopo aver modificato un requirements.in
```

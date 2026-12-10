# DSBD Paper Trading

[![CI](https://github.com/GiacomoPisana/dsbd-paper-trading/actions/workflows/ci.yml/badge.svg)](https://github.com/GiacomoPisana/dsbd-paper-trading/actions/workflows/ci.yml)

Piattaforma di paper trading a microservizi — Homework 1, Distributed Systems & Big Data, a.a. 2026/2027.

Gli utenti si registrano, seguono un insieme di titoli azionari, aprono un portafoglio con capitale simulato
e inseriscono ordini di acquisto e vendita eseguiti ai prezzi di chiusura reali, raccolti ogni giorno da una fonte esterna.

La relazione, con le scelte progettuali e le figure dell'architettura, è in [REPORT.pdf](REPORT.pdf).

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
libs/       chassis: libreria comune ai servizi (log, request id, client resilienti, autenticazione)
scripts/    secret, test, verifica delle invarianti
postman/    collezione Postman e lo script che la genera
```

## Avvio

Requisiti: Docker con Compose v2, `bash` e `openssl` (su Windows: WSL o Git Bash).

> **Attenzione: lancia lo script del passo 1 prima di `docker compose up`.** Senza i file in
> `secrets/`, Compose non si ferma: dà solo un avviso, e Docker crea al loro posto cartelle vuote di
> proprietà di root. I database non trovano la password, i servizi non partono, e lo script poi fallisce
> con *Permission denied*. Se è già successo: `docker compose down`, `sudo rm -rf secrets` (senza
> `sudo` se la cartella è tua), poi riparti dal passo 1.

```bash
# 1. Secret locali (password dei database, chiavi JWT, credenziali dei servizi) in secrets/.
#    Rilanciarlo non cambia i file già esistenti.
TWELVE_DATA_API_KEY=<api key> ./scripts/generate-secrets.sh

# 2. Build e avvio: per ogni servizio parte il database, poi le migrazioni, poi il servizio.
docker compose up -d --build
docker compose ps
```

La chiave di [Twelve Data](https://twelvedata.com/register) (piano Basic, gratuito: 8 chiamate al
minuto, 800 al giorno) serve solo a market-data per raccogliere i prezzi; si trova in
*Dashboard → API keys*. Senza chiave tutto il resto funziona: appena si segue un titolo, l'ultima
raccolta in `GET /v1/collections/status` lo segnala (nota *check the API key*). Per provare gli
ordini senza prezzi reali si può scrivere un prezzo di test con
`python3 scripts/check_invariants.py --seed-price` (titolo `E2E-TEST`). La chiave si può
aggiungere anche dopo: scrivila in `secrets/twelve_data_api_key` e riavvia market-data
(`docker compose up -d --force-recreate market-data`).

Ogni servizio pubblica la propria documentazione OpenAPI su `/docs` (per esempio
http://127.0.0.1:8001/docs).

| Servizio | URL locale |
|----------|------------|
| `users`  | http://127.0.0.1:8001 |
| `market-data` | http://127.0.0.1:8002 |
| `portfolio` | http://127.0.0.1:8003 (REST), 127.0.0.1:50051 (gRPC) |
| `orders` | http://127.0.0.1:8004 |

## API

### users

| Metodo e path | Accesso | Descrizione |
|---------------|---------|-------------|
| `POST /v1/users` | pubblico | Registrazione `{email, password}`; header `Idempotency-Key` facoltativo |
| `POST /v1/auth/login` | pubblico | Login `{email, password}` → token JWT (15 minuti) |
| `GET /v1/users/me` | utente | Profilo dell'utente autenticato |
| `DELETE /v1/users/me` | utente | Chiude il conto: 200 chiuso, 202 chiusura in corso (un servizio non risponde, la completa un worker); ripetibile |
| `POST /v1/auth/token` | servizi | Token di servizio (OAuth 2.0 client credentials) |
| `GET /internal/v1/users/{id}` | servizi | Stato di un utente, per gli altri servizi |

Esempio (servono `uuidgen` e `jq`):

```bash
curl -X POST http://127.0.0.1:8001/v1/users -H 'Content-Type: application/json' \
     -H "Idempotency-Key: $(uuidgen)" -d '{"email":"ada@example.org","password":"correct-horse-battery"}'
TOKEN=$(curl -s -X POST http://127.0.0.1:8001/v1/auth/login -H 'Content-Type: application/json' \
     -d '{"email":"ada@example.org","password":"correct-horse-battery"}' | jq -r .access_token)
curl http://127.0.0.1:8001/v1/users/me -H "Authorization: Bearer $TOKEN"
```

**Chiusura del conto.** Il conto passa subito a `DELETING` (login rifiutato, nessun nuovo
portafoglio o titolo seguito), poi users chiede a portfolio di chiudere il portafoglio e a
market-data di svuotare la watchlist, e infine lo segna `DELETED`: l'email si può registrare di
nuovo. Il portafoglio chiuso resta come registro (cash, posizioni, ordini applicati) e rifiuta i
nuovi ordini con `PORTFOLIO_CLOSED`. Se un servizio non risponde, la chiusura riprende da sola.

### market-data

| Metodo e path | Accesso | Descrizione |
|---------------|---------|-------------|
| `GET /v1/watchlist` | utente | Titoli seguiti, con stato e data dell'ultima chiusura |
| `PUT /v1/watchlist/{symbol}` | utente | Segue un titolo (idempotente): 201 aggiunto, 200 già presente, 202 storico in arrivo, 422 simbolo sconosciuto |
| `DELETE /v1/watchlist/{symbol}` | utente | Smette di seguirlo (204, idempotente) |
| `GET /v1/prices/{symbol}/latest` | autenticato | Ultima chiusura con data; `stale: true` se la raccolta è indietro rispetto alla seduta attesa |
| `GET /v1/prices/{symbol}/average?days=N` | autenticato | Media delle chiusure degli ultimi N giorni di borsa |
| `GET /v1/prices/{symbol}?limit=N` | autenticato | Ultime N candele OHLCV |
| `GET /v1/collections/status` | autenticato | Seduta attesa, titoli indietro, crediti usati, ultima raccolta |
| `POST /internal/v1/collections` | servizi | Esegue subito un passaggio di raccolta (204 se non c'è nulla da raccogliere) |
| `DELETE /internal/v1/watchlists/{user_id}` | servizi | Svuota la watchlist (passo della chiusura del conto) |

Un passaggio di raccolta parte da solo ogni minuto, ma lavora solo se qualche titolo seguito è
indietro rispetto all'ultima seduta chiusa; la seduta di oggi conta come chiusa dalle 16:30 di New
York. Ogni titolo indietro viene portato in pari con una chiamata, recuperando anche i giorni
eventualmente saltati.

### portfolio

| Metodo e path | Accesso | Descrizione |
|---------------|---------|-------------|
| `POST /v1/portfolios` | utente | Apre il proprio portafoglio con il capitale iniziale (10 000 USD): 201 aperto, 200 già aperto |
| `GET /v1/portfolios/me` | utente | Cash e posizioni |
| `GET /v1/portfolios/me/audit` | utente | Verifica l'invariante 3: cash = capitale iniziale − acquisti + vendite |
| `POST /internal/v1/portfolios/{user_id}/close` | servizi | Chiude il portafoglio (passo della chiusura del conto) |
| gRPC `PortfolioService.ApplyOrder` | servizi | Applica un ordine eseguito; idempotente sull'`order_id` ([contratto](proto/papertrading/portfolio/v1/portfolio.proto)) |

Gli esiti di business (applicato, rifiutato per cash o azioni insufficienti) sono risposte normali;
gli status gRPC indicano problemi della chiamata: `INVALID_ARGUMENT`, `FAILED_PRECONDITION`
(`order_id` riusato per un ordine diverso), `UNAUTHENTICATED`, `UNAVAILABLE` (si può ripetere).

### orders

| Metodo e path | Accesso | Descrizione |
|---------------|---------|-------------|
| `POST /v1/orders` + header `Idempotency-Key` | utente | Inserisce un ordine `{symbol, side: BUY\|SELL, quantity}` e lo esegue all'ultima chiusura: 201 eseguito o rifiutato, 202 ancora in corso, 200 richiesta ripetuta (stesso ordine) |
| `GET /v1/orders/{id}` | utente | Un proprio ordine, con stato, prezzo e data del prezzo usati |
| `GET /v1/orders?status=&limit=` | utente | I propri ordini, dal più recente |

`Idempotency-Key` è obbligatoria (es. un UUID nuovo per ogni ordine): ripetere la richiesta con la
stessa chiave restituisce l'ordine già creato e non lo applica una seconda volta; la stessa chiave
con un ordine diverso dà 422. Motivi di rifiuto: `NO_PRICE`, `INSUFFICIENT_CASH`,
`INSUFFICIENT_SHARES`, `PORTFOLIO_NOT_FOUND`, `PORTFOLIO_CLOSED`, `PRICE_UNAVAILABLE`
(market-data irraggiungibile per 15 minuti), `INVALID_ORDER` (portfolio rifiuta la richiesta come
malformata: non dovrebbe mai succedere, ed è registrato come errore). Se portfolio o market-data
non rispondono, l'ordine resta `PENDING` e un worker in background lo completa appena tornano.

Gli errori seguono il formato Problem Details (RFC 9457) e riportano il `request_id`, presente anche
nell'header `X-Request-ID` della risposta e in ogni riga di log del servizio.

## Sviluppo e test

Servono Python 3.12 e Docker (i test avviano PostgreSQL in container, con Testcontainers).

```bash
./scripts/test.sh                    # chassis e tutti i servizi
./scripts/test.sh orders portfolio   # solo alcuni
./scripts/lock.sh                    # dopo aver modificato un requirements*.in (serve uv)
```

Ogni servizio ha il proprio ambiente (`services/<servizio>/.venv`, creato al primo avvio) con le
proprie dipendenze bloccate e verificate con hash: i servizi sono indipendenti e possono usare
versioni diverse della stessa libreria. Il codice gRPC viene generato in `gen/` (non versionato).
La CI su GitHub Actions esegue lo stesso script per ogni servizio, poi costruisce lo stack da zero
e ci verifica le invarianti.

## Collezione Postman

`postman/paper-trading.postman_collection.json` percorre i quattro servizi come farebbe un utente,
con un controllo sull'esito atteso a ogni richiesta: registrazione e login, watchlist e prezzi,
apertura del portafoglio, ordini (eseguiti, rifiutati, ripetuti con la stessa `Idempotency-Key`),
accessi non consentiti, chiusura del conto. Token, id e chiavi passano da una richiesta all'altra
da soli, e ogni esecuzione crea un utente nuovo.

1. In Postman: **Import** (Ctrl+O) e scegli il file.
2. Variabili della collezione: `symbol` è un titolo con un prezzo (AAPL con la chiave Twelve Data;
   senza chiave `E2E-TEST`, dopo `scripts/check_invariants.py --seed-price`); `orders_client_secret`
   (contenuto di `secrets/orders_client_secret`) abilita le due richieste con il token di servizio.
3. **Run collection**, escludendo la cartella 7: le prove di guasto si fanno a mano, spegnendo un
   servizio come descritto nelle richieste.

La collezione è generata da `postman/build_collection.py`: si modifica lo script, non il JSON.

## Verifica delle invarianti

Con lo stack avviato, `scripts/check_invariants.py` (Python 3.11 o successivo, solo libreria
standard; da lanciare nella radice del repository) crea alcuni utenti e
invia insieme raffiche di ordini: più acquisti di quanti il cash ne consenta, più vendite delle
azioni possedute, e ogni ordine più volte con la stessa `Idempotency-Key`. Poi incrocia quello che
dicono orders e portfolio:

1. **saldi non negativi**: cash e posizioni mai sotto zero;
2. **una sola applicazione per ordine**: le ripetizioni ottengono lo stesso ordine, portfolio ha
   applicato esattamente gli ordini che orders dà per eseguiti, una ripetizione tardiva non cambia nulla;
3. **conservazione del cash**: cash = capitale iniziale − acquisti eseguiti + vendite eseguite
   (importi presi da orders), e posizione = azioni comprate − vendute.

```bash
python3 scripts/check_invariants.py --symbol AAPL   # un titolo già seguito, con un prezzo
python3 scripts/check_invariants.py --seed-price    # senza chiave Twelve Data: un titolo di test
```

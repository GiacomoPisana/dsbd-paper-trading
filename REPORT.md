# Relazione — Homework 1, Paper Trading

Giacomo Pisana · Distributed Systems & Big Data, a.a. 2026/2027

La relazione discute le scelte di sistemi distribuiti; avvio, API e test sono nel [README](README.md).

```mermaid
flowchart LR
    client([client: curl / Postman])
    subgraph stack [Docker Compose, rete backend]
        users[users<br/>account, login, token JWT]
        md[market-data<br/>watchlist, raccolta, prezzi]
        pf[portfolio<br/>cash e posizioni]
        orders[orders<br/>ordini e loro esito]
        udb[(PostgreSQL users)]
        mdb[(PostgreSQL market-data)]
        pdb[(PostgreSQL portfolio)]
        odb[(PostgreSQL orders)]
    end
    td[(Twelve Data)]
    client -->|HTTP| users & md & pf & orders
    orders -->|HTTP: ultima chiusura| md
    orders ==>|gRPC: ApplyOrder| pf
    md -->|HTTP: utente attivo?| users
    pf -->|HTTP: utente attivo?| users
    users -->|HTTP: chiusura conto| pf & md
    md -->|HTTPS, 1 volta al giorno| td
    users --- udb
    md --- mdb
    pf --- pdb
    orders --- odb
```
*Figura 1 — Servizi, database e chiamate. Ogni servizio verifica i token da solo, con la chiave pubblica di users.*

## 1. Architettura e scelte progettuali

**Scomposizione.** I quattro servizi proposti separano stati con regole diverse: identità (users),
dati condivisi alimentati dall'esterno (market-data), denaro (portfolio), richieste dei client
(orders). Unire orders e portfolio renderebbe locale l'applicazione di un ordine, togliendo la
chiamata remota su cui si misurano le invarianti.

**Un database per servizio.** Python 3.12, FastAPI, SQLAlchemy; un PostgreSQL in container per
servizio. Un'unica istanza con un database o uno schema per servizio costerebbe meno memoria, ma
condividerebbe un punto di guasto e il limite di connessioni. Le migrazioni (Alembic) girano in un
container *one-shot* prima del servizio, non in ogni replica.

**Servizi senza stato.** Nessun dato vive nella memoria di un processo, quindi ogni servizio si può
replicare; tra repliche decide PostgreSQL (vincoli unici, lock di riga, lease, il suo orologio).
Solo il circuit breaker è per replica: ognuna scopre da sola che una dipendenza è giù.

**Autenticazione.** users firma JWT RS256 (15 minuti); gli altri servizi li verificano con la chiave
pubblica, senza chiamare users a ogni richiesta. Tra servizi, token di servizio (OAuth 2.0 *client
credentials*). Un token non si revoca prima della scadenza: per questo dura poco, e le azioni
sensibili ricontrollano lo stato dell'account.

**gRPC per orders → portfolio**: importi in `google.type.Money`, mai in virgola mobile; gli esiti di
business sono risposte, gli status code solo problemi della chiamata (sezione 2).

**Igiene.** Una libreria comune (*chassis*): log JSON con `request_id`, propagato in HTTP e nei
metadata gRPC e salvato negli ordini, così anche un retry del worker minuti dopo porta l'id della
richiesta originale; errori RFC 9457; `/health` e `/ready`. Segreti come file di Compose (non
variabili d'ambiente, visibili con `docker inspect`); container non root, in sola lettura.

**Cancellazione di un utente.** Il portafoglio non si cancella: si **chiude** e resta come registro,
rifiutando nuovi ordini; la watchlist si svuota; l'email torna registrabile (sezione 2).

## 2. Chiamate remote e idempotenza

| Chiamata | Timeout | Retry | Se fallisce |
|---|---|---|---|
| market-data, portfolio → users (utente attivo?) | 2 s | 3 tentativi, è un GET | 503 al client; circuit breaker dopo 5 errori |
| orders → market-data (ultima chiusura) | 2 s | 3 tentativi, è un GET | ordine `PENDING`, lo riprende il worker |
| orders → portfolio, `ApplyOrder` (gRPC) | deadline 2 s | 2 tentativi, poi il worker senza limite | ordine `PENDING` finché portfolio risponde |
| users → portfolio, market-data (chiusura conto) | 2 s | 3 tentativi; passi idempotenti | account `DELETING`, lo riprende il worker |
| market-data → Twelve Data | 10 s | nessuno immediato | il passaggio successivo, un minuto dopo |

**Regola dei retry.** Dopo un timeout il client non sa se il server ha eseguito la richiesta
(risposta persa): si ripete quindi solo ciò che è idempotente, per metodo (GET, PUT, DELETE) o per
chiave di idempotenza; un 4xx è una risposta e non si ripete. Backoff esponenziale con *jitter*,
entro un budget di tempo. Verso Twelve Data niente retry immediati: ogni tentativo costa un credito.

**L'ordine: effetto una sola volta (invariante 2).** Tre meccanismi (Figura 2):

1. *Client → orders.* `POST /v1/orders` richiede `Idempotency-Key`, unica per utente: la stessa
   chiave restituisce l'ordine già creato (200); con un ordine diverso dà 422.
2. *orders → portfolio.* L'ordine si scrive `PENDING`, poi il prezzo si **fissa nell'ordine prima
   della prima chiamata**: ogni tentativo di `ApplyOrder` è identico, anche se il mercato si muove.
   portfolio registra l'`order_id` nella transazione che modifica il cash; un id già visto
   restituisce l'esito salvato, un id riusato per un ordine diverso dà `FAILED_PRECONDITION`.
3. *Nessuna uscita sbagliata.* orders rifiuta da solo solo un ordine senza prezzo, che portfolio
   non può aver visto (`NO_PRICE`, o `PRICE_UNAVAILABLE` dopo 15 minuti senza market-data). Dopo,
   decide solo portfolio: con la risposta persa l'ordine resta `PENDING` e il worker lo ripete.
   Consegna *at-least-once* più ricevente idempotente: effetto *exactly-once*.

`UNAVAILABLE` e `DEADLINE_EXCEEDED` si ripetono, `INVALID_ARGUMENT` e `FAILED_PRECONDITION` no.
Con portfolio spento il client riceve 202 `PENDING` in circa 4 s; alla ripartenza il worker esegue.

**Chiusura dell'account: una saga solo in avanti.** `DELETE /v1/users/me` porta l'account a
`DELETING` (login rifiutato, niente nuovi portafogli o titoli), poi users chiede a portfolio di
chiudere il portafoglio (per primo: si fermano gli ordini) e a market-data di svuotare la
watchlist; infine `DELETED`. Nessun passo si annulla (*forward recovery*): ognuno è idempotente,
quindi si ripete finché riesce. Con market-data spento il client riceve 202, il worker completa poi.

**Un processo ucciso non rompe nulla**: ordini e chiusure in corso hanno un lease che scade, e
un'altra replica li riprende; lo stop resta pulito (30 s prima del SIGKILL).

```mermaid
sequenceDiagram
    participant C as client
    participant O as orders
    participant M as market-data
    participant P as portfolio
    C->>O: POST /v1/orders, Idempotency-Key: k
    O->>O: INSERT ordine PENDING (UNIQUE utente, k)
    O->>M: GET ultima chiusura
    M-->>O: 349.459990 del 07/12
    O->>O: fissa prezzo 349.46 nell'ordine
    O->>P: ApplyOrder(order_id, 349.46)
    P->>P: FOR UPDATE portafoglio, applica, registra order_id
    P--xO: risposta persa (deadline)
    O-->>C: 202 PENDING
    Note over O: il worker riprova con backoff
    O->>P: ApplyOrder(stesso order_id, stesso prezzo)
    P-->>O: APPLIED, replayed = true (nulla rifatto)
    O->>O: EXECUTED
    C->>O: POST /v1/orders, stessa chiave k
    O-->>C: 200, stesso ordine EXECUTED
```
*Figura 2 — Un ordine con la risposta di portfolio persa: applicato una volta, completato dal worker.*

## 3. Richieste concorrenti

| Dove due richieste entrano in conflitto | Chi decide |
|---|---|
| Due ordini dello stesso utente (cash, azioni) | `SELECT … FOR UPDATE` sulla riga del portafoglio: gli ordini di un utente si applicano uno dopo l'altro e il secondo vede il primo; utenti diversi procedono in parallelo. Vincoli `CHECK (cash >= 0)` e `CHECK (quantity >= 0)` come seconda linea dell'invariante 1 |
| Lo stesso ordine ripetuto in parallelo | verso orders, il vincolo `UNIQUE (utente, chiave)`: un solo inserimento passa, gli altri trovano l'ordine; verso portfolio, la chiave primaria `order_id`, letta sotto lo stesso lock |
| Due repliche sullo stesso ordine o chiusura in sospeso | `FOR UPDATE SKIP LOCKED` e un lease (`next_attempt_at` nel futuro), con l'orologio del database |
| Due registrazioni della stessa email | indice unico parziale `UNIQUE (email) WHERE status <> 'DELETED'` |
| Due repliche che raccolgono i prezzi | un lease con scadenza nel database: raccoglie una sola replica, e se muore un'altra subentra |
| I crediti di Twelve Data, contati da più repliche | un upsert atomico `… ON CONFLICT DO UPDATE … WHERE used + 1 <= limite` |
| La stessa candela scritta due volte | upsert su `(simbolo, data)`: la seconda scrittura non duplica |

Nessuna transazione resta aperta durante una chiamata remota. Test con PostgreSQL vero: 20 acquisti
simultanei con cash per 10 → 10 applicati; 10 invii simultanei dello stesso ordine → un ordine;
30 richieste di credito → 8. Sullo stack, `scripts/check_invariants.py` invia insieme ordini oltre
cash e azioni, tre volte ciascuno, e incrocia orders e portfolio (cash = capitale − acquisti +
vendite, invariante 3); la CI lo esegue a ogni push su uno stack costruito da zero.

## 4. Fonte esterna

**Frequenza e chiamate.** Twelve Data Basic: 8 crediti al minuto, 800 al giorno, uno per simbolo per
chiamata. Raccolta una volta al giorno dopo le 16:30 di New York (fuso dell'exchange, ora legale
compresa), saltando i fine settimana: **una chiamata per simbolo seguito al giorno**, quindi fino a
~800 simboli, meno gli storici dei titoli appena seguiti (30 giorni, una chiamata). I crediti si
contano nel database, condivisi dalle repliche: senza credito si aspetta il minuto successivo.

**Se la raccolta fallisce o salta un giorno.** Ogni simbolo ricorda fino a quale seduta è verificato
(`checked_through`): dopo un giorno saltato, la chiamata successiva recupera tutti i giorni mancanti
con lo stesso credito. Un 429 segna esaurito il minuto per tutte le repliche; con la fonte giù
l'errore resta sul simbolo e riprova il passaggio successivo. Un festivo fa avanzare
`checked_through` senza candela. Visto dal vivo: durante la seduta la fonte dà già la candela del
giorno, ancora in movimento; si scartano le candele oltre l'ultima seduta chiusa.

**Come se ne accorge il client.** L'ultima chiusura arriva con la sua data, la seduta attesa e
`stale: true` se la raccolta è indietro; ogni ordine salva prezzo e data usati.
`GET /v1/collections/status` mostra simboli indietro, crediti spesi ed esito dell'ultimo passaggio.

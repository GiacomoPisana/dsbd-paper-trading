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

_In lavorazione._

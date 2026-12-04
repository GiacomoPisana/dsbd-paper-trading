"""The worker that completes pending orders, in a background thread of every replica.

Pending orders are those whose execution was interrupted: market-data or portfolio did not answer,
or the replica handling the request stopped half way. The worker of any replica can take them:
claim_due uses FOR UPDATE SKIP LOCKED and a lease, so replicas share the work without coordinating.
"""

import logging
import threading

from app.service import OrderService

log = logging.getLogger(__name__)


class PendingOrdersWorker:
    def __init__(self, orders: OrderService, interval: float, batch: int):
        self._orders = orders
        self._interval = interval
        self._batch = batch
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="pending-orders", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Finish the order in hand and stop; the orders not reached keep their lease and are taken later."""
        self._stop.set()
        self._thread.join(timeout=30)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                processed = self._orders.run_pending(self._batch)
            except Exception:  # e.g. the database is down: try again at the next pass
                log.exception("pending orders pass failed")
                processed = 0
            if processed < self._batch:  # a full batch means more may be waiting: go on at once
                self._stop.wait(self._interval)

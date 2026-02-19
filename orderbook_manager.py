"""
Local order book cache manager with WebSocket integration.
"""

import asyncio
import logging
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

from config import ORDERBOOK_STALE_THRESHOLD, REST_RESYNC_INTERVAL
from models import LocalOrderBook
from websocket_client import KalshiWebSocket

logger = logging.getLogger(__name__)


class OrderBookManager:
    """Manages local order book cache with WebSocket updates."""

    def __init__(
        self,
        ws_client: KalshiWebSocket,
        on_update: Optional[Callable[[str], None]] = None,
    ):
        self.ws_client = ws_client
        self.on_update = on_update
        self._books: Dict[str, LocalOrderBook] = {}
        self._delta_buffer: Dict[str, list] = {}  # Buffer deltas before snapshot arrives
        self._last_resync = 0.0

        # Register callbacks with WebSocket client
        ws_client.on_snapshot = self._on_snapshot
        ws_client.on_delta = self._on_delta

    def _on_snapshot(self, ticker: str, data: dict) -> None:
        """Handle orderbook_snapshot message."""
        yes_bids = data.get("yes") or []
        no_bids = data.get("no") or []

        self._books[ticker] = LocalOrderBook(
            ticker=ticker,
            yes_bids=[(int(p), int(q)) for p, q in yes_bids],
            no_bids=[(int(p), int(q)) for p, q in no_bids],
            timestamp=time.time(),
        )

        # Apply any buffered deltas that arrived before the snapshot
        buffered = self._delta_buffer.pop(ticker, [])
        if buffered:
            logger.debug("Applying %d buffered deltas for %s", len(buffered), ticker)
            for delta_data in buffered:
                self._apply_delta_data(ticker, delta_data)

        logger.debug(
            "Snapshot for %s: %d yes_bids, %d no_bids",
            ticker, len(yes_bids), len(no_bids)
        )

        if self.on_update:
            self.on_update(ticker)

    def _on_delta(self, ticker: str, data: dict) -> None:
        """Handle orderbook_delta message - apply incremental update."""
        if ticker not in self._books:
            # Buffer the delta until snapshot arrives
            if ticker not in self._delta_buffer:
                self._delta_buffer[ticker] = []
                logger.debug("Buffering deltas for %s until snapshot arrives", ticker)
            self._delta_buffer[ticker].append(data)
            return

        self._apply_delta_data(ticker, data)

        if self.on_update:
            self.on_update(ticker)

    def _apply_delta_data(self, ticker: str, data: dict) -> None:
        """Apply delta data to an existing order book."""
        book = self._books[ticker]
        price = int(data.get("price", 0))
        delta = int(data.get("delta", 0))
        side = data.get("side", "").lower()

        if side == "yes":
            self._apply_delta(book.yes_bids, price, delta)
        elif side == "no":
            self._apply_delta(book.no_bids, price, delta)

        book.timestamp = time.time()

    def _apply_delta(
        self,
        bids: list,
        price: int,
        delta: int
    ) -> None:
        """Apply delta to a bid list, updating or removing price level."""
        for i, (p, q) in enumerate(bids):
            if p == price:
                new_qty = q + delta
                if new_qty <= 0:
                    bids.pop(i)
                else:
                    bids[i] = (p, new_qty)
                return

        # Price level not found - add if delta is positive
        if delta > 0:
            bids.append((price, delta))
            bids.sort(key=lambda x: x[0], reverse=True)

    def get_book(self, ticker: str) -> Optional[LocalOrderBook]:
        """Get local order book for a ticker."""
        return self._books.get(ticker)

    def get_best_ask(self, ticker: str, side: str) -> Optional[Tuple[float, int]]:
        """
        Get best ask price and size for a side.
        Returns (price_dollars, size) or None if not available.
        """
        book = self._books.get(ticker)
        if not book:
            return None

        if side.upper() == "YES":
            result = book.get_best_yes_ask()
        else:
            result = book.get_best_no_ask()

        if result is None:
            return None

        price_cents, size = result
        return (price_cents / 100.0, size)

    def has_book(self, ticker: str) -> bool:
        """Check if we have an order book for this ticker."""
        return ticker in self._books

    def is_stale(self, ticker: str) -> bool:
        """Check if order book is stale and needs resync."""
        book = self._books.get(ticker)
        if not book:
            return True
        return (time.time() - book.timestamp) > ORDERBOOK_STALE_THRESHOLD

    def remove_book(self, ticker: str) -> None:
        """Remove order book for a ticker."""
        self._books.pop(ticker, None)
        self._delta_buffer.pop(ticker, None)

    async def sync_subscriptions(self, eligible_tickers: Set[str]) -> None:
        """Update subscriptions to match eligible ticker set."""
        await self.ws_client.update_subscriptions(eligible_tickers)

        # Remove books for unsubscribed tickers
        current = set(self._books.keys())
        for ticker in current - eligible_tickers:
            self.remove_book(ticker)

    async def resync_from_rest(self, api) -> None:
        """Resync order books from REST API for all subscribed tickers."""
        now = time.time()
        if now - self._last_resync < REST_RESYNC_INTERVAL:
            return

        self._last_resync = now
        subscribed = self.ws_client.get_subscribed_tickers()

        if not subscribed:
            return

        logger.info("REST resync for %d tickers", len(subscribed))

        for ticker in subscribed:
            try:
                orderbook = api.get_orderbook(ticker)
                ob_data = orderbook.get("orderbook", {})
                yes_bids = ob_data.get("yes") or []
                no_bids = ob_data.get("no") or []

                self._books[ticker] = LocalOrderBook(
                    ticker=ticker,
                    yes_bids=[(int(p), int(q)) for p, q in yes_bids],
                    no_bids=[(int(p), int(q)) for p, q in no_bids],
                    timestamp=time.time(),
                )

                # Small delay to avoid rate limits
                await asyncio.sleep(0.1)

            except Exception as e:
                logger.warning("REST resync failed for %s: %s", ticker, e)

    def get_all_books(self) -> Dict[str, LocalOrderBook]:
        """Return all order books."""
        return self._books.copy()

    def clear(self) -> None:
        """Clear all cached order books."""
        self._books.clear()
        self._delta_buffer.clear()

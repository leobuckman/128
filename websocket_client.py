"""
Kalshi WebSocket client with RSA-PSS authentication.
"""

import asyncio
import base64
import json
import logging
import os
import time
from typing import Callable, Dict, List, Optional, Set

import websockets
from websockets.protocol import State
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from dotenv import load_dotenv

from config import WS_MAX_RECONNECT_DELAY, WS_RECONNECT_DELAY, WS_URL

load_dotenv()

logger = logging.getLogger(__name__)


class KalshiWebSocket:
    """WebSocket client for Kalshi real-time order book updates and fill notifications."""

    def __init__(
        self,
        on_snapshot: Optional[Callable[[str, dict], None]] = None,
        on_delta: Optional[Callable[[str, dict], None]] = None,
        on_fill: Optional[Callable[[dict], None]] = None,
        on_connect: Optional[Callable[[], None]] = None,
        on_disconnect: Optional[Callable[[], None]] = None,
    ):
        self.api_key = os.environ.get("API_KEY")
        private_key_content = os.environ.get("PRIVATE_KEY_CONTENT")

        if not self.api_key:
            raise ValueError("API_KEY not found in environment")
        if not private_key_content:
            raise ValueError("PRIVATE_KEY_CONTENT not found in environment")

        self.private_key = serialization.load_pem_private_key(
            private_key_content.encode("utf-8"), password=None
        )

        self.on_snapshot = on_snapshot
        self.on_delta = on_delta
        self.on_fill = on_fill
        self.on_connect = on_connect
        self.on_disconnect = on_disconnect

        self._ws: Optional[websockets.WebSocketClientProtocol] = None
        self._subscribed_tickers: Set[str] = set()
        self._subscription_ids: Dict[str, int] = {}  # ticker -> sid
        self._pending_subscriptions: Dict[int, List[str]] = {}  # msg_id -> tickers
        self._message_id = 0
        self._running = False
        self._reconnect_delay = WS_RECONNECT_DELAY

    def _sign(self, timestamp_ms: int) -> str:
        """Sign the WebSocket connection request using RSA-PSS with SHA-256."""
        path = "/trade-api/ws/v2"
        message = f"{timestamp_ms}GET{path}".encode("utf-8")
        signature = self.private_key.sign(
            message,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.MAX_LENGTH
            ),
            hashes.SHA256()
        )
        return base64.b64encode(signature).decode("utf-8")

    def _get_auth_headers(self) -> Dict[str, str]:
        """Generate authentication headers for WebSocket connection."""
        timestamp_ms = int(time.time() * 1000)
        signature = self._sign(timestamp_ms)
        return {
            "KALSHI-ACCESS-KEY": self.api_key,
            "KALSHI-ACCESS-TIMESTAMP": str(timestamp_ms),
            "KALSHI-ACCESS-SIGNATURE": signature,
        }

    def _next_message_id(self) -> int:
        """Get next message ID for request tracking."""
        self._message_id += 1
        return self._message_id

    async def connect(self) -> None:
        """Establish WebSocket connection with authentication."""
        headers = self._get_auth_headers()
        # Use extra_headers for websockets 13+, additional_headers for older versions
        # ping_interval sends keepalive pings to prevent server timeout
        try:
            self._ws = await websockets.connect(
                WS_URL,
                extra_headers=headers,
                ping_interval=30,
                ping_timeout=10,
            )
        except TypeError:
            self._ws = await websockets.connect(
                WS_URL,
                additional_headers=headers,
                ping_interval=30,
                ping_timeout=10,
            )
        self._running = True
        self._reconnect_delay = WS_RECONNECT_DELAY
        logger.info("WebSocket connected to %s", WS_URL)

        if self.on_connect:
            self.on_connect()

    async def disconnect(self) -> None:
        """Close WebSocket connection."""
        self._running = False
        if self._ws:
            await self._ws.close()
            self._ws = None
        self._subscribed_tickers.clear()
        self._subscription_ids.clear()
        self._pending_subscriptions.clear()
        logger.info("WebSocket disconnected")

    async def subscribe(self, tickers: List[str]) -> None:
        """Subscribe to orderbook updates for specified tickers."""
        if not self._ws or not tickers:
            return

        new_tickers = [t for t in tickers if t not in self._subscribed_tickers]
        if not new_tickers:
            return

        msg_id = self._next_message_id()
        msg = {
            "id": msg_id,
            "cmd": "subscribe",
            "params": {
                "channels": ["orderbook_delta"],
                "market_tickers": new_tickers,
            }
        }

        # Track which tickers are pending for this message ID
        self._pending_subscriptions[msg_id] = new_tickers

        await self._ws.send(json.dumps(msg))
        self._subscribed_tickers.update(new_tickers)
        logger.info("Subscribed to %d tickers: %s", len(new_tickers), new_tickers[:5])

    async def unsubscribe(self, tickers: List[str]) -> None:
        """Unsubscribe from orderbook updates for specified tickers."""
        if not self._ws or not tickers:
            return

        remove_tickers = [t for t in tickers if t in self._subscribed_tickers]
        if not remove_tickers:
            return

        # Collect unique subscription IDs for tickers we want to unsubscribe from
        sids = list(set(self._subscription_ids[t] for t in remove_tickers if t in self._subscription_ids))
        if not sids:
            logger.warning("No subscription IDs found for tickers: %s", remove_tickers)
            # Still remove from local state to avoid repeated attempts
            self._subscribed_tickers.difference_update(remove_tickers)
            return

        msg = {
            "id": self._next_message_id(),
            "cmd": "unsubscribe",
            "params": {
                "sids": sids,
            }
        }

        await self._ws.send(json.dumps(msg))
        self._subscribed_tickers.difference_update(remove_tickers)
        for t in remove_tickers:
            self._subscription_ids.pop(t, None)
        logger.info("Unsubscribed from %d tickers", len(remove_tickers))

    async def update_subscriptions(self, eligible_tickers: Set[str]) -> None:
        """Update subscriptions to match the eligible ticker set."""
        to_add = list(eligible_tickers - self._subscribed_tickers)
        to_remove = list(self._subscribed_tickers - eligible_tickers)

        if to_remove:
            await self.unsubscribe(to_remove)
        if to_add:
            await self.subscribe(to_add)

    async def subscribe_to_fills(self) -> None:
        """Subscribe to fill notifications for the authenticated user."""
        if not self._ws:
            return

        msg_id = self._next_message_id()
        msg = {
            "id": msg_id,
            "cmd": "subscribe",
            "params": {
                "channels": ["fill"],
            }
        }

        await self._ws.send(json.dumps(msg))
        logger.info("Subscribed to fill notifications")

    def get_subscribed_tickers(self) -> Set[str]:
        """Return set of currently subscribed tickers."""
        return self._subscribed_tickers.copy()

    async def _handle_message(self, raw_msg: str) -> None:
        """Process incoming WebSocket message."""
        try:
            msg = json.loads(raw_msg)
        except json.JSONDecodeError:
            logger.warning("Invalid JSON received: %s", raw_msg[:100])
            return

        msg_type = msg.get("type")

        if msg_type == "orderbook_snapshot":
            data = msg.get("msg", {})
            ticker = data.get("market_ticker")
            if ticker and self.on_snapshot:
                self.on_snapshot(ticker, data)

        elif msg_type == "orderbook_delta":
            data = msg.get("msg", {})
            ticker = data.get("market_ticker")
            if ticker and self.on_delta:
                self.on_delta(ticker, data)

        elif msg_type == "fill":
            data = msg.get("msg", {})
            if self.on_fill:
                self.on_fill(data)

        elif msg_type == "subscribed":
            # Store subscription IDs for later unsubscribe
            data = msg.get("msg", {})
            sid = data.get("sid")
            msg_id = msg.get("id")

            # First try to get tickers from the response params
            params = data.get("params", {})
            tickers = params.get("market_tickers", [])

            # If not in response, look up from our pending subscriptions using msg_id
            if not tickers and msg_id in self._pending_subscriptions:
                tickers = self._pending_subscriptions.pop(msg_id)

            if sid and tickers:
                for ticker in tickers:
                    self._subscription_ids[ticker] = sid
                logger.debug("Subscription confirmed: sid=%s tickers=%s", sid, tickers)
            elif sid:
                logger.debug("Subscription confirmed: sid=%s", sid)

        elif msg_type == "error":
            error = msg.get("msg", {})
            logger.error("WebSocket error: code=%s msg=%s", error.get("code"), error.get("msg"))

    async def run(self) -> None:
        """Main event loop - receive and process messages with auto-reconnect."""
        self._running = True
        while self._running:
            try:
                if not self._ws:
                    await self.connect()
                    # Re-subscribe after reconnect
                    if self._subscribed_tickers:
                        tickers = list(self._subscribed_tickers)
                        self._subscribed_tickers.clear()
                        self._subscription_ids.clear()
                        self._pending_subscriptions.clear()
                        await self.subscribe(tickers)

                async for raw_msg in self._ws:
                    await self._handle_message(raw_msg)

            except websockets.ConnectionClosed as e:
                logger.warning("WebSocket connection closed: %s", e)
                if self.on_disconnect:
                    self.on_disconnect()
                self._ws = None

                if self._running:
                    logger.info("Reconnecting in %.1f seconds...", self._reconnect_delay)
                    await asyncio.sleep(self._reconnect_delay)
                    self._reconnect_delay = min(
                        self._reconnect_delay * 2,
                        WS_MAX_RECONNECT_DELAY
                    )

            except Exception as e:
                logger.exception("WebSocket error: %s", e)
                if self.on_disconnect:
                    self.on_disconnect()
                self._ws = None

                if self._running:
                    await asyncio.sleep(self._reconnect_delay)
                    self._reconnect_delay = min(
                        self._reconnect_delay * 2,
                        WS_MAX_RECONNECT_DELAY
                    )

    @property
    def is_connected(self) -> bool:
        """Check if WebSocket is currently connected."""
        return self._ws is not None and self._ws.state == State.OPEN

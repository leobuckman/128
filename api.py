"""
Kalshi REST API client with RSA-PSS authentication.
"""

import base64
import logging
import os
import time
from typing import List

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from dotenv import load_dotenv

from models import OrderResult

load_dotenv()

logger = logging.getLogger(__name__)


class KalshiAPI:
    """Kalshi REST API client with RSA-PSS authentication."""

    BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"

    def __init__(self):
        self.api_key = os.environ.get("API_KEY")
        private_key_content = os.environ.get("PRIVATE_KEY_CONTENT")

        if not self.api_key:
            raise ValueError("API_KEY not found in environment")
        if not private_key_content:
            raise ValueError("PRIVATE_KEY_CONTENT not found in environment")

        self.private_key = serialization.load_pem_private_key(
            private_key_content.encode("utf-8"), password=None
        )

    def _sign(self, timestamp_ms: int, method: str, path: str) -> str:
        """Sign request using RSA-PSS with SHA-256."""
        message = f"{timestamp_ms}{method}{path}".encode("utf-8")
        signature = self.private_key.sign(
            message,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.MAX_LENGTH
            ),
            hashes.SHA256()
        )
        return base64.b64encode(signature).decode("utf-8")

    def _request(self, method: str, path: str, params: dict = None, json_body: dict = None) -> dict:
        """Make authenticated request to Kalshi API with retry logic."""
        max_retries = 3
        retry_delay = 1.0

        for attempt in range(max_retries):
            timestamp_ms = int(time.time() * 1000)
            full_path = f"/trade-api/v2{path}"
            signature = self._sign(timestamp_ms, method, full_path)

            headers = {
                "KALSHI-ACCESS-KEY": self.api_key,
                "KALSHI-ACCESS-TIMESTAMP": str(timestamp_ms),
                "KALSHI-ACCESS-SIGNATURE": signature,
                "Content-Type": "application/json",
            }

            url = f"{self.BASE_URL}{path}"
            response = requests.request(method, url, headers=headers, params=params, json=json_body)

            if response.status_code == 429:
                time.sleep(retry_delay * (attempt + 1))
                continue

            if not response.ok:
                try:
                    error_body = response.json()
                except Exception:
                    error_body = response.text
                raise Exception(f"{response.status_code} {response.reason}: {error_body}")

            return response.json()

        response.raise_for_status()
        return {}

    def _get(self, path: str, params: dict = None) -> dict:
        return self._request("GET", path, params=params)

    def _post(self, path: str, json_body: dict) -> dict:
        return self._request("POST", path, json_body=json_body)

    def _extract_order_result(self, order: dict) -> OrderResult:
        """Extract fill count, cost, and fees from order response."""
        fill_count = order.get("fill_count", 0)
        taker_cost_cents = order.get("taker_fill_cost", 0)
        maker_cost_cents = order.get("maker_fill_cost", 0)
        total_cost = (taker_cost_cents + maker_cost_cents) / 100.0
        fees_cents = order.get("taker_fees", 0) + order.get("maker_fees", 0)
        fees = fees_cents / 100.0
        return OrderResult(fill_count=fill_count, total_cost=total_cost, fees=fees)

    def _log_order_summary(self, order: dict, action: str, side: str):
        """Print a summary of the executed order."""
        fill_count = order.get("fill_count", 0)
        if fill_count == 0:
            return

        ticker = order.get("ticker", "unknown")
        taker_cost_cents = order.get("taker_fill_cost", 0)
        maker_cost_cents = order.get("maker_fill_cost", 0)
        total_cost_cents = taker_cost_cents + maker_cost_cents

        if total_cost_cents > 0 and fill_count > 0:
            avg_price = total_cost_cents / fill_count / 100.0
            total_cost = total_cost_cents / 100.0
            fees_cents = order.get("taker_fees", 0) + order.get("maker_fees", 0)
            fees = fees_cents / 100.0

            logger.info(
                "ORDER FILLED | %s %s %d @ $%.2f | Ticker: %s | Cost: $%.2f | Fees: $%.2f",
                action.upper(), side.upper(), fill_count, avg_price, ticker, total_cost, fees
            )
        else:
            logger.info(
                "ORDER FILLED | %s %s %d contracts | Ticker: %s",
                action.upper(), side.upper(), fill_count, ticker
            )

    def get_balance(self) -> float:
        """Get available account balance in dollars."""
        result = self._get("/portfolio/balance")
        balance_cents = result.get("balance", 0)
        return balance_cents / 100.0

    def get_markets_for_series(self, series_ticker: str) -> List[dict]:
        """Get all active markets for a series."""
        result = self._get("/markets", params={"series_ticker": series_ticker, "limit": 100})
        return [m for m in result.get("markets", []) if m.get("status") == "active"]

    def get_orderbook(self, ticker: str) -> dict:
        """Get orderbook for a specific market."""
        return self._get(f"/markets/{ticker}/orderbook")

    def get_market(self, ticker: str) -> dict:
        """Get market data including current ask prices."""
        return self._get(f"/markets/{ticker}")

    def get_market_history(
        self,
        ticker: str,
        min_ts: int = None,
        max_ts: int = None,
        limit: int = 1000
    ) -> List[dict]:
        """
        Fetch historical trades for a market.

        Args:
            ticker: Market ticker
            min_ts: Unix timestamp - fetch trades after this time
            max_ts: Unix timestamp - fetch trades before this time
            limit: Max trades per page

        Returns:
            List of trade dicts with yes_price, no_price, count, created_time, etc.
        """
        all_trades = []
        cursor = None

        params = {"ticker": ticker, "limit": limit}
        if min_ts:
            params["min_ts"] = min_ts
        if max_ts:
            params["max_ts"] = max_ts

        while True:
            if cursor:
                params["cursor"] = cursor

            result = self._get("/markets/trades", params)
            trades = result.get("trades", [])
            all_trades.extend(trades)

            cursor = result.get("cursor")
            if not cursor or len(trades) < limit:
                break

            time.sleep(0.1)  # rate limit

        return all_trades

    def get_positions(self) -> List[dict]:
        """Get all current positions from portfolio."""
        result = self._get("/portfolio/positions")
        return result.get("market_positions", [])

    def place_ioc_order(self, bin_id: str, side: str, price: float, size: int) -> OrderResult:
        """Place IOC (Immediate-Or-Cancel) BUY order. Returns OrderResult."""
        price_cents = int(price * 100)
        body = {
            "ticker": bin_id,
            "action": "buy",
            "side": side.lower(),
            "type": "limit",
            "time_in_force": "immediate_or_cancel",
            "count": size,
            "yes_price" if side.upper() == "YES" else "no_price": price_cents,
        }

        result = self._post("/portfolio/orders", body)
        order = result.get("order", {})
        self._log_order_summary(order, "buy", side)
        return self._extract_order_result(order)

    def place_ioc_order_sell(self, bin_id: str, side: str, price: float, size: int) -> OrderResult:
        """Place IOC (Immediate-Or-Cancel) SELL order. Returns OrderResult."""
        price_cents = int(price * 100)
        body = {
            "ticker": bin_id,
            "action": "sell",
            "side": side.lower(),
            "type": "limit",
            "time_in_force": "immediate_or_cancel",
            "count": size,
            "yes_price" if side.upper() == "YES" else "no_price": price_cents,
        }

        result = self._post("/portfolio/orders", body)
        order = result.get("order", {})
        self._log_order_summary(order, "sell", side)
        return self._extract_order_result(order)

    def place_gtc_order(self, ticker: str, side: str, price: float, size: int) -> str:
        """Place GTC (Good-Til-Canceled) BUY order. Returns order_id."""
        price_cents = int(price * 100)
        body = {
            "ticker": ticker,
            "action": "buy",
            "side": side.lower(),
            "type": "limit",
            "time_in_force": "good_till_canceled",
            "count": size,
            "yes_price" if side.upper() == "YES" else "no_price": price_cents,
        }

        result = self._post("/portfolio/orders", body)
        order = result.get("order", {})
        order_id = order.get("order_id", "")
        logger.info(
            "GTC BUY placed | %s %d @ $%.2f | order_id: %s",
            ticker, size, price, order_id
        )
        return order_id

    def place_gtc_sell_order(self, ticker: str, side: str, price: float, size: int) -> str:
        """Place GTC (Good-Til-Canceled) SELL order. Returns order_id."""
        price_cents = int(price * 100)
        body = {
            "ticker": ticker,
            "action": "sell",
            "side": side.lower(),
            "type": "limit",
            "time_in_force": "good_till_canceled",
            "count": size,
            "yes_price" if side.upper() == "YES" else "no_price": price_cents,
        }

        result = self._post("/portfolio/orders", body)
        order = result.get("order", {})
        order_id = order.get("order_id", "")
        logger.info(
            "GTC SELL placed | %s %d @ $%.2f | order_id: %s",
            ticker, size, price, order_id
        )
        return order_id

    def cancel_order(self, order_id: str) -> bool:
        """Cancel an open order."""
        try:
            self._request("DELETE", f"/portfolio/orders/{order_id}")
            logger.info("Order cancelled: %s", order_id)
            return True
        except Exception as e:
            logger.error("Failed to cancel order %s: %s", order_id, e)
            return False

    def get_open_orders(self, ticker: str = None) -> List[dict]:
        """Get open orders, optionally filtered by ticker."""
        params = {"status": "resting"}
        if ticker:
            params["ticker"] = ticker
        result = self._get("/portfolio/orders", params)
        return result.get("orders", [])

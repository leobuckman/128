"""
Weather Dip Trading System - Main Entry Point

Monitors Kalshi temperature markets for dip buying opportunities:
1. When historical max >= 90c for a contract, place resting buy at 55c
2. When buy fills, place resting sell at 90c
"""

import asyncio
import logging
import signal
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from api import KalshiAPI
from config import (
    CITIES, HISTORY_REFRESH_INTERVAL, MAX_HIGH_THRESHOLD, BUY_PRICE, SELL_TARGET,
    BUY_ZONE_MIN, BUY_ZONE_MAX,
)
from models import ContractState
from strategy import DipStrategy
from websocket_client import KalshiWebSocket

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
)
logger = logging.getLogger(__name__)


class WeatherDipTrader:
    """Main trading system orchestrator."""

    def __init__(self):
        self.api = KalshiAPI()
        self.ws_client = KalshiWebSocket(
            on_fill=self._on_fill,
            on_connect=self._on_ws_connect,
            on_disconnect=self._on_ws_disconnect,
        )
        self.strategy = DipStrategy(self.api)

        self._running = False
        self._ws_connected = False
        self._last_history_scan = 0.0
        self._city_markets: dict = {}

    def _on_ws_connect(self):
        logger.info("WebSocket connected")
        self._ws_connected = True

    def _on_ws_disconnect(self):
        logger.warning("WebSocket disconnected")
        self._ws_connected = False

    def _on_fill(self, fill_data: dict):
        """Handle fill notification from WebSocket."""
        self.strategy.handle_fill(fill_data)

    def _ticker_to_city(self, ticker: str) -> str:
        """Extract city from ticker by matching series prefix."""
        for city, series in CITIES.items():
            if ticker.startswith(series):
                return city
        return None

    def _ticker_to_bucket(self, ticker: str) -> str:
        """Extract temperature bucket from ticker (e.g., 'T42' from 'KXHIGHCHI-25FEB20-T42')."""
        parts = ticker.split("-")
        if len(parts) >= 3:
            return parts[-1]
        return "?"

    def discover_markets(self) -> dict:
        """Fetch all active temperature markets for today."""
        logger.info("Discovering markets for %d cities...", len(CITIES))
        today_suffix = datetime.now(ZoneInfo("America/New_York")).strftime("%y%b%d").upper()

        city_markets = {}
        for city, series in CITIES.items():
            try:
                markets = self.api.get_markets_for_series(series)
                today_markets = [
                    m for m in markets
                    if today_suffix in m.get("event_ticker", "")
                ]
                if today_markets:
                    city_markets[city] = today_markets
                    logger.info(f"  {city}: {len(today_markets)} contracts")
                time.sleep(0.2)  # rate limit
            except Exception as e:
                logger.error(f"Failed to fetch markets for {city}: {e}")

        total = sum(len(m) for m in city_markets.values())
        logger.info(f"Found {total} total contracts across {len(city_markets)} cities")
        return city_markets

    def analyze_historical_prices(self, city_markets: dict, full_refresh: bool = False):
        """
        Analyze each contract's historical max price after 9 AM.
        Places buy orders for newly qualified tickers.
        """
        if full_refresh:
            logger.info("Fetching full historical data...")
        else:
            logger.info("Updating historical data (incremental)...")

        newly_qualified = []
        for city, markets in city_markets.items():
            for market in markets:
                ticker = market.get("ticker")
                event_ticker = market.get("event_ticker")

                try:
                    max_price = self.strategy.analyze_contract_history(
                        ticker, city, full_refresh=full_refresh
                    )
                    qualifies = max_price >= MAX_HIGH_THRESHOLD
                    was_qualified = ticker in self.strategy.tickers_to_monitor

                    state = ContractState(
                        ticker=ticker,
                        city=city,
                        event_ticker=event_ticker,
                        max_price_after_9am=max_price,
                        qualifies=qualifies,
                        last_history_fetch=time.time(),
                    )
                    self.strategy.contract_states[ticker] = state

                    if qualifies and not was_qualified:
                        # Check current ask before adding to monitoring
                        try:
                            market_data = self.api.get_market(ticker)
                            current_ask = market_data.get("market", {}).get("yes_ask", 0)
                            if current_ask > 0 and current_ask < BUY_ZONE_MIN:
                                logger.info(f"  SKIPPED: {ticker} (ask={current_ask}c < {BUY_ZONE_MIN}c, already crashing)")
                                continue
                        except Exception:
                            pass  # If we can't get ask, still add to monitoring

                        self.strategy.tickers_to_monitor.add(ticker)
                        newly_qualified.append((ticker, city, max_price))
                        logger.info(f"  QUALIFIED: {ticker} (max: {max_price:.0f}c) - monitoring for buy zone")

                    time.sleep(0.1)  # rate limit

                except Exception as e:
                    logger.error(f"History analysis failed for {ticker}: {e}")

        return newly_qualified

    async def run(self):
        """Main trading loop."""
        self._running = True

        logger.info("=" * 60)
        logger.info("Weather Dip Trading System Starting")
        logger.info(f"Strategy: When max >= {MAX_HIGH_THRESHOLD}c → "
                    f"Buy @ {BUY_PRICE}c, Sell @ {SELL_TARGET}c")
        logger.info("=" * 60)

        # Show balance
        try:
            balance = self.api.get_balance()
            logger.info(f"Account balance: ${balance:.2f}")
        except Exception as e:
            logger.error(f"Failed to get balance: {e}")

        # 1. Discover markets
        self._city_markets = self.discover_markets()
        if not self._city_markets:
            logger.error("No markets found. Exiting.")
            return

        # 2. Start WebSocket (for fill notifications)
        ws_task = asyncio.create_task(self.ws_client.run())

        # Wait for connection
        for _ in range(10):
            if self._ws_connected:
                break
            await asyncio.sleep(0.5)

        # Subscribe to fill notifications
        if self._ws_connected:
            await self.ws_client.subscribe_to_fills()

        # 3. Analyze historical prices and place buy orders (full refresh at startup)
        self.analyze_historical_prices(self._city_markets, full_refresh=True)

        qualified_count = len(self.strategy.tickers_to_monitor)
        logger.info(f"Monitoring {qualified_count} qualified contracts")

        if not self.strategy.tickers_to_monitor:
            logger.warning("No contracts qualify yet. Will check periodically.")

        # 4. Main monitoring loop
        logger.info("Entering main monitoring loop...")
        self._last_history_scan = time.time()

        try:
            while self._running:
                now = time.time()

                # Incremental history update
                if now - self._last_history_scan > HISTORY_REFRESH_INTERVAL:
                    self._last_history_scan = now

                    # Incremental update (only fetch new trades)
                    self.analyze_historical_prices(
                        self._city_markets, full_refresh=False
                    )

                # Log status and check for crashes
                logger.info("-" * 50)
                for ticker in sorted(self.strategy.tickers_to_monitor):
                    city = self._ticker_to_city(ticker) or "?"
                    bucket = self._ticker_to_bucket(ticker)

                    # Determine status
                    if ticker in self.strategy.sell_orders:
                        status = "waiting to sell"
                    elif ticker in self.strategy.buy_orders:
                        status = "buy order resting"
                    else:
                        status = "qualified"

                    # Get current ask price
                    ask_cents = 0
                    try:
                        market = self.api.get_market(ticker)
                        ask_cents = market.get("market", {}).get("yes_ask", 0)
                        ask_str = f"A{ask_cents}" if ask_cents else "A--"
                    except Exception:
                        ask_str = "A--"

                    # Buy zone logic: only have orders resting when ask is in safe zone
                    if ask_cents > 0:
                        if ask_cents < BUY_ZONE_MIN:
                            # Market crashing - cancel any order and stop monitoring
                            if ticker in self.strategy.buy_orders:
                                buy_order = self.strategy.buy_orders[ticker]
                                logger.warning(
                                    f"CRASH: {ticker} ask={ask_cents}c < {BUY_ZONE_MIN}c, "
                                    f"cancelling order and removing from monitoring"
                                )
                                try:
                                    self.api.cancel_order(buy_order.order_id)
                                    del self.strategy.buy_orders[ticker]
                                    if buy_order.order_id in self.strategy.order_id_to_ticker:
                                        del self.strategy.order_id_to_ticker[buy_order.order_id]
                                except Exception as e:
                                    logger.error(f"Failed to cancel order: {e}")
                            # Remove from monitoring entirely
                            self.strategy.tickers_to_monitor.discard(ticker)
                            status = "REMOVED (crash)"

                        elif ask_cents > BUY_ZONE_MAX:
                            # Ask too high - cancel any order, keep monitoring for dip
                            if ticker in self.strategy.buy_orders:
                                buy_order = self.strategy.buy_orders[ticker]
                                logger.info(
                                    f"ASK HIGH: {ticker} ask={ask_cents}c > {BUY_ZONE_MAX}c, "
                                    f"cancelling order, waiting for dip"
                                )
                                try:
                                    self.api.cancel_order(buy_order.order_id)
                                    del self.strategy.buy_orders[ticker]
                                    if buy_order.order_id in self.strategy.order_id_to_ticker:
                                        del self.strategy.order_id_to_ticker[buy_order.order_id]
                                except Exception as e:
                                    logger.error(f"Failed to cancel order: {e}")
                            status = "waiting for dip"

                        else:
                            # Ask in buy zone [50-60] - place order if we don't have one
                            if ticker not in self.strategy.buy_orders and ticker not in self.strategy.sell_orders:
                                logger.info(
                                    f"BUY ZONE: {ticker} ask={ask_cents}c in [{BUY_ZONE_MIN}-{BUY_ZONE_MAX}]c, "
                                    f"placing buy order"
                                )
                                self.strategy.place_buy_order_for_qualified(ticker, city)
                                status = "buy order resting"

                    logger.info(f"{city:<12} | {bucket:<6} | {ask_str:<5} | {status}")

                await asyncio.sleep(3)  # Check frequently for crash protection

        except asyncio.CancelledError:
            logger.info("Shutdown requested")
        finally:
            # Cancel all open orders on shutdown
            logger.info("Cancelling open orders...")
            self.strategy.cancel_all_orders()

            await self.ws_client.disconnect()
            ws_task.cancel()
            try:
                await ws_task
            except asyncio.CancelledError:
                pass

    def stop(self):
        """Signal graceful shutdown."""
        self._running = False


def main():
    trader = WeatherDipTrader()

    def handle_signal(sig, frame):
        logger.info("Received shutdown signal")
        trader.stop()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    asyncio.run(trader.run())


if __name__ == "__main__":
    main()

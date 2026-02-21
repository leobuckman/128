"""
Discord webhook notifications for trade alerts.
"""

import logging
import threading
import urllib.request
import json

from config import DISCORD_WEBHOOK_URL

logger = logging.getLogger(__name__)

# Log webhook status at import time
if DISCORD_WEBHOOK_URL:
    logger.info(f"Discord webhook configured: ...{DISCORD_WEBHOOK_URL[-20:]}")
else:
    logger.warning("Discord webhook not configured")


def _send_discord_sync(content: str) -> bool:
    """Send a message to Discord webhook."""
    if not DISCORD_WEBHOOK_URL:
        logger.warning("Discord webhook not configured (DISCORD_WEBHOOK_URL is empty)")
        return False

    data = json.dumps({"content": content}).encode("utf-8")
    req = urllib.request.Request(
        DISCORD_WEBHOOK_URL,
        data=data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "WeatherDipBot/1.0",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            if response.status in (200, 204):
                logger.info("Discord notification sent")
                return True
            else:
                logger.warning(f"Discord returned status {response.status}")
    except Exception as e:
        logger.warning(f"Discord notification failed: {e}")
    return False


def send_notification(content: str) -> None:
    """Send a notification in a background thread (non-blocking)."""
    thread = threading.Thread(target=_send_discord_sync, args=(content,), daemon=True)
    thread.start()


def notify_buy_order(ticker: str, size: int, price: float, order_id: str) -> None:
    """Notify when a buy order is placed."""
    send_notification(
        f"**BUY ORDER: {ticker}**\n"
        f"Size: {size} contracts @ ${price:.2f}\n"
        f"Order ID: {order_id}"
    )


def notify_fill(ticker: str, action: str, count: int, price: int, profit: float = None) -> None:
    """Notify when an order is filled."""
    if action == "sell" and profit is not None:
        send_notification(
            f"**SELL FILLED: {ticker}**\n"
            f"Contracts: {count} @ {price}¢\n"
            f"Profit: ${profit:.2f}"
        )
    else:
        send_notification(
            f"**BUY FILLED: {ticker}**\n"
            f"Contracts: {count} @ {price}¢"
        )



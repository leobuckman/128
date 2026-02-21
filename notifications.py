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


def _parse_bucket(ticker: str) -> str:
    """Parse temperature bucket from ticker (e.g., 'KXHIGHTATL-26FEB20-T80' -> '80°F or above')."""
    parts = ticker.split("-")
    if len(parts) >= 3:
        bucket = parts[-1]  # e.g., "T80" or "B47.5"
        if bucket.startswith("T"):
            temp = bucket[1:]
            return f"{temp}°F or above"
        elif bucket.startswith("B"):
            temp = bucket[1:]
            return f"below {temp}°F"
    return ticker


def notify_trigger(ticker: str, city: str, price: int, hist_max: float) -> None:
    """Notify when a market enters the trigger zone."""
    bucket_desc = _parse_bucket(ticker)
    city_name = city.replace("_", " ").title()
    send_notification(
        f"**TRIGGER: {city_name} {bucket_desc}**\n"
        f"Price: {price}¢ | Historical Max: {hist_max:.0f}¢\n"
        f"Waiting for confirmation..."
    )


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


def notify_trigger_expired(ticker: str, city: str, decision: str, current_price: int, threshold: int) -> None:
    """Notify when a trigger expires after the 10-minute wait period."""
    bucket_desc = _parse_bucket(ticker)
    city_name = city.replace("_", " ").title()

    if decision == "confirmed":
        send_notification(
            f"**CONFIRMED: {city_name} {bucket_desc}**\n"
            f"Price {current_price}¢ >= {threshold}¢ threshold\n"
            f"Placing buy order..."
        )
    else:
        send_notification(
            f"**REJECTED: {city_name} {bucket_desc}**\n"
            f"Price {current_price}¢ < {threshold}¢ threshold\n"
            f"Signal cancelled - no buy"
        )

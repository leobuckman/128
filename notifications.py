"""
Email notifications via Gmail SMTP for trade alerts.
"""

import logging
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

from config import GMAIL_ADDRESS, GMAIL_APP_PASSWORD, NOTIFICATION_EMAIL

logger = logging.getLogger(__name__)


def send_email(subject: str, body: str) -> bool:
    """
    Send an email notification via Gmail SMTP.

    Args:
        subject: Email subject line
        body: Plain text email body

    Returns:
        True if sent successfully, False otherwise
    """
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        logger.warning("Gmail credentials not configured, skipping email notification")
        return False

    msg = MIMEMultipart()
    msg["From"] = GMAIL_ADDRESS
    msg["To"] = NOTIFICATION_EMAIL
    msg["Subject"] = f"[WeatherDip] {subject}"
    msg.attach(MIMEText(body, "plain"))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
            server.sendmail(GMAIL_ADDRESS, NOTIFICATION_EMAIL, msg.as_string())
        logger.info(f"Email sent: {subject}")
        return True
    except Exception as e:
        logger.error(f"Failed to send email: {e}")
        return False


def notify_trigger(ticker: str, price: int, hist_max: float) -> None:
    """Notify when a market enters the trigger zone."""
    send_email(
        f"TRIGGER: {ticker}",
        f"Market entered trigger zone!\n\n"
        f"Ticker: {ticker}\n"
        f"Current Price: {price}¢\n"
        f"Historical Max: {hist_max:.0f}¢\n\n"
        f"Waiting for confirmation period before executing trade."
    )


def notify_buy_order(ticker: str, size: int, price: float, order_id: str) -> None:
    """Notify when a buy order is placed."""
    send_email(
        f"BUY ORDER: {ticker}",
        f"Buy order placed!\n\n"
        f"Ticker: {ticker}\n"
        f"Size: {size} contracts\n"
        f"Price: ${price:.2f}\n"
        f"Order ID: {order_id}\n\n"
        f"Sell order will be placed at 90¢."
    )


def notify_fill(ticker: str, action: str, count: int, price: int, profit: float = None) -> None:
    """Notify when an order is filled."""
    if action == "sell" and profit is not None:
        send_email(
            f"SELL FILLED: {ticker}",
            f"Position closed!\n\n"
            f"Ticker: {ticker}\n"
            f"Contracts: {count}\n"
            f"Sell Price: {price}¢\n"
            f"Profit: ${profit:.2f}"
        )
    else:
        send_email(
            f"BUY FILLED: {ticker}",
            f"Buy order filled!\n\n"
            f"Ticker: {ticker}\n"
            f"Contracts: {count}\n"
            f"Fill Price: {price}¢"
        )

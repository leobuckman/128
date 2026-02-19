"""
Data models for Kalshi weather dip trading strategy.
"""

from dataclasses import dataclass, field
from typing import List, Optional, Tuple


@dataclass
class OrderResult:
    """Result of an order execution."""
    fill_count: int
    total_cost: float  # dollars
    fees: float        # dollars


@dataclass
class OrderBookSide:
    ask_price: float
    ask_size: int


@dataclass
class TempBin:
    bin_id: str
    label: str
    chance: float
    yes: OrderBookSide
    no: OrderBookSide
    index: int


@dataclass
class Market:
    market_id: str
    bins: List[TempBin]


@dataclass
class MarketSummary:
    """Minimal market data for eligibility checking."""
    ticker: str
    event_ticker: str
    chance: float
    floor_strike: Optional[int]
    cap_strike: Optional[int]
    has_liquidity: bool = True
    yes_ask: Optional[int] = None  # cents
    no_ask: Optional[int] = None   # cents


@dataclass
class LocalOrderBook:
    """Local order book cache for a single market."""
    ticker: str
    yes_bids: List[Tuple[int, int]] = field(default_factory=list)  # (price_cents, size)
    no_bids: List[Tuple[int, int]] = field(default_factory=list)
    timestamp: float = 0.0

    def get_best_yes_ask(self) -> Optional[Tuple[int, int]]:
        """Get best YES ask = 100 - highest NO bid. Returns (price_cents, size)."""
        if not self.no_bids:
            return None
        best_no_bid = max(self.no_bids, key=lambda x: x[0])
        return (100 - best_no_bid[0], best_no_bid[1])

    def get_best_no_ask(self) -> Optional[Tuple[int, int]]:
        """Get best NO ask = 100 - highest YES bid. Returns (price_cents, size)."""
        if not self.yes_bids:
            return None
        best_yes_bid = max(self.yes_bids, key=lambda x: x[0])
        return (100 - best_yes_bid[0], best_yes_bid[1])

    def get_best_yes_bid(self) -> Optional[Tuple[int, int]]:
        """Get best YES bid (highest price to sell YES). Returns (price_cents, size)."""
        if not self.yes_bids:
            return None
        return max(self.yes_bids, key=lambda x: x[0])

    def get_best_no_bid(self) -> Optional[Tuple[int, int]]:
        """Get best NO bid (highest price to sell NO). Returns (price_cents, size)."""
        if not self.no_bids:
            return None
        return max(self.no_bids, key=lambda x: x[0])


@dataclass
class Position:
    """Tracks an open position from dip buying strategy."""
    ticker: str
    city: str
    side: str  # always "YES" for this strategy
    size: int
    entry_price: float       # price per contract (dollars)
    entry_cost: float        # total cost including fees
    entry_time: float        # timestamp
    max_historical_price: float  # the historical max that qualified this contract (cents)


@dataclass
class ContractState:
    """Tracks the analysis state of a contract."""
    ticker: str
    city: str
    event_ticker: str
    max_price_after_9am: Optional[float]  # cents, None if not yet computed
    qualifies: bool
    last_history_fetch: float  # timestamp


@dataclass
class OpenOrder:
    """Tracks an open GTC order."""
    order_id: str
    ticker: str
    city: str
    side: str  # "buy" or "sell"
    action: str  # "buy" or "sell"
    price_cents: int
    size: int
    placed_time: float

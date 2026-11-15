"""Secondary market for investor stakes (report §2.4).

Sellers post an offer (``open_trade``) with a size and an asking price for the
whole lot; any other investor can take it (``execute_trade``); the seller can
withdraw it (``cancel_trade``). The stablecoin moves to the seller immediately,
unlike claims, interest and losses, which settle at the end of the term.

Stakes in an open offer are locked so they cannot be sold twice.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from itertools import count
from typing import Dict, List, Optional


class TradeStatus(str, Enum):
    OPEN = "open"
    EXECUTED = "executed"
    CANCELLED = "cancelled"


@dataclass
class Trade:
    trade_id: int
    token_id: str
    seller: str
    stakes: int
    price: Decimal          # total price for the lot, in stablecoin
    status: TradeStatus = TradeStatus.OPEN
    buyer: Optional[str] = None

    @property
    def price_per_stake(self) -> Decimal:
        return self.price / self.stakes


class TradeBook:
    def __init__(self) -> None:
        self._trades: Dict[int, Trade] = {}
        self._ids = count(1)

    def add(self, token_id: str, seller: str, stakes: int, price: Decimal) -> Trade:
        trade = Trade(next(self._ids), token_id, seller, stakes, price)
        self._trades[trade.trade_id] = trade
        return trade

    def get(self, trade_id: int) -> Optional[Trade]:
        return self._trades.get(trade_id)

    def open_trades(self, token_id: Optional[str] = None) -> List[Trade]:
        return [
            t for t in self._trades.values()
            if t.status is TradeStatus.OPEN and (token_id is None or t.token_id == token_id)
        ]

    def all_trades(self) -> List[Trade]:
        return list(self._trades.values())

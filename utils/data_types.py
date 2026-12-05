from dataclasses import dataclass
from typing import List
from enum import Enum
from decimal import Decimal

class Side(Enum):
    BUY  = "buy"
    SELL = "sell"

class OrderType(Enum):
    LIMIT  = "limit"
    MARKET = "market"
    LIMIT_MAKER = "limit_maker"
    IOC = "ioc"
    FOK = "fok"

@dataclass
class Order:
    timestamp: int
    id: str
    exchange: str
    market: str
    price: Decimal
    amount: Decimal
    size: Decimal
    side: Side
    type: OrderType

@dataclass
class OrderProposal:
    price: Decimal
    amount: Decimal
    side: Side
    type: OrderType

@dataclass
class Trade:
    timestamp: int
    order_id: str
    order: Order
    price: Decimal
    fill: Decimal


@dataclass
class Orderbook:
    bids: List[List[Decimal]]
    asks: List[List[Decimal]]


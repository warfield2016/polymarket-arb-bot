"""
Polymarket WebSocket feed for real-time market data.
Streams price updates and order book changes for Up/Down markets.
"""

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Dict, List, Optional, Set
import orjson
import websockets
from websockets.exceptions import ConnectionClosed

import sys
sys.path.insert(0, str(__file__).rsplit("/", 2)[0])
from utils.logger import get_logger

logger = get_logger("polymarket_feed")


@dataclass
class MarketPrice:
    """Current price state for a Polymarket contract."""
    token_id: str
    market_id: str
    outcome: str  # "YES" or "NO"
    bid: float  # Best bid price
    ask: float  # Best ask price
    mid: float  # Midpoint price
    last_trade: Optional[float] = None
    timestamp_ms: int = 0
    
    @property
    def spread(self) -> float:
        """Bid-ask spread."""
        return self.ask - self.bid
    
    @property
    def implied_probability(self) -> float:
        """Implied probability from midpoint."""
        return self.mid


@dataclass
class PolymarketFeed:
    """
    Polymarket WebSocket client for real-time market data.
    
    Subscribes to price and order book updates for specified token IDs.
    """
    
    ws_url: str = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
    
    # Token IDs to subscribe to
    _subscribed_tokens: Set[str] = field(default_factory=set)
    
    # Callbacks for price updates
    _callbacks: list = field(default_factory=list)
    
    # Current market prices by token ID
    _prices: Dict[str, MarketPrice] = field(default_factory=dict)
    
    # Token metadata (market_id, outcome)
    _token_metadata: Dict[str, Dict] = field(default_factory=dict)
    
    # Connection state
    _ws: Optional[websockets.WebSocketClientProtocol] = None
    _running: bool = False
    _tokens_changed: asyncio.Event = field(default_factory=asyncio.Event)
    _reconnect_delay: float = 1.0
    _max_reconnect_delay: float = 60.0
    
    def subscribe(self, token_id: str, market_id: str = "", outcome: str = "") -> None:
        """Add a token to subscribe to. Reconnects if the token set changed."""
        if token_id not in self._subscribed_tokens:
            self._subscribed_tokens.add(token_id)
            self._tokens_changed.set()
        self._token_metadata[token_id] = {
            "market_id": market_id,
            "outcome": outcome
        }
    
    def subscribe_market(self, yes_token_id: str, no_token_id: str, market_id: str) -> None:
        """Subscribe to both sides of a market."""
        self.subscribe(yes_token_id, market_id, "YES")
        self.subscribe(no_token_id, market_id, "NO")
    
    def on_price_update(self, callback: Callable[[MarketPrice], None]) -> None:
        """Register a callback for price updates."""
        self._callbacks.append(callback)
    
    def get_price(self, token_id: str) -> Optional[MarketPrice]:
        """Get the latest price for a token."""
        return self._prices.get(token_id)
    
    def get_all_prices(self) -> Dict[str, MarketPrice]:
        """Get all current prices."""
        return self._prices.copy()
    
    async def start(self) -> None:
        """Start the WebSocket connection and begin receiving data."""
        self._running = True
        
        while self._running:
            if not self._subscribed_tokens:
                await self._tokens_changed.wait()
            try:
                await self._connect_and_run()
            except ConnectionClosed as e:
                logger.warning(f"WebSocket connection closed: {e}")
            except Exception as e:
                logger.error(f"WebSocket error: {e}")
            
            if self._running:
                logger.info(f"Reconnecting in {self._reconnect_delay}s...")
                await asyncio.sleep(self._reconnect_delay)
                self._reconnect_delay = min(
                    self._reconnect_delay * 2,
                    self._max_reconnect_delay
                )
    
    async def stop(self) -> None:
        """Stop the WebSocket connection."""
        self._running = False
        if self._ws:
            await self._ws.close()
            self._ws = None
        logger.info("Polymarket feed stopped")
    
    def replace_tokens(self, token_ids: Set[str]) -> None:
        """Drop tokens that are no longer needed (expired markets)."""
        for stale in self._subscribed_tokens - token_ids:
            self._subscribed_tokens.discard(stale)
            self._token_metadata.pop(stale, None)
            self._prices.pop(stale, None)
    
    async def _connect_and_run(self) -> None:
        """Connect, subscribe, and process messages until the token set changes."""
        self._tokens_changed.clear()
        tokens = sorted(self._subscribed_tokens)
        
        async with websockets.connect(self.ws_url, ping_interval=20) as ws:
            self._ws = ws
            self._reconnect_delay = 1.0
            await ws.send(orjson.dumps({"type": "market", "assets_ids": tokens}).decode())
            logger.info(f"Polymarket feed connected, {len(tokens)} tokens")
            
            changed = asyncio.create_task(self._tokens_changed.wait())
            try:
                while not changed.done():
                    receive = asyncio.create_task(ws.recv())
                    await asyncio.wait({receive, changed}, return_when=asyncio.FIRST_COMPLETED)
                    if not receive.done():
                        receive.cancel()
                        break
                    await self._handle_message(receive.result(), int(time.time() * 1000))
            finally:
                changed.cancel()
    
    async def _handle_message(self, message, local_ts: int) -> None:
        """Process one WebSocket frame (a single event or a list of events)."""
        try:
            data = orjson.loads(message)
        except orjson.JSONDecodeError:
            return  # PONG and other plain-text frames
        
        for event in data if isinstance(data, list) else [data]:
            kind = event.get("event_type")
            if kind == "book":
                # Levels are sorted worst-first, so take the extremes explicitly.
                bids = [float(level["price"]) for level in event.get("bids", [])]
                asks = [float(level["price"]) for level in event.get("asks", [])]
                await self._set_quote(event.get("asset_id", ""), max(bids, default=0.0), min(asks, default=1.0), local_ts)
            elif kind == "price_change":
                for change in event.get("price_changes", []):
                    if change.get("best_bid") and change.get("best_ask"):
                        await self._set_quote(
                            change.get("asset_id", ""),
                            float(change["best_bid"]),
                            float(change["best_ask"]),
                            local_ts,
                        )
    
    async def _set_quote(self, token_id: str, bid: float, ask: float, local_ts: int) -> None:
        """Store the top of book for a token and notify listeners."""
        if token_id not in self._subscribed_tokens:
            return
        metadata = self._token_metadata.get(token_id, {})
        self._prices[token_id] = MarketPrice(
            token_id=token_id,
            market_id=metadata.get("market_id", ""),
            outcome=metadata.get("outcome", ""),
            bid=bid,
            ask=ask,
            mid=(bid + ask) / 2,
            timestamp_ms=local_ts,
        )
        await self._notify_callbacks(self._prices[token_id])
    
    async def _notify_callbacks(self, price: MarketPrice) -> None:
        """Notify all registered callbacks of a price update."""
        for callback in self._callbacks:
            try:
                if asyncio.iscoroutinefunction(callback):
                    await callback(price)
                else:
                    callback(price)
            except Exception as e:
                logger.error(f"Callback error: {e}")

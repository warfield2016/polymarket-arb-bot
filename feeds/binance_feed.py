"""
Binance WebSocket feed for real-time BTC/ETH price data.
Uses aggregate trade stream for lowest latency price updates.
"""

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Dict, Optional, Set
import orjson
import websockets
from websockets.exceptions import ConnectionClosed

import sys
sys.path.insert(0, str(__file__).rsplit("/", 2)[0])
from utils.logger import get_logger

logger = get_logger("binance_feed")


@dataclass
class PriceUpdate:
    """Real-time price update from Binance."""
    symbol: str  # "BTCUSDT" or "ETHUSDT"
    price: float
    timestamp_ms: int  # Exchange timestamp
    local_timestamp_ms: int  # Local receive timestamp
    
    @property
    def latency_ms(self) -> float:
        """Estimated latency from exchange to local."""
        return self.local_timestamp_ms - self.timestamp_ms


@dataclass
class BinanceFeed:
    """
    Binance WebSocket client for real-time cryptocurrency prices.
    
    Subscribes to aggregate trade streams for BTC and ETH to get
    the lowest latency price updates.
    """
    
    ws_url: str = "wss://stream.binance.com:9443/ws"
    symbols: Set[str] = field(default_factory=lambda: {"btcusdt", "ethusdt"})
    
    # Callbacks for price updates
    _callbacks: list = field(default_factory=list)
    
    # Current prices
    _prices: Dict[str, PriceUpdate] = field(default_factory=dict)
    
    # Connection state
    _ws: Optional[websockets.WebSocketClientProtocol] = None
    _running: bool = False
    _reconnect_delay: float = 1.0
    _max_reconnect_delay: float = 60.0
    
    def on_price_update(self, callback: Callable[[PriceUpdate], None]) -> None:
        """Register a callback for price updates."""
        self._callbacks.append(callback)
    
    def get_price(self, symbol: str) -> Optional[PriceUpdate]:
        """Get the latest price for a symbol."""
        return self._prices.get(symbol.lower())
    
    def get_btc_price(self) -> Optional[float]:
        """Get current BTC price."""
        update = self._prices.get("btcusdt")
        return update.price if update else None
    
    def get_eth_price(self) -> Optional[float]:
        """Get current ETH price."""
        update = self._prices.get("ethusdt")
        return update.price if update else None
    
    async def start(self) -> None:
        """Start the WebSocket connection and begin receiving data."""
        self._running = True
        
        while self._running:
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
        logger.info("Binance feed stopped")
    
    async def _connect_and_run(self) -> None:
        """Establish connection and process messages."""
        # Build stream URL for multiple symbols
        streams = "/".join(f"{s}@aggTrade" for s in self.symbols)
        url = f"{self.ws_url}/{streams}"
        
        logger.info(f"Connecting to Binance: {url}")
        
        async with websockets.connect(url, ping_interval=20) as ws:
            self._ws = ws
            self._reconnect_delay = 1.0  # Reset on successful connection
            logger.info("Connected to Binance WebSocket")
            
            async for message in ws:
                local_ts = int(time.time() * 1000)
                await self._handle_message(message, local_ts)
    
    async def _handle_message(self, message: bytes, local_ts: int) -> None:
        """Process incoming WebSocket message."""
        try:
            # Use orjson for fast parsing
            data = orjson.loads(message)
            
            # Aggregate trade format:
            # {"e":"aggTrade","E":123456789,"s":"BTCUSDT","a":123,"p":"0.001","q":"100","f":100,"l":105,"T":123456785,"m":true,"M":true}
            
            if data.get("e") != "aggTrade":
                return
            
            symbol = data["s"].lower()
            price = float(data["p"])
            exchange_ts = data["T"]  # Trade time
            
            update = PriceUpdate(
                symbol=symbol,
                price=price,
                timestamp_ms=exchange_ts,
                local_timestamp_ms=local_ts,
            )
            
            self._prices[symbol] = update
            
            # Notify callbacks
            for callback in self._callbacks:
                try:
                    if asyncio.iscoroutinefunction(callback):
                        await callback(update)
                    else:
                        callback(update)
                except Exception as e:
                    logger.error(f"Callback error: {e}")
            
            # Debug logging (reduce frequency in production)
            logger.debug(
                f"{symbol.upper()}: ${price:,.2f} | Latency: {update.latency_ms}ms"
            )
            
        except Exception as e:
            logger.error(f"Error parsing message: {e}")


async def test_binance_feed():
    """Test the Binance feed connection."""
    feed = BinanceFeed()
    
    update_count = 0
    
    def on_update(update: PriceUpdate):
        nonlocal update_count
        update_count += 1
        if update_count % 10 == 0:  # Log every 10th update
            print(f"{update.symbol}: ${update.price:,.2f} (latency: {update.latency_ms}ms)")
    
    feed.on_price_update(on_update)
    
    # Run for 30 seconds
    try:
        task = asyncio.create_task(feed.start())
        await asyncio.sleep(30)
        await feed.stop()
        task.cancel()
    except asyncio.CancelledError:
        pass
    
    print(f"Received {update_count} updates in 30 seconds")


if __name__ == "__main__":
    asyncio.run(test_binance_feed())

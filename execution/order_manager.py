"""
Order manager for Polymarket trade execution.

Handles order building, signing, and submission via py-clob-client.
Supports both paper trading and live execution.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, Dict, Any
import time

import sys
sys.path.insert(0, str(__file__).rsplit("/", 2)[0])
from utils.logger import get_logger
from config import settings
from strategy.arbitrage_engine import Signal, SignalType

logger = get_logger("order_manager")


@dataclass
class OrderResult:
    """Result of an order submission."""
    success: bool
    order_id: Optional[str] = None
    fill_price: Optional[float] = None
    fill_size: Optional[float] = None
    error: Optional[str] = None
    is_paper: bool = True
    latency_ms: float = 0.0


@dataclass
class OrderManager:
    """
    Manages order execution for the bot.
    
    Supports paper trading mode for testing without real money,
    and live mode using py-clob-client for actual execution.
    """
    
    # Configuration
    paper_mode: bool = field(default_factory=lambda: settings.trading.paper_mode)
    
    # py-clob-client instance (lazy loaded)
    _client: Any = None
    _initialized: bool = False
    
    # Order tracking
    _pending_orders: Dict[str, Signal] = field(default_factory=dict)
    _order_count: int = 0
    
    # Rate limiting
    _last_order_time: float = 0
    _min_order_interval: float = 0.5  # Minimum seconds between orders
    
    async def initialize(self) -> bool:
        """Initialize the order manager and CLOB client."""
        if self._initialized:
            return True
        
        if self.paper_mode:
            logger.info("Order manager initialized in PAPER TRADING mode")
            self._initialized = True
            return True
        
        # Live mode - initialize py-clob-client
        try:
            from py_clob_client.client import ClobClient
            from py_clob_client.clob_types import ApiCreds
            
            if not settings.wallet.private_key:
                logger.error("No private key configured - cannot initialize live trading")
                return False
            
            self._client = ClobClient(
                host=settings.feeds.polymarket_clob_url,
                key=settings.wallet.private_key,
                chain_id=settings.wallet.chain_id,
                signature_type=0,  # EOA signature
                funder=settings.wallet.funder_address,
            )
            
            # Create/derive API credentials
            self._client.set_api_creds(self._client.create_or_derive_api_creds())
            
            logger.info("Order manager initialized in LIVE mode")
            self._initialized = True
            return True
            
        except ImportError as e:
            logger.error(f"py-clob-client not installed: {e}")
            logger.info("Falling back to paper trading mode")
            self.paper_mode = True
            self._initialized = True
            return True
            
        except Exception as e:
            logger.error(f"Failed to initialize CLOB client: {e}")
            return False
    
    async def execute_signal(self, signal: Signal) -> OrderResult:
        """
        Execute a trading signal.
        
        Routes to paper or live execution based on mode.
        """
        if not self._initialized:
            if not await self.initialize():
                return OrderResult(
                    success=False,
                    error="Order manager not initialized",
                    is_paper=self.paper_mode,
                )
        
        # Rate limiting
        now = time.time()
        if now - self._last_order_time < self._min_order_interval:
            await asyncio.sleep(self._min_order_interval - (now - self._last_order_time))
        
        start_time = time.time()
        
        if self.paper_mode:
            result = await self._paper_execute(signal)
        else:
            result = await self._live_execute(signal)
        
        result.latency_ms = (time.time() - start_time) * 1000
        self._last_order_time = time.time()
        
        if result.success:
            logger.info(
                f"ORDER {'(PAPER)' if result.is_paper else 'FILLED'} | "
                f"{signal.signal_type.value} | "
                f"Size: ${signal.suggested_size:.0f} @ {result.fill_price:.3f} | "
                f"Latency: {result.latency_ms:.0f}ms"
            )
        else:
            logger.warning(f"ORDER FAILED: {result.error}")
        
        return result
    
    async def _paper_execute(self, signal: Signal) -> OrderResult:
        """Simulate order execution for paper trading."""
        self._order_count += 1
        
        # Simulate slight slippage (0.5% adverse)
        slippage = 0.005
        if signal.signal_type in [SignalType.BUY_YES, SignalType.BUY_NO]:
            fill_price = signal.market_price * (1 + slippage)
        else:
            fill_price = signal.market_price * (1 - slippage)
        
        # Fold the taker fee into the effective price, then size from the USDC amount
        fill_price = min(fill_price + signal.market.taker_fee(signal.market_price), 0.999)
        shares = signal.suggested_size / fill_price
        
        return OrderResult(
            success=True,
            order_id=f"paper-{self._order_count}",
            fill_price=fill_price,
            fill_size=shares,
            is_paper=True,
        )
    
    async def _live_execute(self, signal: Signal) -> OrderResult:
        """Execute order via py-clob-client."""
        try:
            from py_clob_client.clob_types import MarketOrderArgs, OrderType
            from py_clob_client.order_builder.constants import BUY, SELL
            
            # Determine side
            if signal.signal_type in [SignalType.BUY_YES, SignalType.BUY_NO]:
                side = BUY
            else:
                side = SELL
            
            # Build market order (FOK for speed)
            order_args = MarketOrderArgs(
                token_id=signal.token_id,
                amount=signal.suggested_size,
                side=side,
                order_type=OrderType.FOK,
            )
            
            # Create and sign order
            signed_order = self._client.create_market_order(order_args)
            
            # Submit order
            response = self._client.post_order(signed_order, OrderType.FOK)
            
            # Parse response
            if response.get("success") or response.get("orderID"):
                return OrderResult(
                    success=True,
                    order_id=response.get("orderID", "unknown"),
                    fill_price=signal.market_price,  # Approximate
                    fill_size=signal.suggested_size / signal.market_price,
                    is_paper=False,
                )
            else:
                return OrderResult(
                    success=False,
                    error=str(response),
                    is_paper=False,
                )
                
        except Exception as e:
            logger.error(f"Live execution error: {e}")
            return OrderResult(
                success=False,
                error=str(e),
                is_paper=False,
            )
    
    async def cancel_all_orders(self) -> bool:
        """Cancel all pending orders."""
        if self.paper_mode:
            self._pending_orders.clear()
            return True
        
        try:
            self._client.cancel_all()
            return True
        except Exception as e:
            logger.error(f"Failed to cancel orders: {e}")
            return False
    
    def get_stats(self) -> Dict:
        """Get order execution statistics."""
        return {
            "paper_mode": self.paper_mode,
            "total_orders": self._order_count,
            "pending_orders": len(self._pending_orders),
        }

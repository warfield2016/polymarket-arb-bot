"""
Polymarket Up/Down Arbitrage Bot

Main entry point that orchestrates all components:
- Binance WebSocket feed for real-time CEX prices
- Polymarket WebSocket feed for contract prices
- Up/Down market scanner for market discovery
- Arbitrage engine for signal generation
- Order manager for execution
- Position tracker for PnL management
"""

import asyncio
import argparse
import signal
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

# Add project root to path
project_root = Path(__file__).parent
sys.path.insert(0, str(project_root))

from config import settings
from utils.logger import setup_logger, get_logger
from utils.metrics import MetricsTracker, TradeRecord
from feeds.binance_feed import BinanceFeed
from feeds.polymarket_feed import PolymarketFeed
from markets.updown_scanner import UpDownScanner
from strategy.arbitrage_engine import ArbitrageEngine, Signal
from execution.order_manager import OrderManager
from execution.position_tracker import PositionTracker


class ArbBot:
    """
    Main bot orchestrator.
    
    Coordinates all components and manages the main event loop.
    """
    
    def __init__(self, paper_mode: bool = True, log_level: str = "INFO"):
        # Override settings if needed
        if not paper_mode:
            settings.trading.paper_mode = False
        
        # Set up logging
        log_dir = project_root / "logs"
        import logging
        level = getattr(logging, log_level.upper(), logging.INFO)
        self.logger = setup_logger("arb_bot", level=level, log_dir=log_dir)
        
        # Initialize components
        self.binance_feed = BinanceFeed()
        self.polymarket_feed = PolymarketFeed()
        self.scanner = UpDownScanner()
        self.engine = ArbitrageEngine()
        self.order_manager = OrderManager(paper_mode=paper_mode)
        self.position_tracker = PositionTracker()
        self.metrics = MetricsTracker()
        
        # Markets already traded, so each 15-minute window is entered at most once
        self._traded_markets: set[str] = set()
        self._trade_index: dict[str, int] = {}
        
        # Control flags
        self._running = False
        self._shutdown_event = asyncio.Event()
        
        # Wire up callbacks
        self._setup_callbacks()
    
    def _setup_callbacks(self) -> None:
        """Connect component callbacks."""
        # Binance -> Arbitrage Engine
        self.binance_feed.on_price_update(self.engine.on_binance_update)
        
        # Polymarket -> Arbitrage Engine + Position Tracker
        def on_poly_update(price):
            self.engine.on_polymarket_update(price)
            self.position_tracker.update_price(price.token_id, price.mid)
        
        self.polymarket_feed.on_price_update(on_poly_update)
        
        # Arbitrage Engine -> Order Execution
        self.engine.on_signal(self._handle_signal)
    
    async def _handle_signal(self, signal: Signal) -> None:
        """Handle trading signal from arbitrage engine."""
        # Check if trading is allowed
        if not self.position_tracker.is_trading_allowed:
            self.logger.debug("Trading not allowed - skipping signal")
            return
        
        # Claim the market before awaiting so concurrent signals cannot double-enter
        if signal.market.market_id in self._traded_markets:
            return
        self._traded_markets.add(signal.market.market_id)
        
        start_time = time.time()
        result = await self.order_manager.execute_signal(signal)
        latency_ms = (time.time() - start_time) * 1000
        
        if result.success:
            # Add position
            position = self.position_tracker.add_position(
                market=signal.market,
                token_id=signal.token_id,
                token_type=signal.token_type,
                entry_price=result.fill_price,
                size_usdc=signal.suggested_size,
                is_paper=result.is_paper,
            )
            
            if position is None:
                return
            
            # Record trade metrics
            trade = TradeRecord(
                timestamp=datetime.now(),
                market_id=signal.market.market_id,
                side=signal.signal_type.value,
                token=signal.token_type,
                size=signal.suggested_size,
                price=result.fill_price,
                fair_value=signal.fair_value,
                edge=signal.edge,
                latency_ms=latency_ms,
                is_paper=result.is_paper,
            )
            self._trade_index[position.position_id] = len(self.metrics.trades)
            self.metrics.record_trade(trade)
        else:
            self._traded_markets.discard(signal.market.market_id)
    
    async def _scan_markets_loop(self) -> None:
        """Periodically scan for new Up/Down markets."""
        while self._running:
            try:
                markets = await self.scanner.scan()
                
                if markets:
                    # Update arbitrage engine with new markets
                    self.engine.update_markets(markets)
                    
                    # Keep the feed on live markets and open positions only
                    keep = {t for m in markets for t in (m.yes_token_id, m.no_token_id)}
                    keep |= {p.token_id for p in self.position_tracker.get_open_positions()}
                    self.polymarket_feed.replace_tokens(keep)
                    
                    for market in markets:
                        self.polymarket_feed.subscribe_market(
                            yes_token_id=market.yes_token_id,
                            no_token_id=market.no_token_id,
                            market_id=market.market_id,
                        )
                    
                    self.logger.info(f"Monitoring {len(markets)} tradeable markets")
                
            except Exception as e:
                self.logger.error(f"Market scan error: {e}")
            
            # Wait before next scan
            await asyncio.sleep(30)
    
    async def _expiration_check_loop(self) -> None:
        """Check for expiring positions and handle settlement."""
        while self._running:
            try:
                # Get positions expiring soon
                expiring = self.position_tracker.get_expiring_positions(
                    threshold_seconds=0
                )
                
                for position in expiring:
                    # Get current price from Binance
                    if position.asset == "BTC":
                        cex_price = self.binance_feed.get_btc_price()
                    else:
                        cex_price = self.binance_feed.get_eth_price()
                    
                    if cex_price:
                        # Determine if position won
                        if position.direction == "UP":
                            won = cex_price > position.strike_price
                        else:
                            won = cex_price < position.strike_price
                        
                        # Adjust for token type (NO token wins when YES loses)
                        if position.token_type == "NO":
                            won = not won
                        
                        # Expire position
                        pnl = self.position_tracker.expire_position(
                            position.position_id, won
                        )
                        
                        if pnl is not None:
                            # Update metrics
                            self.metrics.record_pnl(self._trade_index[position.position_id], pnl)
                
            except Exception as e:
                self.logger.error(f"Expiration check error: {e}")
            
            await asyncio.sleep(5)
    
    async def _status_report_loop(self) -> None:
        """Periodically log status report."""
        while self._running:
            await asyncio.sleep(60)  # Every minute
            
            try:
                self.logger.info("-" * 50)
                self.logger.info("STATUS REPORT")
                
                # Positions
                pos_summary = self.position_tracker.get_summary()
                self.logger.info(
                    f"Positions: {pos_summary['open_positions']} open | "
                    f"Daily PnL: {pos_summary['daily_pnl']}"
                )
                
                # Metrics
                metrics = self.metrics.get_summary()
                self.logger.info(
                    f"Trades: {metrics['total_trades']} | "
                    f"Win Rate: {metrics['win_rate']} | "
                    f"Avg Latency: {metrics['avg_latency_ms']}"
                )
                
                # Prices
                btc = self.binance_feed.get_btc_price()
                eth = self.binance_feed.get_eth_price()
                self.logger.info(
                    f"BTC: ${btc:,.0f} | ETH: ${eth:,.0f}" if btc and eth else "Prices: waiting for feed",
                )
                
                self.logger.info("-" * 50)
                
            except Exception as e:
                self.logger.error(f"Status report error: {e}")
    
    async def start(self) -> None:
        """Start the bot."""
        self.logger.info("=" * 60)
        self.logger.info("POLYMARKET UP/DOWN ARBITRAGE BOT")
        self.logger.info("=" * 60)
        self.logger.info(f"Mode: {'PAPER TRADING' if settings.trading.paper_mode else 'LIVE'}")
        self.logger.info(f"Position Size: ${settings.trading.position_size}")
        self.logger.info(f"Min Edge: {settings.trading.min_edge_threshold:.1%}")
        self.logger.info(f"Max Positions: {settings.trading.max_concurrent_positions}")
        self.logger.info("=" * 60)
        
        self._running = True
        
        # Initialize order manager
        await self.order_manager.initialize()
        
        # Start all tasks
        tasks = [
            asyncio.create_task(self.binance_feed.start()),
            asyncio.create_task(self.polymarket_feed.start()),
            asyncio.create_task(self._scan_markets_loop()),
            asyncio.create_task(self._expiration_check_loop()),
            asyncio.create_task(self._status_report_loop()),
        ]
        
        self.logger.info("Bot started - press Ctrl+C to stop")
        
        # Wait for shutdown
        try:
            await self._shutdown_event.wait()
        except asyncio.CancelledError:
            pass
        
        # Cleanup
        self.logger.info("Shutting down...")
        self._running = False
        
        for task in tasks:
            task.cancel()
        
        await self.binance_feed.stop()
        await self.polymarket_feed.stop()
        
        # Final report
        self.metrics.print_summary()
        
        # Export trades
        export_path = project_root / "logs" / f"trades_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        self.metrics.export_to_csv(export_path)
        
        self.logger.info("Bot stopped")
    
    def stop(self) -> None:
        """Signal the bot to stop."""
        self._shutdown_event.set()


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description="Polymarket Up/Down Arbitrage Bot"
    )
    parser.add_argument(
        "--paper-trade",
        action="store_true",
        default=True,
        help="Run in paper trading mode (default: True)",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Run in live trading mode (requires wallet config)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging level",
    )
    
    args = parser.parse_args()
    
    # Determine mode
    paper_mode = not args.live
    
    # Create bot
    bot = ArbBot(paper_mode=paper_mode, log_level=args.log_level)
    
    # Handle shutdown signals
    def shutdown_handler(sig, frame):
        print("\nShutdown requested...")
        bot.stop()
    
    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGTERM, shutdown_handler)
    
    # Run bot
    try:
        asyncio.run(bot.start())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

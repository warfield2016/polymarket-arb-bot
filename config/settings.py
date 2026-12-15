"""
Configuration settings for the Polymarket Up/Down Arbitrage Bot.
Loads environment variables and provides typed configuration access.
"""

import os
from dataclasses import dataclass
from dotenv import load_dotenv
from pathlib import Path

# Load .env file from project root
env_path = Path(__file__).parent.parent / ".env"
load_dotenv(env_path)


@dataclass
class WalletConfig:
    """Polymarket wallet configuration."""
    private_key: str
    funder_address: str
    chain_id: int = 137  # Polygon mainnet


@dataclass
class TradingConfig:
    """Trading parameters."""
    position_size: float  # USDC per trade
    max_concurrent_positions: int
    daily_loss_limit: float
    min_edge_threshold: float  # Minimum edge to trigger trade (e.g., 0.05 = 5%)
    min_time_to_expiry: int = 60  # Minimum seconds before expiry to enter
    max_time_to_expiry: int = 600  # Maximum seconds from expiry to consider
    paper_mode: bool = True


@dataclass
class FeedConfig:
    """Data feed configuration."""
    binance_ws_url: str = "wss://stream.binance.com:9443/ws"
    polymarket_ws_url: str = "wss://ws-subscriptions-clob.polymarket.com/ws"
    polymarket_clob_url: str = "https://clob.polymarket.com"
    polymarket_gamma_url: str = "https://gamma-api.polymarket.com"
    reconnect_delay: float = 1.0  # Initial reconnect delay in seconds
    max_reconnect_delay: float = 60.0  # Maximum reconnect delay


@dataclass
class Settings:
    """Main settings container."""
    wallet: WalletConfig
    trading: TradingConfig
    feeds: FeedConfig


def load_settings() -> Settings:
    """Load settings from environment variables."""
    
    # Wallet config
    private_key = os.getenv("PRIVATE_KEY", "")
    funder_address = os.getenv("FUNDER_ADDRESS", "")
    
    if not private_key or not funder_address:
        print("WARNING: Wallet credentials not set. Running in read-only mode.")
    
    wallet = WalletConfig(
        private_key=private_key,
        funder_address=funder_address,
    )
    
    # Trading config
    trading = TradingConfig(
        position_size=float(os.getenv("POSITION_SIZE", "100")),
        max_concurrent_positions=int(os.getenv("MAX_CONCURRENT_POSITIONS", "5")),
        daily_loss_limit=float(os.getenv("DAILY_LOSS_LIMIT", "1000")),
        min_edge_threshold=float(os.getenv("MIN_EDGE_THRESHOLD", "0.05")),
        paper_mode=os.getenv("TRADING_MODE", "paper").lower() == "paper",
    )
    
    # Feed config
    feeds = FeedConfig()
    
    return Settings(wallet=wallet, trading=trading, feeds=feeds)


# Global settings instance
settings = load_settings()

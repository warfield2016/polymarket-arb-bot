import asyncio
import json
import math
from datetime import datetime, timedelta, timezone

import pytest

from config import settings
from feeds.binance_feed import PriceUpdate
from feeds.polymarket_feed import PolymarketFeed
from main import ArbBot
from markets.updown_scanner import UpDownScanner
from strategy.arbitrage_engine import ArbitrageEngine
from strategy.fair_value import FairValueCalculator


def gamma_event(minutes_left=5, strike=95_000.0, fee_rate=0.05):
    end = datetime.now(timezone.utc) + timedelta(minutes=minutes_left)
    iso = lambda t: t.isoformat().replace("+00:00", "Z")
    market = {
        "id": "1",
        "conditionId": "0xabc",
        "question": "Bitcoin Up or Down",
        "clobTokenIds": json.dumps(["down-token", "up-token"]),
        "outcomes": json.dumps(["Down", "Up"]),
        "endDate": iso(end),
        "eventStartTime": iso(end - timedelta(minutes=15)),
        "feesEnabled": True,
        "feeSchedule": {"rate": fee_rate, "exponent": 1},
        "volume": None,
    }
    return market, {"slug": "btc-updown-15m-1", "eventMetadata": {"priceToBeat": strike} if strike else None}


def make_market(**kwargs):
    data, event = gamma_event(**kwargs)
    return UpDownScanner.parse_market(data, "btc", event)


def book(token, bids, asks):
    levels = lambda prices: [{"price": str(p), "size": "100"} for p in prices]
    return json.dumps([{"event_type": "book", "asset_id": token, "bids": levels(bids), "asks": levels(asks)}])


def binance(price):
    return PriceUpdate(symbol="btcusdt", price=price, timestamp_ms=0, local_timestamp_ms=0)


def test_parse_market_matches_tokens_to_outcomes():
    market = make_market()
    assert (market.yes_token_id, market.no_token_id) == ("up-token", "down-token")
    assert market.strike_price == 95_000
    assert market.is_tradeable


def test_market_without_opening_price_is_skipped():
    assert make_market(strike=None) is None


def test_taker_fee_peaks_at_even_odds():
    market = make_market()
    assert market.taker_fee(0.5) == pytest.approx(0.0125)
    assert market.taker_fee(0.9) < market.taker_fee(0.5)


def test_feed_uses_best_levels_regardless_of_order():
    feed = PolymarketFeed()
    feed.subscribe("t")
    asyncio.run(feed._handle_message(book("t", [0.01, 0.40, 0.44], [0.99, 0.60, 0.46]), 0))
    quote = feed.get_price("t")
    assert (quote.bid, quote.ask) == (0.44, 0.46)

    change = {"event_type": "price_change", "price_changes": [{"asset_id": "t", "best_bid": "0.45", "best_ask": "0.47"}]}
    asyncio.run(feed._handle_message(json.dumps(change), 0))
    assert feed.get_price("t").ask == 0.47
    asyncio.run(feed._handle_message("PONG", 0))


def test_fair_value_is_symmetric_and_moves_with_spot():
    calc = FairValueCalculator()
    fv = lambda spot, direction="UP": calc.calculate_fair_value("BTC", direction, spot, 95_000, 300)
    assert fv(95_000) == pytest.approx(0.5, abs=0.01)
    assert fv(94_900) < fv(95_000) < fv(95_100)
    assert fv(95_100) + fv(95_100, "DOWN") == pytest.approx(1)


def test_volatility_does_not_depend_on_update_frequency():
    def estimate(updates_per_second):
        calc = FairValueCalculator()
        for i in range(200 * updates_per_second):
            t = i / updates_per_second
            calc.update_price("BTC", 95_000 * math.exp(0.0001 * (int(t) % 2)), now=t)
        return calc.get_volatility("BTC")

    assert estimate(50) == pytest.approx(estimate(1), rel=0.02)


def run_engine(up_ask, spot=95_200, fee_rate=0.05):
    engine, signals = ArbitrageEngine(min_edge=0.05), []
    engine.on_signal(signals.append)
    engine.update_markets([make_market(fee_rate=fee_rate)])
    feed = PolymarketFeed()
    feed.on_price_update(engine.on_polymarket_update)
    feed.subscribe("up-token")
    asyncio.run(feed._handle_message(book("up-token", [0.01], [up_ask]), 0))
    engine.on_binance_update(binance(spot))
    return signals


def test_engine_buys_underpriced_side():
    (signal,) = run_engine(up_ask=0.50)
    assert signal.token_type == "YES"
    assert signal.edge == pytest.approx(signal.fair_value - 0.50 - 0.0125)


def test_engine_measures_edge_against_the_ask():
    # The mid is about 0.5, which looks cheap, but nobody sells below 0.99.
    assert run_engine(up_ask=0.99) == []


def test_fees_can_remove_the_edge():
    fair = run_engine(up_ask=0.50, fee_rate=0)[0].fair_value
    ask = round(fair - 0.055, 4)
    assert run_engine(up_ask=ask, fee_rate=0)
    assert not run_engine(up_ask=ask, fee_rate=0.05)


def test_paper_trade_enters_once_and_settles():
    async def scenario():
        bot = ArbBot(paper_mode=True)
        market = make_market()
        bot.engine.update_markets([market])
        bot.polymarket_feed.subscribe_market(market.yes_token_id, market.no_token_id, market.market_id)
        bot.engine.on_binance_update(binance(95_300))
        for _ in range(3):
            await bot.polymarket_feed._handle_message(book("up-token", [0.48], [0.50]), 0)
            bot.engine._last_signal_time.clear()
        await asyncio.sleep(0.1)
        return bot

    assert settings.trading.paper_mode
    bot = asyncio.run(scenario())
    (position,) = bot.position_tracker.get_open_positions()
    assert position.is_paper
    assert position.entry_price > 0.50  # slippage and fee included
    pnl = bot.position_tracker.expire_position(position.position_id, won=True)
    assert pnl == pytest.approx((1 - position.entry_price) * position.shares)

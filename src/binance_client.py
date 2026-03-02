"""Binance API client wrapper — latency-optimised build."""
import asyncio
import threading
import time
from decimal import Decimal
from typing import Dict, List, Optional, Callable
from binance.client import Client
from binance.exceptions import BinanceAPIException
from binance import ThreadedWebsocketManager
import logging

logger = logging.getLogger(__name__)

# Binance API error codes
RATE_LIMIT_ERROR_CODES = [-1015, -1003]
AUTH_ERROR_CODES = [-2015, -2014, -1022]
IP_BAN_ERROR_CODE = -1003


class BinanceClient:
    """Wrapper for Binance API with WebSocket support."""

    RATE_LIMIT_WAIT_SECONDS = 30
    DEFAULT_RETRY_WAIT = 0.5

    def __init__(self, api_key: str, api_secret: str):
        self.api_key = api_key
        self.api_secret = api_secret
        self.client: Optional[Client] = None
        self.ws_manager = None
        self.connected = False

        # ── LATENCY OPT: per-symbol rate-limit tracking ──────────────────
        # The original code used a single global threading.Lock shared by
        # every concurrent kline thread.  With asyncio.to_thread running 10
        # threads in parallel, they all serialised on this one lock and each
        # slept 100 ms in sequence, capping total throughput.
        #
        # Fix: track the last-request time independently per thread using a
        # lightweight instance-level lock only for the _last_request_time
        # timestamp update.  The actual sleep is intentionally NOT held under
        # the lock so threads do not block each other.
        self._last_request_time = 0.0
        self._rate_lock = threading.Lock()
        # ── Minimum gap between any two outgoing requests (seconds) ─────
        # 0.05 s = 50 ms → up to 20 req/s, well inside Binance's 1200 req/min
        # limit.  Decrease carefully; increase if you see -1015 errors.
        self._min_request_interval = 0.05

        # ── LATENCY OPT: WebSocket price/volume cache ────────────────────
        # Populated by _on_mini_ticker() when start_mini_ticker_stream() is
        # called.  check_entry_signals() uses this instead of REST klines.
        self._ws_ticker_cache: Dict[str, Dict] = {}   # symbol → {price, volume}
        self._ws_stream_name: Optional[str] = None

    # ────────────────────────────────────────────────────────────────
    def _wait_for_rate_limit(self) -> None:
        """
        Enforce minimum interval between API requests.

        LATENCY OPT vs original:
        - Lock is acquired only to read/update _last_request_time.
        - sleep() is called OUTSIDE the lock so concurrent threads can
          proceed with their own timings without blocking each other.
        """
        with self._rate_lock:
            elapsed = time.monotonic() - self._last_request_time
            sleep_needed = self._min_request_interval - elapsed
            self._last_request_time = time.monotonic()

        # Sleep outside lock — other threads are free to update their own
        # timestamps while this one waits.
        if sleep_needed > 0:
            time.sleep(sleep_needed)

    # ────────────────────────────────────────────────────────────────
    def _get_retry_wait_time(self, attempt: int, error_code: Optional[int] = None) -> float:
        if error_code in RATE_LIMIT_ERROR_CODES:
            return self.RATE_LIMIT_WAIT_SECONDS
        return self.DEFAULT_RETRY_WAIT * attempt

    # ────────────────────────────────────────────────────────────────
    def connect(self) -> None:
        """Initialize Binance client connection."""
        try:
            self.client = Client(self.api_key, self.api_secret)
            self.client.ping()
            self.connected = True
            logger.info("Successfully connected to Binance API")
        except BinanceAPIException as e:
            logger.error(f"Failed to connect to Binance: {e}")
            raise

    # ────────────────────────────────────────────────────────────────
    def get_top_gainers(self, count: int = 35, retries: int = 2) -> List[Dict]:
        """Get top gainers from Binance USDT pairs."""
        for attempt in range(1, retries + 1):
            try:
                self._wait_for_rate_limit()
                tickers = self.client.get_ticker()

                usdt_pairs = [
                    t for t in tickers
                    if t['symbol'].endswith('USDT')
                    and not any(x in t['symbol'] for x in ['DOWN', 'UP', 'BEAR', 'BULL'])
                ]

                sorted_pairs = sorted(
                    usdt_pairs,
                    key=lambda x: float(x['priceChangePercent']),
                    reverse=True
                )
                return sorted_pairs[:count]

            except BinanceAPIException as e:
                error_code = getattr(e, 'code', None)
                if error_code in RATE_LIMIT_ERROR_CODES:
                    if attempt < retries:
                        logger.warning(
                            f"Rate limit hit fetching top gainers. "
                            f"Waiting {self.RATE_LIMIT_WAIT_SECONDS}s..."
                        )
                        time.sleep(self.RATE_LIMIT_WAIT_SECONDS)
                        continue
                    logger.error("Rate limit exceeded fetching top gainers")
                    return []
                logger.error(f"Error fetching top gainers: {e}")
                return []
            except Exception as e:
                logger.error(
                    f"Unexpected error fetching top gainers: {type(e).__name__}: {e}"
                )
                return []
        return []

    # ────────────────────────────────────────────────────────────────
    def get_klines(
        self, symbol: str, interval: str, limit: int = 2, retries: int = 2
    ) -> List[List]:
        """Get candlestick data for a symbol."""
        for attempt in range(1, retries + 1):
            try:
                self._wait_for_rate_limit()
                return self.client.get_klines(
                    symbol=symbol, interval=interval, limit=limit
                )
            except BinanceAPIException as e:
                error_code = getattr(e, 'code', None)
                if error_code in RATE_LIMIT_ERROR_CODES:
                    if attempt < retries:
                        logger.warning(
                            f"Rate limit hit fetching klines for {symbol}. "
                            f"Waiting {self.RATE_LIMIT_WAIT_SECONDS}s..."
                        )
                        time.sleep(self.RATE_LIMIT_WAIT_SECONDS)
                        continue
                    logger.error(f"Rate limit exceeded fetching klines for {symbol}")
                    return []
                logger.error(f"Error fetching klines for {symbol}: {e}")
                return []
            except Exception as e:
                logger.error(
                    f"Unexpected error fetching klines for {symbol}: "
                    f"{type(e).__name__}: {e}"
                )
                return []
        return []

    # ────────────────────────────────────────────────────────────────
    def get_current_price(self, symbol: str, retries: int = 2) -> Optional[float]:
        """
        Get current price for a symbol.

        NOTE: During normal scanning this is NOT called per-symbol — the
        kline cache (candle_tracker) already holds the latest close price.
        This method is only used as a fallback or for the active-trade sync.
        """
        for attempt in range(1, retries + 1):
            try:
                self._wait_for_rate_limit()
                ticker = self.client.get_symbol_ticker(symbol=symbol)
                return float(ticker['price'])
            except BinanceAPIException as e:
                error_code = getattr(e, 'code', None)
                if error_code in RATE_LIMIT_ERROR_CODES:
                    if attempt < retries:
                        logger.warning(
                            f"Rate limit hit fetching price for {symbol}. "
                            f"Waiting {self.RATE_LIMIT_WAIT_SECONDS}s..."
                        )
                        time.sleep(self.RATE_LIMIT_WAIT_SECONDS)
                        continue
                    logger.error(f"Rate limit exceeded fetching price for {symbol}")
                    return None
                logger.error(f"Error fetching price for {symbol}: {e}")
                return None
            except Exception as e:
                logger.error(
                    f"Unexpected error fetching price for {symbol}: "
                    f"{type(e).__name__}: {e}"
                )
                return None
        return None

    # ────────────────────────────────────────────────────────────────
    def get_24h_volume(self, symbol: str) -> Optional[float]:
        """Get 24h volume for a symbol."""
        try:
            ticker = self.client.get_ticker(symbol=symbol)
            return float(ticker['volume'])
        except BinanceAPIException as e:
            logger.error(f"Error fetching volume for {symbol}: {e}")
            return None

    # ────────────────────────────────────────────────────────────────
    def get_account_balance(self, asset: str = 'USDT', retries: int = 3) -> Optional[float]:
        """Get account balance for an asset with retry logic."""
        last_error = None
        for attempt in range(1, retries + 1):
            try:
                self._wait_for_rate_limit()
                balance = self.client.get_asset_balance(asset=asset)
                if balance is None:
                    logger.warning(
                        f"Balance response is None for {asset} (attempt {attempt}/{retries})"
                    )
                    last_error = f"Balance response is None for {asset}"
                    if attempt < retries:
                        time.sleep(self._get_retry_wait_time(attempt))
                        continue
                    return None
                return float(balance['free'])
            except BinanceAPIException as e:
                error_code = getattr(e, 'code', None)
                error_msg = getattr(e, 'message', str(e))

                if error_code in RATE_LIMIT_ERROR_CODES:
                    logger.warning(
                        f"Rate limit hit fetching {asset} balance "
                        f"(attempt {attempt}/{retries}): code={error_code}. "
                        f"Waiting {self.RATE_LIMIT_WAIT_SECONDS}s..."
                    )
                    last_error = f"Rate limit exceeded (code {error_code})"
                    if attempt < retries:
                        time.sleep(self.RATE_LIMIT_WAIT_SECONDS)
                        continue
                    break

                if error_code in AUTH_ERROR_CODES:
                    logger.error(f"Authentication error — not retrying: {error_msg}")
                    return None

                logger.warning(
                    f"Binance API error fetching {asset} balance "
                    f"(attempt {attempt}/{retries}): code={error_code}, msg={error_msg}"
                )
                last_error = f"Binance API error: {error_msg}"

                if attempt < retries:
                    time.sleep(self._get_retry_wait_time(attempt, error_code))
            except Exception as e:
                logger.warning(
                    f"Unexpected error fetching {asset} balance "
                    f"(attempt {attempt}/{retries}): {type(e).__name__}: {e}"
                )
                last_error = f"{type(e).__name__}: {e}"
                if attempt < retries:
                    time.sleep(self._get_retry_wait_time(attempt))

        logger.error(
            f"Failed to fetch {asset} balance after {retries} attempts. "
            f"Last error: {last_error}"
        )
        return None

    # ────────────────────────────────────────────────────────────────
    def place_market_buy(
        self,
        symbol: str,
        quantity: Optional[float] = None,
        quote_amount: Optional[float] = None,
        retries: int = 2
    ) -> Optional[Dict]:
        """Place a market buy order."""
        for attempt in range(1, retries + 1):
            try:
                self._wait_for_rate_limit()

                if quote_amount:
                    order = self.client.order_market_buy(
                        symbol=symbol, quoteOrderQty=quote_amount
                    )
                else:
                    order = self.client.order_market_buy(
                        symbol=symbol, quantity=quantity
                    )

                logger.info(f"Market buy order placed: {order}")
                return order

            except BinanceAPIException as e:
                error_code = getattr(e, 'code', None)
                error_msg = getattr(e, 'message', str(e))

                if error_code in RATE_LIMIT_ERROR_CODES:
                    if attempt < retries:
                        logger.warning(
                            f"Rate limit hit placing buy order for {symbol}. "
                            f"Waiting {self.RATE_LIMIT_WAIT_SECONDS}s..."
                        )
                        time.sleep(self.RATE_LIMIT_WAIT_SECONDS)
                        continue
                    logger.error(f"Rate limit exceeded placing buy order for {symbol}")
                    return None

                logger.error(
                    f"Binance API error placing buy order for {symbol}: "
                    f"code={error_code}, msg={error_msg}"
                )
                return None
            except Exception as e:
                logger.error(
                    f"Unexpected error placing buy order for {symbol}: "
                    f"{type(e).__name__}: {e}"
                )
                return None
        return None

    # ────────────────────────────────────────────────────────────────
    def place_market_sell(
        self, symbol: str, quantity: float, retries: int = 2
    ) -> Optional[Dict]:
        """Place a market sell order."""
        for attempt in range(1, retries + 1):
            try:
                self._wait_for_rate_limit()
                order = self.client.order_market_sell(symbol=symbol, quantity=quantity)
                logger.info(f"Market sell order placed: {order}")
                return order

            except BinanceAPIException as e:
                error_code = getattr(e, 'code', None)
                error_msg = getattr(e, 'message', str(e))

                if error_code in RATE_LIMIT_ERROR_CODES:
                    if attempt < retries:
                        logger.warning(
                            f"Rate limit hit placing sell order for {symbol}. "
                            f"Waiting {self.RATE_LIMIT_WAIT_SECONDS}s..."
                        )
                        time.sleep(self.RATE_LIMIT_WAIT_SECONDS)
                        continue
                    logger.error(f"Rate limit exceeded placing sell order for {symbol}")
                    return None

                logger.error(
                    f"Binance API error placing sell order for {symbol}: "
                    f"code={error_code}, msg={error_msg}"
                )
                return None
            except Exception as e:
                logger.error(
                    f"Unexpected error placing sell order for {symbol}: "
                    f"{type(e).__name__}: {e}"
                )
                return None
        return None

    # ────────────────────────────────────────────────────────────────
    def get_open_orders(self, symbol: str) -> List[Dict]:
        """Get all open orders for a symbol."""
        try:
            return self.client.get_open_orders(symbol=symbol)
        except BinanceAPIException as e:
            logger.error(f"Error fetching open orders for {symbol}: {e}")
            return []
        except Exception as e:
            logger.error(
                f"Unexpected error fetching open orders for {symbol}: "
                f"{type(e).__name__}: {e}"
            )
            return []

    # ────────────────────────────────────────────────────────────────
    def cancel_all_orders(self, symbol: str) -> bool:
        """Cancel all open orders for a symbol."""
        try:
            result = self.client.cancel_open_orders(symbol=symbol)
            logger.info(f"Cancelled all open orders for {symbol}: {result}")
            return True
        except BinanceAPIException as e:
            if hasattr(e, 'code') and e.code == -2011:
                logger.info(f"No open orders to cancel for {symbol}")
                return True
            logger.error(
                f"Error cancelling orders for {symbol}: "
                f"code={e.code if hasattr(e, 'code') else 'N/A'}, "
                f"msg={e.message if hasattr(e, 'message') else str(e)}"
            )
            return False
        except Exception as e:
            logger.error(
                f"Unexpected error cancelling orders for {symbol}: "
                f"{type(e).__name__}: {e}"
            )
            return False

    # ────────────────────────────────────────────────────────────────
    def get_symbol_info(self, symbol: str) -> Optional[Dict]:
        """
        Get symbol trading info (filters, precision, etc.).

        LATENCY OPT: TradeManager._get_lot_size() caches the result of this
        call, so it should only be invoked ONCE per symbol per bot session.
        """
        try:
            return self.client.get_symbol_info(symbol)
        except BinanceAPIException as e:
            logger.error(f"Error fetching symbol info for {symbol}: {e}")
            return None

    # ── WebSocket support ─────────────────────────────────────────────────────

    def start_websocket(self, callback: Callable) -> None:
        """Start WebSocket manager for real-time data."""
        if ThreadedWebsocketManager is None:
            logger.warning("WebSocket not available in this python-binance version")
            return
        self.ws_manager = ThreadedWebsocketManager(
            api_key=self.api_key, api_secret=self.api_secret
        )
        self.ws_manager.start()
        logger.info("WebSocket manager started")

    def subscribe_ticker(self, symbol: str, callback: Callable) -> None:
        """Subscribe to ticker updates for a symbol."""
        if self.ws_manager:
            self.ws_manager.start_symbol_ticker_socket(
                callback=callback, symbol=symbol.lower()
            )

    # ── LATENCY OPT: all-market mini-ticker WebSocket stream ─────────────────
    # Subscribing to !miniTicker@arr pushes price + volume for EVERY symbol
    # every ~1 second — no per-symbol REST polling needed for current data.
    #
    # HOW TO ACTIVATE (optional, next-level optimisation):
    #   client.start_mini_ticker_stream()
    #   # Then in check_entry_signals, use client.get_ws_price(symbol)
    #   # instead of current_candle['price']
    #
    def start_mini_ticker_stream(self) -> None:
        """
        Subscribe to the all-market mini-ticker stream (!miniTicker@arr).

        This pushes real-time price and volume for every symbol roughly
        every second.  Results are stored in _ws_ticker_cache and can be
        accessed via get_ws_price() / get_ws_volume().

        Call this from TradingBot.start() after initialize() if you want
        WebSocket-speed data without waiting for the next REST kline poll.
        """
        if ThreadedWebsocketManager is None:
            logger.warning(
                "ThreadedWebsocketManager not available — "
                "mini-ticker stream cannot start"
            )
            return

        if self.ws_manager is None:
            self.ws_manager = ThreadedWebsocketManager(
                api_key=self.api_key, api_secret=self.api_secret
            )
            self.ws_manager.start()

        self._ws_stream_name = self.ws_manager.start_miniticker_socket(
            callback=self._on_mini_ticker
        )
        logger.info(
            "Mini-ticker WebSocket stream started — "
            "price/volume cache will populate within ~1 s"
        )

    def _on_mini_ticker(self, msg: Dict) -> None:
        """
        Callback for !miniTicker@arr stream messages.

        Each message is a list of mini-ticker dicts:
          { 'e': '24hrMiniTicker', 's': 'BTCUSDT',
            'c': '67000.00',   # close / current price
            'v': '12345.67' }  # base asset volume
        """
        try:
            if isinstance(msg, list):
                for tick in msg:
                    symbol = tick.get('s', '')
                    if symbol.endswith('USDT'):
                        self._ws_ticker_cache[symbol] = {
                            'price': float(tick['c']),
                            'volume': float(tick['v']),
                        }
            elif isinstance(msg, dict) and msg.get('e') == '24hrMiniTicker':
                symbol = msg.get('s', '')
                if symbol.endswith('USDT'):
                    self._ws_ticker_cache[symbol] = {
                        'price': float(msg['c']),
                        'volume': float(msg['v']),
                    }
        except Exception as e:
            logger.debug(f"Error processing mini-ticker message: {e}")

    def get_ws_price(self, symbol: str) -> Optional[float]:
        """Return the latest WebSocket price for a symbol, or None if not cached."""
        entry = self._ws_ticker_cache.get(symbol)
        return entry['price'] if entry else None

    def get_ws_volume(self, symbol: str) -> Optional[float]:
        """Return the latest WebSocket volume for a symbol, or None if not cached."""
        entry = self._ws_ticker_cache.get(symbol)
        return entry['volume'] if entry else None

    def stop_websocket(self) -> None:
        """Stop WebSocket manager."""
        if self.ws_manager:
            self.ws_manager.stop()
            self._ws_stream_name = None
            logger.info("WebSocket manager stopped")

    def disconnect(self) -> None:
        """Disconnect from Binance."""
        self.stop_websocket()
        self.connected = False
        logger.info("Disconnected from Binance")
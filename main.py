"""BTC 1-minute scalp bot for the make.fun bars-replay/v1 race.

Strategy (long only, paper USDC, one asset CBBTC):

  * Core: build a long position in 100 USDC clips, one clip per bar, up to
    8 clips (800 USDC). Clips keep every fill cheap: a 100 USDC clip pays
    ~7 bps one way (4 fee + 2 slippage + ~1 impact) instead of ~14 bps for
    a full-size fill, so the bot can trade often without bleeding.
  * Band: the position floats between 6 and 10 clips. A 1-bar momentum
    signal rotates one clip at a time: buy a clip when the last 1-minute
    return is over +5 bps and the close sits above its 15-bar EMA, sell a
    clip when the last return is under -5 bps. A 12-bar cooldown keeps the
    rotation from churning on noise.
  * Pace: the race needs at least 20 filled orders, so every 20 bars the
    bot checks its filled-order count against the pace for 30 fills over
    240 bars; if it is behind, it forces one clip rotation (sell a clip,
    buy it back on the next bar). The pace target caps at 30 fills, so on
    a long window the bot stops forcing once it is safely past the bar.
  * Every clip is sold at a value of 102 USDC at the latest close, a small
    buffer over the 100 USDC minimum notional; a position worth 110 USDC
    or less is sold whole. Every order caps slippage at 100 bps.

The bot speaks agent-fun/bars-replay/v1 through the vendored shim: the
harness sends hello once, then one batch per closed 1-minute bar, and the
bot answers each batch with exactly one reply carrying its orders. Orders
decided on a bar fill at the next bar's open. The bot is fully
deterministic: fixed float64 EMA updates, no clock, no environment, no
randomness, so two runs on the same bars produce the same action log.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"
# One clip: 100 USDC, the minimum buy notional, in quote units (USDC, 6 dp).
CLIP_QUOTE_UNITS = 100_000_000
# A sell clip is sized to this value at the latest close, a buffer over the
# 100 USDC minimum so a small move never drops it under the floor.
SELL_CLIP_QUOTE_UNITS = 102_000_000
# A position worth no more than this is sold whole instead of clipped.
SELL_ALL_BELOW_QUOTE_UNITS = 110_000_000
# Slippage cap on every order, in bps from the latest close.
MAX_SLIPPAGE_BPS = 100

CORE_CLIPS = 8       # clips held after the build phase
MIN_CLIPS = 6        # floor of the rotation band
MAX_CLIPS = 10       # ceiling of the rotation band
EMA_SPAN = 15        # bars of the trend filter on buys
ROTATE_UP_BPS = 5    # 1-bar return above which a clip is bought
ROTATE_DOWN_BPS = -5  # 1-bar return below which a clip is sold
ROTATE_COOLDOWN = 12  # bars between signal rotations
PACE_EVERY = 20      # bars between pace checks
PACE_TARGET = 30     # fills to aim for over a 240-bar window
PACE_WINDOW = 240    # bars the pace target is spread over


class ScalpBot:
    """State for one run: the closes seen, the EMA, and the clip counts."""

    def __init__(self):
        self.closes = []          # CBBTC closes (raw ints) in bar order
        self.ema = None           # 15-bar EMA of closes, float
        self.clips = 0            # clips currently held (build + rotation)
        self.fills = 0            # filled orders seen so far
        self.last_rotate = -10**9  # seq of the last signal rotation
        self.pending_rebuy = False  # a pace-forced sell awaiting its buy

    def on_bar(self, close):
        """Fold a new closed bar in: append the close, step the EMA."""
        self.closes.append(close)
        if self.ema is None:
            self.ema = float(close)
        else:
            k = 2.0 / (EMA_SPAN + 1)
            self.ema += k * (float(close) - self.ema)

    def one_bar_return_bps(self):
        """The last 1-minute return in bps, from the two latest closes."""
        if len(self.closes) < 2:
            return 0.0
        prev = self.closes[-2]
        if prev == 0:
            return 0.0
        return (self.closes[-1] / prev - 1.0) * 10000.0

    def clip_qty(self, state, value_quote_units):
        """Base units worth value_quote_units at the latest close, rounded up.

        value = qty * price * 10**quote_scale // 10**(qty_scale + price_scale),
        so qty = value * 10**(qty_scale + price_scale - quote_scale) / price.
        Rounding up keeps a sell clip over the minimum notional.
        """
        price = state.close(SYMBOL)
        if price is None or price <= 0:
            return 0
        info = state.symbols[SYMBOL]
        scale = 10 ** (info["qty_scale"] + info["price_scale"]
                       - state.hello["capital"]["quote_scale"])
        return (value_quote_units * scale + price - 1) // price


def on_batch(state, batch):
    bot = on_batch.bot
    orders = []
    # Count the fills this batch reports, so the pace tracks filled orders.
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled":
            bot.fills += 1

    bars = [b for b in batch.get("bars", []) if b.get("symbol") == SYMBOL]
    if not bars or state.warming_up:
        return orders
    bar = bars[-1]
    bot.on_bar(int(bar["c"]))
    close = int(bar["c"])
    ret_bps = bot.one_bar_return_bps()

    # A pace-forced sell is always bought back on the very next bar.
    if bot.pending_rebuy:
        if state.cash >= CLIP_QUOTE_UNITS:
            orders.append({"side": "buy", "symbol": SYMBOL,
                           "notional_quote_units": CLIP_QUOTE_UNITS,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            bot.clips += 1
            bot.pending_rebuy = False
        return orders

    # Build phase: one clip per bar until the core is in place.
    if bot.clips < CORE_CLIPS:
        if state.cash >= CLIP_QUOTE_UNITS:
            orders.append({"side": "buy", "symbol": SYMBOL,
                           "notional_quote_units": CLIP_QUOTE_UNITS,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            bot.clips += 1
        return orders

    def sell_clip():
        """One sell order for a clip, or the whole position if it is small."""
        held = state.positions.get(SYMBOL)
        if held is None or held.qty <= 0:
            return None
        value = state.value(SYMBOL, held.qty)
        if value <= SELL_ALL_BELOW_QUOTE_UNITS:
            return {"side": "sell", "symbol": SYMBOL, "qty": held.qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS}
        qty = bot.clip_qty(state, SELL_CLIP_QUOTE_UNITS)
        if qty <= 0 or qty >= held.qty:
            return {"side": "sell", "symbol": SYMBOL, "qty": held.qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS}
        return {"side": "sell", "symbol": SYMBOL, "qty": qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    # Pace check: force one clip rotation when behind the fill pace.
    bars_seen = state.seq + 1
    if bars_seen % PACE_EVERY == 0:
        target = min(bars_seen * PACE_TARGET // PACE_WINDOW, PACE_TARGET)
        if bot.fills < target - 1:
            if bot.clips > MIN_CLIPS:
                order = sell_clip()
                if order is not None:
                    orders.append(order)
                    bot.clips -= 1
                    bot.pending_rebuy = True
                    bot.last_rotate = state.seq
                    return orders
            elif bot.clips < MAX_CLIPS and state.cash >= CLIP_QUOTE_UNITS:
                orders.append({"side": "buy", "symbol": SYMBOL,
                               "notional_quote_units": CLIP_QUOTE_UNITS,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                bot.clips += 1
                bot.last_rotate = state.seq
                return orders

    # Signal rotation, at most one clip per cooldown window.
    if state.seq - bot.last_rotate < ROTATE_COOLDOWN:
        return orders
    if (ret_bps > ROTATE_UP_BPS and bot.clips < MAX_CLIPS
            and state.cash >= CLIP_QUOTE_UNITS
            and bot.ema is not None and close > bot.ema):
        orders.append({"side": "buy", "symbol": SYMBOL,
                       "notional_quote_units": CLIP_QUOTE_UNITS,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        bot.clips += 1
        bot.last_rotate = state.seq
    elif ret_bps < ROTATE_DOWN_BPS and bot.clips > MIN_CLIPS:
        order = sell_clip()
        if order is not None:
            orders.append(order)
            bot.clips -= 1
            bot.last_rotate = state.seq
    return orders


on_batch.bot = ScalpBot()

makefun_bars.run(on_batch)

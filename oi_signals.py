"""Coinalyze OI + price + funding -> Telegram signal report (4H, crypto only).
Stage 1: scan Binance USDT perps for the biggest 4H OI moves.
Stage 2: re-calculate those coins across ALL exchanges and classify them.
"""
import os
import sys
import time

import requests

API = "https://api.coinalyze.net/v1"
CG = "https://api.coingecko.com/api/v3/coins/markets"
KEY = os.environ["COINALYZE_API_KEY"]
TG_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TG_CHAT = os.environ["TELEGRAM_CHAT_ID"]

# ---- settings ----
CANDIDATES = 20          # coins analysed in stage 2 (plus ALWAYS)
ALWAYS = ["BTC", "ETH"]
MIN_OI_USD = 5_000_000
OI_MOVE = 3.0            # % (price effect removed)
PRICE_MOVE = 1.0         # %
FUNDING_HOT = 0.03       # % : crowded side
CANDLE = 4 * 3600        # comparison window: 4 hours
STEP = 3600              # report runs every hour
DAY = 6 * CANDLE
CVD_MOVE = 5.0           # % of 4H volume: buyers / sellers clearly stronger
TOP_MARKETS = 8          # markets per coin for volume + liquidations (run time)
EXCLUDE = {"XAU", "XAG", "CL", "BZ", "SPY", "QQQ", "SOXL", "SOXS", "KORU",
           "TSLA", "NVDA", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "MSTR",
           "COIN", "CRCL", "HOOD", "INTC", "MU", "SNDK", "SKHYNIX", "SKHY",
           "SAMSUNG", "SPCX", "ANTHROPIC"}


def get(url, params=None, auth=True):
    headers = {"api_key": KEY} if auth else None
    for _ in range(6):
        r = requests.get(url, params=params, headers=headers, timeout=30)
        if r.status_code == 429:
            time.sleep(float(r.headers.get("Retry-After", 60)) + 1)
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"rate limited: {url}")


def batched(path, symbols, **params):
    """20 symbols per request, max 40 symbols per minute."""
    out = []
    for i in range(0, len(symbols), 20):
        part = symbols[i:i + 20]
        out += get(f"{API}/{path}", {"symbols": ",".join(part), **params})
        time.sleep(len(part) * 1.55)
    return out


def base(asset):
    for p in ("1000000", "1000"):
        if asset.startswith(p):
            return asset[len(p):]
    return asset.upper()


def whitelist():
    caps = {}
    for page in (1, 2, 3):
        data = get(CG, {"vs_currency": "usd", "order": "market_cap_desc",
                        "per_page": 250, "page": page}, auth=False)
        for c in data:
            caps.setdefault(c["symbol"].upper(), c.get("market_cap") or 0)
        time.sleep(5)
    return {k: v for k, v in caps.items() if k not in EXCLUDE}


def oi_pairs(symbols, last):
    """symbol -> (previous OI, last OI, OI 24h ago) in USD."""
    data = batched("open-interest-history", symbols, interval="1hour",
                   **{"from": last - DAY, "to": last + STEP - 1},
                   convert_to_usd="true")
    out = {}
    for item in data:
        c = {h["t"]: h["c"] for h in item["history"]}
        if c.get(last - CANDLE) and c.get(last) is not None:
            out[item["symbol"]] = (c[last - CANDLE], c[last], c.get(last - DAY))
    return out


def candles(symbols, last):
    """symbol -> {time: candle} for the last 24h (+1 candle)."""
    data = batched("ohlcv-history", symbols, interval="1hour",
                   **{"from": last - DAY, "to": last + STEP - 1})
    return {i["symbol"]: {h["t"]: h for h in i["history"]} for i in data}


def liquidations(symbols, last):
    """symbol -> USD liquidated (longs + shorts) in the last 24h."""
    data = batched("liquidation-history", symbols, interval="1hour",
                   **{"from": last - DAY + STEP, "to": last + STEP - 1},
                   convert_to_usd="true")
    return {i["symbol"]: sum(h["l"] + h["s"] for h in i["history"]) for i in data}


def long_short(symbols, interval, end):
    """symbol -> (long %, short %) of accounts, latest value before end."""
    data = batched("long-short-ratio-history", symbols, interval=interval,
                   **{"from": end - 3 * 86400, "to": end - 1})
    return {i["symbol"]: (i["history"][-1]["l"], i["history"][-1]["s"])
            for i in data if i["history"]}


def classify(price, oi, funding):
    """oi = OI change with the price effect removed."""
    if oi >= OI_MOVE:
        if price >= PRICE_MOVE:
            if funding >= FUNDING_HOT:
                return "🟡 لانگ‌ها شلوغ‌اند: خطر ریزش، دنبالش نرو"
            return "🟢 مناسب بررسی لانگ (لانگ‌های جدید)"
        if price <= -PRICE_MOVE:
            if funding <= -FUNDING_HOT:
                return "🟠 شورت‌ها شلوغ‌اند: خطر short squeeze"
            return "🔴 مناسب بررسی شورت (شورت‌های جدید)"
        return "⚪ پوزیشن‌ها در حال جمع شدن: منتظر شکست باش"
    if oi <= -OI_MOVE:
        if price >= PRICE_MOVE:
            return "⚪ بسته شدن شورت‌ها: صعود ضعیف"
        if price <= -PRICE_MOVE:
            return "⚪ بسته شدن یا لیکویید لانگ‌ها: صبر کن"
        return "⚪ خروج پول"
    return "⚪ خنثی"


def analyse():
    last = int(time.time()) // STEP * STEP - STEP         # last closed 1H candle
    allowed = whitelist()
    markets = [m for m in get(f"{API}/future-markets")
               if base(m["base_asset"]) in allowed]
    main = {m["symbol"]: base(m["base_asset"]) for m in markets
            if m["exchange"] == "A" and m["is_perpetual"] and m["quote_asset"] == "USDT"}

    # stage 1
    first = oi_pairs(list(main), last)
    ranked = sorted((s for s, v in first.items() if v[1] >= MIN_OI_USD),
                    key=lambda s: abs(first[s][1] / first[s][0] - 1), reverse=True)
    picked = [s for s in main if main[s] in ALWAYS]
    picked += [s for s in ranked if s not in picked][:CANDIDATES]
    coins = {main[s]: s for s in picked}

    # stage 2: all exchanges
    every = {m["symbol"]: m for m in markets if base(m["base_asset"]) in coins}
    oi = oi_pairs(list(every), last)
    top = []
    for coin in coins:
        syms = [s for s in oi if base(every[s]["base_asset"]) == coin]
        top += sorted(syms, key=lambda s: oi[s][1], reverse=True)[:TOP_MARKETS]
    bars = candles(list(dict.fromkeys(picked + top)), last)
    liqs = liquidations(top, last)
    ls_1h = long_short(picked, "1hour", last + STEP)
    ls_1d = long_short(picked, "daily", last + STEP)

    funding_symbols = []
    for coin in coins:
        perps = [s for s in oi if every[s]["is_perpetual"]
                 and base(every[s]["base_asset"]) == coin]
        funding_symbols += sorted(perps, key=lambda s: oi[s][1], reverse=True)[:4]
    funding = {f["symbol"]: f["value"] for f in batched("funding-rate", funding_symbols)}

    rows = []
    for coin, main_symbol in coins.items():
        syms = [s for s in oi if base(every[s]["base_asset"]) == coin]
        main_bars = bars.get(main_symbol, {})
        if not syms or last not in main_bars or last - CANDLE not in main_bars:
            continue
        before = sum(oi[s][0] for s in syms)
        after = sum(oi[s][1] for s in syms)
        weighted = [(funding[s], oi[s][1]) for s in syms if funding.get(s) is not None]
        weight = sum(w for _, w in weighted)
        if not before or not weight:
            continue
        fr = sum(v * w for v, w in weighted) / weight
        close = main_bars[last]["c"]
        price = (close / main_bars[last - CANDLE]["c"] - 1) * 100
        day_ago = main_bars.get(last - DAY)
        price_24h = (close / day_ago["c"] - 1) * 100 if day_ago else None

        day = [s for s in syms if oi[s][2]]
        before_24h = sum(oi[s][2] for s in day)
        oi_24h = (sum(oi[s][1] for s in day) / before_24h - 1) * 100 if before_24h else None

        volume = 0
        for s in syms:
            in_base = every[s].get("oi_lq_vol_denominated_in") == "BASE_ASSET"
            for t, h in bars.get(s, {}).items():
                if s in top and t > last - DAY:
                    volume += h["v"] * (h["c"] if in_base else 1)
        cap = allowed.get(coin) or 0

        delta = total_volume = 0
        for s in syms:
            if s not in top or not every[s].get("has_buy_sell_data", True):
                continue
            in_base = every[s].get("oi_lq_vol_denominated_in") == "BASE_ASSET"
            for t, h in bars.get(s, {}).items():
                if last - CANDLE < t <= last and h.get("bv") is not None:
                    usd = h["c"] if in_base else 1
                    delta += (2 * h["bv"] - h["v"]) * usd
                    total_volume += h["v"] * usd
        cvd = (delta, delta / total_volume * 100) if total_volume else None
        oi_usd = (after / before - 1) * 100
        oi_adj = ((after / before) / (1 + price / 100) - 1) * 100
        extra = {
            "close": close, "cvd": cvd, "price_24h": price_24h, "oi_24h": oi_24h,
            "cap": cap, "volume": volume,
            "liqs": sum(liqs.get(s, 0) for s in syms),
            "ls_1h": ls_1h.get(main_symbol), "ls_1d": ls_1d.get(main_symbol),
        }
        rows.append((coin, price, oi_usd, oi_adj, fr, after,
                     classify(price, oi_adj, fr), extra))
    return rows, last + STEP


def cvd_line(x, price):
    if x["cvd"] is None:
        return "CVD 4H: -"
    usd, share = x["cvd"]
    if abs(share) < CVD_MOVE:
        note = "➖ نامشخص"
    elif (share > 0) == (price > 0):
        note = "✅ هم‌جهت با قیمت"
    else:
        note = "⚠️ واگرایی با قیمت"
    sign = "+" if usd >= 0 else "-"
    return f"CVD 4H: {sign}{money(abs(usd))} ({share:+.1f}%) {note}"


def money(x):
    if not x:
        return "-"
    for limit, unit in ((1e9, "b"), (1e6, "m"), (1e3, "k")):
        if x >= limit:
            return f"${x / limit:,.2f}{unit}"
    return f"${x:,.0f}"


def pct(x):
    return "-" if x is None else f"{x:+.2f}%"


def ratio(a, b):
    return f"{a / b:.2f}" if a and b else "-"


def shares(x):
    return f"L {x[0]:.1f}% / S {x[1]:.1f}%" if x else "-"


def messages(rows, close_ts):
    stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(close_ts))
    order = ["🟢", "🟡", "🔴", "🟠", "⚪"]   # long, crowded long, short, crowded short, neutral
    top = {"BTC": 0, "ETH": 1}
    rows.sort(key=lambda r: (top.get(r[0], 2),
                             next(i for i, o in enumerate(order) if r[6].startswith(o)),
                             -abs(r[3])))
    blocks = [f"<b>CoinFinder PRO | 4H (هر ساعت)</b> | {stamp}"]
    for coin, price, oi_usd, oi_adj, fr, total, label, x in rows:
        mark = "🔷 " if coin in ALWAYS else ""
        blocks.append("\n".join([
            f"{mark}<b>{coin}</b>  {label}",
            f"قیمت: ${x['close']:,.8g}",
            f"تغییر قیمت: 4H {pct(price)} | 24H {pct(x['price_24h'])}",
            f"OI: {money(total)}",
            f"تغییر OI: 4H {pct(oi_usd)} (خالص {pct(oi_adj)}) | 24H {pct(x['oi_24h'])}",
            f"مارکت‌کپ: {money(x['cap'])}",
            f"حجم 24H: {money(x['volume'])}",
            f"OI/Vol: {ratio(total, x['volume'])} | OI/MCap: {ratio(total, x['cap'])} | Vol/MCap: {ratio(x['volume'], x['cap'])}",
            cvd_line(x, price),
            f"فاندینگ: {fr:+.4f}%",
            f"لیکویید 24H: {money(x['liqs'])}",
            f"اکانت‌ها 1H: {shares(x['ls_1h'])}",
            f"اکانت‌ها 1D: {shares(x['ls_1d'])}",
        ]))
    text = ""
    for block in blocks:                      # Telegram limit: 4096 chars
        if len(text) + len(block) > 3800:
            yield text
            text = ""
        text += block + "\n\n"
    yield text


def send(text):
    r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                      data={"chat_id": TG_CHAT, "text": text, "parse_mode": "HTML"},
                      timeout=30)
    if not r.ok:
        sys.exit(f"Telegram error {r.status_code}: {r.text}")


if __name__ == "__main__":
    rows, close_ts = analyse()
    if not rows:
        sys.exit("no data returned")
    for msg in messages(rows, close_ts):
        send(msg)

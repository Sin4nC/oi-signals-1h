"""Coinalyze OI + price + funding -> Telegram signal report (1H, crypto only)."""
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
CANDIDATES = 10
ALWAYS = ["BTC", "ETH"]
MIN_OI_USD = 5_000_000
OI_MOVE = 1.5            # % (price effect removed)
PRICE_MOVE = 0.5         # %
FUNDING_HOT = 0.03       # % : crowded side
CANDLE = 3600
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
    data = get(CG, {"vs_currency": "usd", "order": "market_cap_desc",
                    "per_page": 250, "page": 1}, auth=False)
    return {c["symbol"].upper() for c in data} - EXCLUDE


def oi_pairs(symbols, last):
    data = batched("open-interest-history", symbols, interval="1hour",
                   **{"from": last - CANDLE, "to": last + CANDLE - 1},
                   convert_to_usd="true")
    out = {}
    for item in data:
        c = {h["t"]: h["c"] for h in item["history"]}
        if c.get(last - CANDLE) and c.get(last) is not None:
            out[item["symbol"]] = (c[last - CANDLE], c[last])
    return out


def price_changes(symbols, last):
    data = batched("ohlcv-history", symbols, interval="1hour",
                   **{"from": last - CANDLE, "to": last + CANDLE - 1})
    out = {}
    for item in data:
        c = {h["t"]: h["c"] for h in item["history"]}
        if c.get(last - CANDLE) and c.get(last):
            out[item["symbol"]] = (c[last] / c[last - CANDLE] - 1) * 100
    return out


def classify(price, oi, funding):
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
    last = int(time.time()) // CANDLE * CANDLE - CANDLE
    allowed = whitelist()
    markets = [m for m in get(f"{API}/future-markets")
               if base(m["base_asset"]) in allowed]
    main = {m["symbol"]: base(m["base_asset"]) for m in markets
            if m["exchange"] == "A" and m["is_perpetual"] and m["quote_asset"] == "USDT"}

    first = oi_pairs(list(main), last)
    ranked = sorted((s for s, (a, b) in first.items() if b >= MIN_OI_USD),
                    key=lambda s: abs(first[s][1] / first[s][0] - 1), reverse=True)
    picked = [s for s in main if main[s] in ALWAYS]
    picked += [s for s in ranked if s not in picked][:CANDIDATES]
    coins = {main[s]: s for s in picked}

    every = {m["symbol"]: m for m in markets if base(m["base_asset"]) in coins}
    oi = oi_pairs(list(every), last)
    prices = price_changes(picked, last)

    funding_symbols = []
    for coin in coins:
        perps = [s for s in oi if every[s]["is_perpetual"]
                 and base(every[s]["base_asset"]) == coin]
        funding_symbols += sorted(perps, key=lambda s: oi[s][1], reverse=True)[:4]
    funding = {f["symbol"]: f["value"] for f in batched("funding-rate", funding_symbols)}

    rows = []
    for coin, main_symbol in coins.items():
        syms = [s for s in oi if base(every[s]["base_asset"]) == coin]
        if not syms or main_symbol not in prices:
            continue
        before = sum(oi[s][0] for s in syms)
        after = sum(oi[s][1] for s in syms)
        weighted = [(funding[s], oi[s][1]) for s in syms if funding.get(s) is not None]
        weight = sum(w for _, w in weighted)
        if not before or not weight:
            continue
        fr = sum(v * w for v, w in weighted) / weight
        price = prices[main_symbol]
        oi_usd = (after / before - 1) * 100
        oi_adj = ((after / before) / (1 + price / 100) - 1) * 100
        rows.append((coin, price, oi_usd, oi_adj, fr, after, classify(price, oi_adj, fr)))
    return rows, last + CANDLE


def messages(rows, close_ts):
    stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(close_ts))
    order = ["🟢", "🟡", "🔴", "🟠", "⚪"]
    top = {"BTC": 0, "ETH": 1}
    rows.sort(key=lambda r: (top.get(r[0], 2),
                             next(i for i, o in enumerate(order) if r[6].startswith(o)),
                             -abs(r[3])))
    blocks = [f"<b>OI signals 1H</b> | {stamp}"]
    for coin, price, oi_usd, oi_adj, fr, total, label in rows:
        mark = "🔷 " if coin in ALWAYS else ""
        blocks.append(f"{mark}<b>{coin}</b>  {label}\n"
                      f"قیمت: {price:+.2f}%\nOI: {oi_usd:+.2f}% (خالص {oi_adj:+.2f}%)\n"
                      f"فاندینگ: {fr:+.4f}%\nحجم OI: ${total / 1e6:,.0f}m")
    text = ""
    for block in blocks:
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

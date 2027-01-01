"""Breakout + Measured Move (4H) on Binance USDT perps, confirmed by OI, CVD and funding.
All data comes from Coinalyze. Breakout rules are the same as breakout_scanner_perp.py.
"""
import html
import math
import os
import sys
import time

import requests

API = "https://api.coinalyze.net/v1"
CG = "https://api.coingecko.com/api/v3/coins/markets"
KEY = os.environ["COINALYZE_API_KEY"]
TG_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TG_CHAT = os.environ["TELEGRAM_CHAT_ID"]

# ---- breakout settings (same as the MEXC scanner) ----
LOOKBACKS = [15, 20, 30, 40]
MIN_BODY = 0.65
MAX_INDIVIDUAL_WICK = 0.32
MIN_BODY_VS_AVG = 1.5
AVG_BODY_PERIOD = 20
MAX_BO_CANDLES = 5
MM_SCALE = "log"
GAP_MODE = "fvg"
WINDOW = 50
MAX_AGO = 1
MIN_VOLUME = 1_000_000
# ---- confirmation settings ----
OI_CONFIRM = 2.0         # % new positions during the breakout (price effect removed)
CVD_MOVE = 5.0           # % of volume
FUNDING_HOT = 0.03       # %
TOP_MARKETS = 8
CANDLE = 4 * 3600
TICK = 1e-10
EXCLUDE = {"XAU", "XAG", "CL", "BZ", "SPY", "QQQ", "SOXL", "SOXS", "KORU",
           "TSLA", "NVDA", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "MSTR",
           "COIN", "CRCL", "HOOD", "INTC", "MU", "SNDK", "SKHYNIX", "SKHY",
           "SAMSUNG", "SPCX", "ANTHROPIC"}


# ----- data -----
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
    names = set()
    for page in (1, 2, 3):
        data = get(CG, {"vs_currency": "usd", "order": "market_cap_desc",
                        "per_page": 250, "page": page}, auth=False)
        names.update(c["symbol"].upper() for c in data)
        time.sleep(5)
    return names - EXCLUDE


# ----- breakout rules -----
def qfloor(x):
    return math.floor(x / TICK + 1e-9) * TICK


def check_breakout(kl, end, k, side):
    """Candles [end-k+1 .. end]; kl rows are (time, open, high, low, close)."""
    s = end - k + 1
    if s < max(LOOKBACKS[0], AVG_BODY_PERIOD):
        return None
    group = kl[s:end + 1]
    if any((c[4] - c[1]) * side <= 0 for c in group):
        return None
    o, c = group[0][1], group[-1][4]
    h, l = max(x[2] for x in group), min(x[3] for x in group)
    rng, body = h - l, abs(c - o)
    if rng <= 0 or body / rng < MIN_BODY:
        return None
    if max((h - max(o, c)) / rng, (min(o, c) - l) / rng) > MAX_INDIVIDUAL_WICK:
        return None
    avg_body = sum(abs(x[4] - x[1]) for x in kl[s - AVG_BODY_PERIOD:s]) / AVG_BODY_PERIOD
    if body / k < MIN_BODY_VS_AVG * avg_body:
        return None

    edge = kl[s - 1][2] if side == 1 else kl[s - 1][3]
    if GAP_MODE == "close" and (qfloor(c) - qfloor(edge)) * side <= 0:
        return None
    if GAP_MODE == "fvg":
        def has_fvg(i):
            if i + 1 >= len(kl):
                return False
            left = kl[i - 1][2] if side == 1 else kl[i - 1][3]
            right = kl[i + 1][3] if side == 1 else kl[i + 1][2]
            return (qfloor(right) - qfloor(left)) * side > 0
        if not any(has_fvg(i) for i in range(s, end + 1)):
            return None

    passed = []
    for n in LOOKBACKS:
        if s - n < 0:
            continue
        level = (max(x[2] for x in kl[s - n:s]) if side == 1
                 else min(x[3] for x in kl[s - n:s]))
        if (qfloor(c) - qfloor(level)) * side > 0:
            passed.append(n)
    if not passed:
        return None
    return {"side": side, "start": s, "end": end, "k": k, "o": o, "c": c,
            "h": h, "l": l, "n": max(passed)}


def measure(kl, b):
    side, o, c = b["side"], b["o"], b["c"]
    wick = b["h"] if side == 1 else b["l"]
    if MM_SCALE == "log":
        b["mm"], b["rev"] = c * c / o, o * o / c
        b["mm_wick"] = wick * (b["h"] / b["l"]) ** side
    else:
        size = abs(c - o)
        b["mm"], b["rev"] = c + side * size, o - side * size
        b["mm_wick"] = wick + side * (b["h"] - b["l"])

    status = "ACTIVE"
    for _, _, h, l, close in kl[b["end"] + 1:]:
        fav, adv = (h, l) if side == 1 else (l, h)
        if status in ("ACTIVE", "REVERSED"):
            if status == "ACTIVE" and (fav - b["mm"]) * side >= 0:
                status = "MM_HIT"
            elif status == "ACTIVE" and (close - o) * side < 0:
                status = "REVERSED"
            if status == "REVERSED" and (adv - b["rev"]) * side <= 0:
                status = "REV_HIT"
                break
        if status == "MM_HIT" and (fav - b["mm_wick"]) * side >= 0:
            status = "WICK_MM_HIT"
            break
    b["status"] = status
    return b


def find_signals(kl):
    last = len(kl) - 1
    if len(kl) < max(LOOKBACKS) + 5:
        return []
    first = max(last - WINDOW + 1, max(LOOKBACKS))
    found = []
    for side in (1, -1):
        hit = None
        for end in range(last, first - 1, -1):
            for k in range(MAX_BO_CANDLES, 0, -1):
                hit = check_breakout(kl, end, k, side)
                if hit:
                    break
            if hit:
                break
        if hit:
            measure(kl, hit)
            if hit["status"] not in ("WICK_MM_HIT", "REV_HIT") and last - hit["end"] <= MAX_AGO:
                hit["ago"] = last - hit["end"]
                hit["price"] = kl[last][4]
                hit["before_close"] = kl[hit["start"] - 1][4]
                hit["t_before"] = kl[hit["start"] - 1][0]
                hit["t_start"] = kl[hit["start"]][0]
                hit["t_end"] = kl[hit["end"]][0]
                found.append(hit)
    return found


# ----- confirmation across exchanges -----
def confirm(signals, markets):
    every = {m["symbol"]: m for m in markets
             if base(m["base_asset"]) in {s["coin"] for s in signals}}
    frm = min(s["t_before"] for s in signals)
    to = int(time.time()) // CANDLE * CANDLE - 1
    oi = {i["symbol"]: {h["t"]: h["c"] for h in i["history"]}
          for i in batched("open-interest-history", list(every), interval="4hour",
                           convert_to_usd="true", **{"from": frm, "to": to})}
    top = {}
    for coin in {s["coin"] for s in signals}:
        syms = [x for x in oi if base(every[x]["base_asset"]) == coin and oi[x]]
        top[coin] = sorted(syms, key=lambda x: oi[x][max(oi[x])], reverse=True)[:TOP_MARKETS]
    flat = [x for syms in top.values() for x in syms]
    bars = {i["symbol"]: i["history"]
            for i in batched("ohlcv-history", flat, interval="4hour", **{"from": frm, "to": to})}
    perps = [x for syms in top.values() for x in [y for y in syms if every[y]["is_perpetual"]][:4]]
    funding = {f["symbol"]: f["value"] for f in batched("funding-rate", perps)}

    for s in signals:
        syms = top.get(s["coin"], [])
        pairs = [(oi[x][s["t_before"]], oi[x][s["t_end"]]) for x in oi
                 if base(every[x]["base_asset"]) == s["coin"]
                 and oi[x].get(s["t_before"]) and oi[x].get(s["t_end"])]
        before = sum(p[0] for p in pairs)
        s["oi"] = ((sum(p[1] for p in pairs) / before) / (s["c"] / s["before_close"]) - 1) * 100 if before else None

        delta = volume = 0
        for x in syms:
            if not every[x].get("has_buy_sell_data", True):
                continue
            in_base = every[x].get("oi_lq_vol_denominated_in") == "BASE_ASSET"
            for h in bars.get(x, []):
                if s["t_start"] <= h["t"] <= s["t_end"] and h.get("bv") is not None:
                    usd = h["c"] if in_base else 1
                    delta += (2 * h["bv"] - h["v"]) * usd
                    volume += h["v"] * usd
        s["cvd"] = delta / volume * 100 if volume else None

        weighted = [(funding[x], oi[x][max(oi[x])]) for x in syms if funding.get(x) is not None]
        weight = sum(w for _, w in weighted)
        s["fr"] = sum(v * w for v, w in weighted) / weight if weight else None
        grade(s)


def grade(s):
    if None in (s["oi"], s["cvd"], s["fr"]):
        s["rank"], s["label"], s["why"] = 2, "❔ دیتا ناقص", []
        return
    why = []
    if s["oi"] < OI_CONFIRM:
        why.append("OI کم")
    if s["side"] * s["cvd"] < CVD_MOVE:
        why.append("CVD تأیید نکرد")
    if s["side"] * s["fr"] >= FUNDING_HOT:
        why.append("فاندینگ شلوغ")
    s["rank"], s["label"], s["why"] = (1, "⚠️ ضعیف", why) if why else (0, "✅ تأییدشده", why)


# ----- report -----
def block(s):
    status = {"ACTIVE": f"🎯 mmbo: {s['mm']:g}",
              "MM_HIT": f"🎯 mmbo خورد، بعدی: {s['mm_wick']:g}",
              "REVERSED": f"↩️ برگشته، هدف rev: {s['rev']:g}"}[s["status"]]
    num = lambda v, fmt: "-" if v is None else format(v, fmt)
    lines = [f"<b>{html.escape(s['coin'])}</b> {s['label']}",
             f"BO: {s['k']} کندل | LB {s['n']} | قیمت {s['price']:g}",
             status,
             f"OI {num(s['oi'], '+.1f')}% | CVD {num(s['cvd'], '+.0f')}% | FR {num(s['fr'], '+.3f')}%"]
    if s["why"]:
        lines.append("دلیل: " + "، ".join(s["why"]))
    return "\n".join(lines)


def messages(signals, scanned):
    when = time.strftime("%m-%d %H:%M", time.gmtime(int(time.time()) // CANDLE * CANDLE))
    blocks = [f"<b>CoinFinder BO</b> | 4H | {when} UTC\nاسکن: {scanned}"]
    for side, title in ((1, "🟢 <b>لانگ</b>"), (-1, "🔴 <b>شورت</b>")):
        picks = sorted((s for s in signals if s["side"] == side), key=lambda s: (s["rank"], s["ago"]))
        blocks.append(title if picks else f"{title}: سیگنال جدید نیست")
        blocks += [block(s) for s in picks]
    text = ""
    for b in blocks:
        if text and len(text) + len(b) > 3800:
            yield text
            text = ""
        text += b + "\n\n"
    yield text


def send(text):
    r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                      data={"chat_id": TG_CHAT, "text": text, "parse_mode": "HTML"},
                      timeout=30)
    if not r.ok:
        sys.exit(f"Telegram error {r.status_code}: {r.text}")


def analyse():
    allowed = whitelist()
    markets = [m for m in get(f"{API}/future-markets") if base(m["base_asset"]) in allowed]
    main = {m["symbol"]: m for m in markets
            if m["exchange"] == "A" and m["is_perpetual"] and m["quote_asset"] == "USDT"}
    now = int(time.time())
    end = now // CANDLE * CANDLE - 1                 # closed candles only
    need = max(WINDOW + max(LOOKBACKS) + AVG_BODY_PERIOD + 8, 150)
    data = batched("ohlcv-history", list(main), interval="4hour",
                   **{"from": end - need * CANDLE, "to": end})
    signals, scanned = [], 0
    for item in data:
        h = item["history"]
        if not h or h[-1]["t"] != end + 1 - CANDLE:
            continue
        m = main[item["symbol"]]
        in_base = m.get("oi_lq_vol_denominated_in") == "BASE_ASSET"
        if sum(x["v"] * (x["c"] if in_base else 1) for x in h[-6:]) < MIN_VOLUME:
            continue
        scanned += 1
        for s in find_signals([(x["t"], x["o"], x["h"], x["l"], x["c"]) for x in h]):
            s["coin"] = base(m["base_asset"])
            signals.append(s)
    if signals:
        confirm(signals, markets)
    return signals, scanned


if __name__ == "__main__":
    signals, scanned = analyse()
    if not scanned:
        sys.exit("no data returned")
    for msg in messages(signals, scanned):
        send(msg)

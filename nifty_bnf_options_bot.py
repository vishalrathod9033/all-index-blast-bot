import json
import os
import time
import traceback
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests

IST = timezone(timedelta(hours=5, minutes=30))
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Referer": "https://www.nseindia.com/",
}
SENT_FILE = "sent_options_today.json"

NSE_HOLIDAYS = {
    "2025-02-26", "2025-03-14", "2025-03-31", "2025-04-10", "2025-04-14",
    "2025-04-18", "2025-05-01", "2025-08-15", "2025-08-27", "2025-10-02",
    "2025-10-21", "2025-10-22", "2025-11-05", "2025-12-25",
    "2026-01-26", "2026-03-03", "2026-03-21", "2026-03-26", "2026-03-31",
    "2026-04-03", "2026-04-14", "2026-05-01", "2026-05-27", "2026-06-26",
    "2026-08-15", "2026-09-14", "2026-10-02", "2026-10-20", "2026-11-08",
    "2026-11-10", "2026-11-24", "2026-12-25",
}


def load_sent(today_key):
    if os.path.exists(SENT_FILE):
        try:
            with open(SENT_FILE, encoding="utf-8") as f:
                data = json.load(f)
            if data.get("date") == today_key:
                return set(data.get("signals", [])), int(data.get("count", 0))
        except Exception:
            pass
    return set(), 0


def save_sent(today_key, sigs, count):
    try:
        with open(SENT_FILE, "w", encoding="utf-8") as f:
            json.dump({"date": today_key, "signals": sorted(sigs), "count": count}, f, indent=2)
    except Exception as e:
        print("Cache save warn:", e)


def send_telegram(token, chat_id, text):
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        print("Telegram status:", r.status_code)
        if r.status_code != 200:
            print("Telegram error:", r.text)
    except Exception as e:
        print("Telegram err:", e)


def fetch_yahoo(ticker, rng="5d", interval="5m"):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range={rng}&interval={interval}"
    for attempt in range(2):
        try:
            r = requests.get(url, headers={"User-Agent": HEADERS["User-Agent"]}, timeout=12)
            if r.status_code == 429:
                time.sleep(0.8 * (attempt + 1))
                continue
            if r.status_code != 200:
                return None
            res = r.json()["chart"]["result"][0]
            ts = res.get("timestamp", [])
            q = res["indicators"]["quote"][0]
            df = pd.DataFrame(
                {
                    "ts": ts,
                    "open": q["open"],
                    "high": q["high"],
                    "low": q["low"],
                    "close": q["close"],
                    "volume": q["volume"],
                }
            ).dropna(subset=["open", "high", "low", "close"])
            df["volume"] = df["volume"].fillna(0.0)
            return df if len(df) >= 20 else None
        except Exception:
            time.sleep(0.3)
    return None



UPSTOX_INDEX_KEYS = {
    "NIFTY": "NSE_INDEX|Nifty 50",
    "BANKNIFTY": "NSE_INDEX|Nifty Bank",
    "FINNIFTY": "NSE_INDEX|Nifty Fin Service",
    "MIDCPNIFTY": "NSE_INDEX|NIFTY MID SELECT",
}


def upstox_headers(token):
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }


def fetch_upstox_ltp(token, instrument_key):
    """Fetch live index spot LTP via Upstox v2 Analytics Token (no static IP needed)."""
    if not token or not instrument_key:
        return None
    try:
        r = requests.get(
            "https://api.upstox.com/v2/market-quote/ltp",
            params={"instrument_key": instrument_key},
            headers=upstox_headers(token),
            timeout=10,
        )
        if r.status_code != 200:
            print(f"Upstox LTP {instrument_key} HTTP {r.status_code}")
            return None
        data = r.json().get("data", {})
        for v in data.values():
            lp = v.get("last_price")
            if lp and float(lp) > 0:
                return float(lp)
    except Exception as e:
        print("Upstox LTP warn:", e)
    return None


def compute_max_pain(strikes_oi):
    """Compute Max Pain strike from {strike: (ce_oi, pe_oi)}."""
    if not strikes_oi:
        return None
    strikes = sorted(strikes_oi.keys())
    best_strike, best_pain = None, None
    for s in strikes:
        pain = 0.0
        for k, (ce_oi, pe_oi) in strikes_oi.items():
            if s > k:
                pain += (s - k) * ce_oi
            elif s < k:
                pain += (k - s) * pe_oi
        if best_pain is None or pain < best_pain:
            best_pain = pain
            best_strike = s
    return best_strike


def parse_upstox_chain(recs, target_strike=None):
    """Parse Upstox v2 /option/chain records into PCR, OI walls, Max Pain & live option quotes."""
    if not recs:
        return None
    ce_total, pe_total = 0.0, 0.0
    call_walls, put_walls, strikes_oi = {}, {}, {}
    expiry = recs[0].get("expiry")
    spot = recs[0].get("underlying_spot_price")
    quotes = {}
    for rec in recs:
        strike = rec.get("strike_price")
        if strike is None:
            continue
        strike_f = int(round(float(strike)))
        ce_opt = rec.get("call_options") or {}
        pe_opt = rec.get("put_options") or {}
        ce_md = ce_opt.get("market_data") or {}
        pe_md = pe_opt.get("market_data") or {}
        ce_gr = ce_opt.get("option_greeks") or {}
        pe_gr = pe_opt.get("option_greeks") or {}
        ce_oi = float(ce_md.get("oi") or 0)
        pe_oi = float(pe_md.get("oi") or 0)
        ce_prev_oi = float(ce_md.get("prev_oi") or 0)
        pe_prev_oi = float(pe_md.get("prev_oi") or 0)
        ce_doi = ce_oi - ce_prev_oi
        pe_doi = pe_oi - pe_prev_oi
        ce_total += ce_oi
        pe_total += pe_oi
        call_walls[strike_f] = call_walls.get(strike_f, 0.0) + ce_oi
        put_walls[strike_f] = put_walls.get(strike_f, 0.0) + pe_oi
        strikes_oi[strike_f] = (ce_oi, pe_oi)
        quotes[strike_f] = {
            "ce_ltp": float(ce_md.get("ltp") or 0),
            "ce_oi": int(ce_oi),
            "ce_doi": int(ce_doi),
            "ce_vol": int(float(ce_md.get("volume") or 0)),
            "ce_iv": round(float(ce_gr.get("iv") or 0), 1),
            "ce_delta": round(float(ce_gr.get("delta") or 0), 2),
            "ce_theta": round(float(ce_gr.get("theta") or 0), 2),
            "pe_ltp": float(pe_md.get("ltp") or 0),
            "pe_oi": int(pe_oi),
            "pe_doi": int(pe_doi),
            "pe_vol": int(float(pe_md.get("volume") or 0)),
            "pe_iv": round(float(pe_gr.get("iv") or 0), 1),
            "pe_delta": round(float(pe_gr.get("delta") or 0), 2),
            "pe_theta": round(float(pe_gr.get("theta") or 0), 2),
        }
    pcr = round(pe_total / ce_total, 2) if ce_total > 0 else 1.0
    call_wall = max(call_walls, key=call_walls.get) if call_walls else None
    put_wall = max(put_walls, key=put_walls.get) if put_walls else None
    max_pain = compute_max_pain(strikes_oi)
    return {
        "source": "UPSTOX",
        "expiry": expiry,
        "spot": float(spot) if spot else None,
        "pcr": pcr,
        "call_wall": call_wall,
        "put_wall": put_wall,
        "max_pain": max_pain,
        "ce_doi_total": int(sum(q["ce_doi"] for q in quotes.values())),
        "pe_doi_total": int(sum(q["pe_doi"] for q in quotes.values())),
        "quotes": quotes,
    }


def fetch_upstox_option_chain(token, instrument_key):
    """Fetch live Option Chain (current_week fallback to current_month) via Upstox Analytics Token."""
    if not token or not instrument_key:
        return None
    for exp_kw in ("current_week", "current_month"):
        try:
            r = requests.get(
                "https://api.upstox.com/v2/option/chain",
                params={"instrument_key": instrument_key, "expiry_date": exp_kw},
                headers=upstox_headers(token),
                timeout=12,
            )
            if r.status_code != 200:
                print(f"Upstox OC {instrument_key} ({exp_kw}) HTTP {r.status_code}")
                continue
            recs = r.json().get("data") or []
            parsed = parse_upstox_chain(recs)
            if parsed and (parsed["pcr"] > 0 or parsed["quotes"]):
                return parsed
        except Exception as e:
            print(f"Upstox OC warn ({exp_kw}):", e)
    return None


def fetch_nse_option_chain_best_effort(symbol="NIFTY"):
    """Best-effort PCR + OI Call/Put wall fetch. Returns dict or None if NSE blocks."""
    try:
        s = requests.Session()
        s.headers.update(HEADERS)
        s.get("https://www.nseindia.com", timeout=8)
        r = s.get(f"https://www.nseindia.com/api/option-chain-indices?symbol={symbol}", timeout=10)
        if r.status_code != 200:
            return None
        data = r.json()
        recs = data.get("records", {}).get("data", [])
        if not recs:
            return None
        ce_oi, pe_oi = 0, 0
        call_walls, put_walls = {}, {}
        for rec in recs:
            strike = rec.get("strikePrice")
            if "CE" in rec:
                oi = rec["CE"].get("openInterest", 0) or 0
                ce_oi += oi
                call_walls[strike] = call_walls.get(strike, 0) + oi
            if "PE" in rec:
                oi = rec["PE"].get("openInterest", 0) or 0
                pe_oi += oi
                put_walls[strike] = put_walls.get(strike, 0) + oi
        pcr = round(pe_oi / ce_oi, 2) if ce_oi > 0 else 1.0
        res_wall = max(call_walls, key=call_walls.get) if call_walls else None
        sup_wall = max(put_walls, key=put_walls.get) if put_walls else None
        return {"pcr": pcr, "call_wall": res_wall, "put_wall": sup_wall}
    except Exception:
        return None


def calc_adx_di(h, l, c, period=14):
    up = h.diff()
    dn = -l.diff()
    pdm = up.where((up > dn) & (up > 0), 0.0)
    mdm = dn.where((dn > up) & (dn > 0), 0.0)
    tr = pd.concat([(h - l), (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / period, adjust=False).mean().replace(0, np.nan)
    pdi = 100 * (pdm.ewm(alpha=1 / period, adjust=False).mean() / atr)
    mdi = 100 * (mdm.ewm(alpha=1 / period, adjust=False).mean() / atr)
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    adx = float(dx.ewm(alpha=1 / period, adjust=False).mean().iloc[-1])
    return (
        round(adx, 1) if not np.isnan(adx) else 15.0,
        round(float(pdi.iloc[-1]), 1) if not np.isnan(pdi.iloc[-1]) else 20.0,
        round(float(mdi.iloc[-1]), 1) if not np.isnan(mdi.iloc[-1]) else 20.0,
    )


def calc_supertrend(h, l, c, period=10, mult=3.0):
    hl2 = (h + l) / 2.0
    tr = pd.concat([(h - l), (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / period, adjust=False).mean()
    upper = (hl2 + mult * atr).to_numpy()
    lower = (hl2 - mult * atr).to_numpy()
    cl = c.to_numpy()
    fu, fl = upper.copy(), lower.copy()
    d = 1
    for i in range(1, len(cl)):
        if np.isnan(fu[i]) or np.isnan(fl[i]):
            continue
        fu[i] = upper[i] if (upper[i] < fu[i - 1] or cl[i - 1] > fu[i - 1]) else fu[i - 1]
        fl[i] = lower[i] if (lower[i] > fl[i - 1] or cl[i - 1] < fl[i - 1]) else fl[i - 1]
        if d == -1 and cl[i] > fu[i - 1]:
            d = 1
        elif d == 1 and cl[i] < fl[i - 1]:
            d = -1
    return d


def round_strike(price, step):
    return int(round(price / step) * step)


def analyze_index(name, ticker, step, expiry_weekdays, oc_sym, upstox_token=''):
    df5 = fetch_yahoo(ticker, rng="5d", interval="5m")
    df15 = fetch_yahoo(ticker, rng="15d", interval="15m")
    df_d = fetch_yahoo(ticker, rng="6mo", interval="1d")
    if df5 is None or df15 is None or df_d is None or len(df_d) < 25:
        return None

    # Higher-Timeframe Trend Lock (Daily + 15m)
    dc = df_d["close"]
    d_ema20 = float(dc.ewm(span=20, adjust=False).mean().iloc[-1])
    d_dma50 = float(dc.tail(50).mean()) if len(dc) >= 50 else float(dc.mean())
    daily_up = float(dc.iloc[-1]) > d_ema20 and d_ema20 >= d_dma50 * 0.995
    daily_dn = float(dc.iloc[-1]) < d_ema20 and d_ema20 <= d_dma50 * 1.005

    c15, h15, l15 = df15["close"], df15["high"], df15["low"]
    ema21_15 = float(c15.ewm(span=21, adjust=False).mean().iloc[-1])
    st15 = calc_supertrend(h15, l15, c15, 10, 3.0)
    tf15_up = (float(c15.iloc[-1]) > ema21_15) and (st15 == 1)
    tf15_dn = (float(c15.iloc[-1]) < ema21_15) and (st15 == -1)

    # Localize 5m timestamps to IST and isolate today's candles
    dt = pd.to_datetime(df5["ts"], unit="s", utc=True).dt.tz_convert(IST)
    df5["dstr"] = dt.dt.strftime("%Y-%m-%d")
    today_df = df5[df5["dstr"] == df5["dstr"].iloc[-1]].copy()
    if len(today_df) < 4:
        return None

    c, h, l, o = df5["close"], df5["high"], df5["low"], df5["open"]
    ltp = float(c.iloc[-1])
    prev_cl = float(df_d["close"].iloc[-2])
    prev_hi = float(df_d["high"].iloc[-2])
    prev_lo = float(df_d["low"].iloc[-2])
    day_hi = float(today_df["high"].max())
    day_lo = float(today_df["low"].min())

    # CPR + R1 / S1 from previous daily candle
    pp = (prev_hi + prev_lo + prev_cl) / 3.0
    bc = (prev_hi + prev_lo) / 2.0
    tc = 2 * pp - bc
    cpr_w = abs(tc - bc) / pp * 100.0 if pp > 0 else 0.5
    r1 = round(2 * pp - prev_lo, 1)
    s1 = round(2 * pp - prev_hi, 1)

    # Opening Range (first 15 min = 3 x 5m candles)
    orb_hi = float(today_df["high"].iloc[:3].max())
    orb_lo = float(today_df["low"].iloc[:3].min())

    # Today's intraday average price / VWAP proxy
    tp_t = (today_df["high"] + today_df["low"] + today_df["close"]) / 3.0
    vol_t = today_df["volume"]
    ivwap = float((tp_t * vol_t).sum() / vol_t.sum()) if vol_t.sum() > 0 else float(tp_t.mean())

    # 5m EMA 9 / 21 / 50, RSI(14), ADX(14), Supertrend(10,3), BB Squeeze
    ema9 = float(c.ewm(span=9, adjust=False).mean().iloc[-1])
    ema21 = float(c.ewm(span=21, adjust=False).mean().iloc[-1])
    ema50 = float(c.ewm(span=50, adjust=False).mean().iloc[-1])
    st = calc_supertrend(h, l, c, 10, 3.0)
    adx, pdi, mdi = calc_adx_di(h, l, c, 14)

    delta = c.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rs = gain / loss.replace(0, np.nan)
    rsi = float((100 - 100 / (1 + rs)).iloc[-1])
    rsi = round(rsi, 1) if not np.isnan(rsi) else 50.0

    tr = pd.concat([(h - l), (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr5 = float(tr.tail(6).mean())
    atr14 = float(tr.tail(14).mean())
    atr_squeeze = (atr5 / atr14 < 0.78) if atr14 > 0 else False

    bb_mid = c.rolling(20).mean()
    bb_std = c.rolling(20).std()
    bb_w = float((4 * bb_std.iloc[-1]) / bb_mid.iloc[-1] * 100) if bb_mid.iloc[-1] > 0 else 1.0
    coil_tight = atr_squeeze or bb_w < 0.28

    # 2-bar confirmation for BLAST; 1-bar momentum for ACTIVE (prevents missing -200 pt moves!)
    last_green = (float(c.iloc[-1]) >= float(o.iloc[-1])) and (float(c.iloc[-2]) >= float(o.iloc[-2]))
    last_red = (float(c.iloc[-1]) <= float(o.iloc[-1])) and (float(c.iloc[-2]) <= float(o.iloc[-2]))
    bar_green = float(c.iloc[-1]) >= float(o.iloc[-1])
    bar_red = float(c.iloc[-1]) <= float(o.iloc[-1])
    last_range = float(h.iloc[-1] - l.iloc[-1])
    expansion = last_range >= 1.25 * atr14 if atr14 > 0 else False

    # Live Upstox Option Chain (primary) with NSE fallback
    up_key = UPSTOX_INDEX_KEYS.get(name)
    oc = fetch_upstox_option_chain(upstox_token, up_key) if upstox_token else None
    if oc is None:
        oc = fetch_nse_option_chain_best_effort(oc_sym)
        if oc:
            oc["source"] = "NSE"
    # Upgrade spot LTP from Upstox live feed if available
    up_spot = (oc.get("spot") if (oc and oc.get("spot")) else None) or (
        fetch_upstox_ltp(upstox_token, up_key) if upstox_token else None
    )
    if up_spot and up_spot > 0:
        ltp = float(up_spot)

    # Conviction scoring (0-100) for CE vs PE
    ce_sc, pe_sc = 0, 0
    if ltp > ivwap:
        ce_sc += 20
    else:
        pe_sc += 20
    if ema9 > ema21 > ema50:
        ce_sc += 20
    elif ema9 < ema21 < ema50:
        pe_sc += 20
    if st == 1:
        ce_sc += 15
    elif st == -1:
        pe_sc += 15
    if ltp > orb_hi:
        ce_sc += 15
    elif ltp < orb_lo:
        pe_sc += 15
    if adx >= 22:
        if pdi > mdi:
            ce_sc += 15
        elif mdi > pdi:
            pe_sc += 15
    if 54 <= rsi <= 72 and last_green:
        ce_sc += 10
    elif 28 <= rsi <= 46 and last_red:
        pe_sc += 10
    if oc:
        if oc["pcr"] >= 1.15:
            ce_sc += 10
        elif oc["pcr"] <= 0.85:
            pe_sc += 10
        pe_doi_t = oc.get("pe_doi_total", 0)
        ce_doi_t = oc.get("ce_doi_total", 0)
        if pe_doi_t > 0 and pe_doi_t > ce_doi_t * 1.25:
            ce_sc += 8
        elif ce_doi_t > 0 and ce_doi_t > pe_doi_t * 1.25:
            pe_sc += 8
    ce_sc, pe_sc = min(100, ce_sc), min(100, pe_sc)

    now_ist = datetime.now(IST)
    hhmm = now_ist.hour * 100 + now_ist.minute
    is_expiry_day = now_ist.weekday() in expiry_weekdays

    # Sideways theta-decay blocker (NEVER buy options in ADX < 18 chop!)
    sideways = (adx < 18) or (cpr_w > 0.75)

    # Spot risk/target based on 5m ATR
    sl_dist = max(1.5 * atr14, ltp * 0.002)
    atm = round_strike(ltp, step)

    signal = None
    # STRICT TREND LOCK: Daily + 15m + 5m MUST ALL ALIGN!
    all_up = daily_up and tf15_up and (ema9 > ema21 > ema50) and (st == 1) and (pdi > mdi)
    all_dn = daily_dn and tf15_dn and (ema9 < ema21 < ema50) and (st == -1) and (mdi > pdi)
    htf_str = f"D:{'↑' if daily_up else ('↓' if daily_dn else '→')} 15m:{'↑' if tf15_up else ('↓' if tf15_dn else '→')} 5m:{'↑' if st == 1 else '↓'}"

    # 1) HERO-TO-ZERO (Expiry day only, after 1:30 PM IST, FULL 3-TF Trend Lock + coil breakout)
    if is_expiry_day and 1330 <= hhmm <= 1500 and not sideways and (coil_tight or expansion) and adx >= 22:
        if all_up and ltp > day_hi * 0.999 and ltp > ivwap and last_green and ce_sc >= 75:
            strike = atm + step
            signal = {
                "kind": "HERO-ZERO", "side": "CE", "strike": f"{name} {strike} CE",
                "score": ce_sc, "spot_sl": round(ltp - sl_dist, 1),
                "spot_t1": round(ltp + 2.0 * sl_dist, 1), "spot_t2": round(ltp + 3.5 * sl_dist, 1),
            }
        elif all_dn and ltp < day_lo * 1.001 and ltp < ivwap and last_red and pe_sc >= 75:
            strike = atm - step
            signal = {
                "kind": "HERO-ZERO", "side": "PE", "strike": f"{name} {strike} PE",
                "score": pe_sc, "spot_sl": round(ltp + sl_dist, 1),
                "spot_t1": round(ltp - 2.0 * sl_dist, 1), "spot_t2": round(ltp - 3.5 * sl_dist, 1),
            }

    # BLAST-ONLY Filter: Tight coil BEFORE breakout + Range Expansion >= 1.45x ATR + Day H/L break + ADX >= 25 + Score >= 80
    blast_bar = last_range >= 1.45 * atr14 if atr14 > 0 else False
    was_coiled = (atr5 / atr14 < 0.80) if atr14 > 0 else False
    prior_bb_mid = c.iloc[:-1].rolling(20).mean()
    prior_bb_std = c.iloc[:-1].rolling(20).std()
    prior_bb_w = float((4 * prior_bb_std.iloc[-1]) / prior_bb_mid.iloc[-1] * 100) if (len(prior_bb_mid) > 0 and prior_bb_mid.iloc[-1] > 0) else 1.0
    blast_ready = (was_coiled or prior_bb_w < 0.30) and blast_bar

    # 2) BLAST-ONLY Intraday CE / PE (0-2 ultra-selective alerts/week!)
    if signal is None and not sideways and adx >= 25 and blast_ready:
        if all_up and ce_sc >= 80 and ltp >= day_hi * 0.999 and ltp > orb_hi and ltp > ivwap and last_green:
            signal = {
                "kind": "BLAST", "side": "CE", "strike": f"{name} {atm} CE",
                "score": ce_sc, "spot_sl": round(ltp - sl_dist, 1),
                "spot_t1": round(ltp + 2.0 * sl_dist, 1), "spot_t2": round(ltp + 3.2 * sl_dist, 1),
            }
        elif all_dn and pe_sc >= 80 and ltp <= day_lo * 1.001 and ltp < orb_lo and ltp < ivwap and last_red:
            signal = {
                "kind": "BLAST", "side": "PE", "strike": f"{name} {atm} PE",
                "score": pe_sc, "spot_sl": round(ltp + sl_dist, 1),
                "spot_t1": round(ltp - 2.0 * sl_dist, 1), "spot_t2": round(ltp - 3.2 * sl_dist, 1),
            }

    # 3) ACTIVE Intraday CE / PE (Fixed: catches real +/-150-250 pt index moves cleanly!)
    if signal is None and not sideways and adx >= 18:
        pcr_val = oc["pcr"] if oc else None
        pcr_ce_ok = (pcr_val is None) or (pcr_val >= 0.80)
        pcr_pe_ok = (pcr_val is None) or (pcr_val <= 1.25)
        if (st == 1) and (ema9 > ema21) and (pdi > mdi) and ltp > ivwap and (ltp > orb_hi or ltp >= day_hi * 0.998) and bar_green and ce_sc >= 60 and pcr_ce_ok:
            signal = {
                "kind": "ACTIVE", "side": "CE", "strike": f"{name} {atm} CE",
                "score": ce_sc, "spot_sl": round(ltp - sl_dist, 1),
                "spot_t1": round(ltp + 1.8 * sl_dist, 1), "spot_t2": round(ltp + 3.0 * sl_dist, 1),
            }
        elif (st == -1) and (ema9 < ema21) and (mdi > pdi) and ltp < ivwap and (ltp < orb_lo or ltp <= day_lo * 1.002) and bar_red and pe_sc >= 60 and pcr_pe_ok:
            signal = {
                "kind": "ACTIVE", "side": "PE", "strike": f"{name} {atm} PE",
                "score": pe_sc, "spot_sl": round(ltp + sl_dist, 1),
                "spot_t1": round(ltp - 1.8 * sl_dist, 1), "spot_t2": round(ltp - 3.0 * sl_dist, 1),
            }

    print(
        f"[{name}] LTP={ltp:.1f} chg={(ltp/prev_cl-1)*100:+.2f}% st={'G' if st==1 else 'R'} "
        f"ADX={adx} CE={ce_sc} PE={pe_sc} PCR={oc['pcr'] if oc else 'NA'} "
        f"sideways={sideways} src={oc.get('source','NA') if oc else 'NONE'} sig={signal['kind']+'-'+signal['side'] if signal else 'NONE'}"
    )

    return {
        "name": name,
        "ltp": round(ltp, 1),
        "chg_pct": round((ltp / prev_cl - 1) * 100, 2) if prev_cl > 0 else 0.0,
        "ivwap": round(ivwap, 1),
        "orb_hi": round(orb_hi, 1),
        "orb_lo": round(orb_lo, 1),
        "r1": r1,
        "s1": s1,
        "cpr_w": round(cpr_w, 2),
        "adx": adx,
        "rsi": rsi,
        "st": "GREEN" if st == 1 else "RED",
        "htf": htf_str,
        "sideways": sideways,
        "oc": oc,
        "is_expiry": is_expiry_day,
        "atm": atm,
        "signal": signal,
    }


def run():
    token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    chat_id = os.environ["TELEGRAM_CHAT_ID"].strip()
    upstox_token = os.environ.get("UPSTOX_ANALYTICS_TOKEN", "").strip()
    capital = float(os.environ.get("CAPITAL", "100000") or 100000)
    mode = os.environ.get("RUN_MODE", "live").strip().lower()
    now_ist = datetime.now(IST)
    today_key = now_ist.strftime("%Y-%m-%d")
    time_str = now_ist.strftime("%I:%M %p IST")
    hhmm = now_ist.hour * 100 + now_ist.minute

    if mode not in ("test", "status") and (now_ist.weekday() >= 5 or today_key in NSE_HOLIDAYS):
        print("Market closed (weekend / NSE holiday).")
        return
    if mode == "live" and (hhmm < 925 or hhmm > 1510):
        print(f"Outside option trading window ({hhmm}). Skipping.")
        return

    up_vix = fetch_upstox_ltp(upstox_token, "NSE_INDEX|India VIX") if upstox_token else None
    if up_vix and up_vix > 0:
        vix = round(up_vix, 2)
    else:
        vix_df = fetch_yahoo("^INDIAVIX", rng="5d", interval="1d")
        vix = round(float(vix_df["close"].iloc[-1]), 2) if (vix_df is not None and len(vix_df) > 0) else None
    max_hz_rs = round(capital * 0.005)  # 0.5% max risk for Hero-to-Zero!
    max_int_rs = round(capital * 0.01)  # 1.0% max risk for normal Intraday!

    # All major NSE option indices (best-effort graceful skip if Yahoo lacks an index)
    nifty = analyze_index("NIFTY", "^NSEI", 50, {1, 3}, "NIFTY", upstox_token)
    bnf = analyze_index("BANKNIFTY", "^NSEBANK", 100, {2}, "BANKNIFTY", upstox_token)
    finnifty = analyze_index("FINNIFTY", "NIFTY_FIN_SERVICE.NS", 50, {1}, "FINNIFTY", upstox_token)
    midcp = analyze_index("MIDCPNIFTY", "NIFTY_MID_SELECT.NS", 25, {0}, "MIDCPNIFTY", upstox_token)

    results = [x for x in (nifty, bnf, finnifty, midcp) if x is not None]
    if not results:
        print("No index data returned.")
        return

    if mode in ("test", "status"):
        lines = [
            f"<b>📊 ALL-INDEX OPTIONS STATUS ({time_str})</b>",
            "━━━━━━━━━━━━━━━━━━",
            f"<b>Feed:</b> {'Upstox LIVE ✅' if any(x['oc'] and x['oc'].get('source') == 'UPSTOX' for x in results) else 'Yahoo/NSE fallback'} | <b>VIX:</b> {vix if vix else 'N/A'} | <b>Max Risk:</b> Intra ₹{max_int_rs:,} | HZ ₹{max_hz_rs:,}",
        ]
        for x in results:
            oc_txt = ""
            if x["oc"]:
                oc = x["oc"]
                mp_str = f" MP:{oc['max_pain']}" if oc.get("max_pain") else ""
                atm_q = (oc.get("quotes") or {}).get(x.get("atm"))
                prem_str = f"\n  ATM {x['atm']}: CE ₹{atm_q['ce_ltp']:.1f} (IV {atm_q['ce_iv']}%) | PE ₹{atm_q['pe_ltp']:.1f} (IV {atm_q['pe_iv']}%)" if atm_q else ""
                exp_str = f" [{oc['expiry']}]" if oc.get("expiry") else ""
                oc_txt = f" | PCR {oc['pcr']}{mp_str} (S:{oc['put_wall']}/R:{oc['call_wall']}){exp_str}{prem_str}"
            sw_txt = "SIDEWAYS (NO TRADE 🛑)" if x["sideways"] else "TRENDING ✅"
            lines.append(
                f"\n<b>{x['name']}:</b> {x['ltp']:,.1f} ({x['chg_pct']:+.2f}%) | MTF {x['htf']} | ADX {x['adx']} | RSI {x['rsi']}\n"
                f"  VWAP {x['ivwap']} | ORB {x['orb_lo']}–{x['orb_hi']} | CPR {x['cpr_w']}% | <b>{sw_txt}</b>{oc_txt}"
            )
        lines.append("\n<i>Note: Hero-to-Zero is NOT risk-free — premium can go ₹0. Risk only tiny 0.5%.</i>")
        send_telegram(token, chat_id, "\n".join(lines))
        return

    sent, count = load_sent(today_key)
    alerts = []
    for x in results:
        sig = x["signal"]
        if not sig or count >= 4:
            continue
        key = f"{x['name']}_{sig['kind']}_{sig['side']}"
        if key in sent:
            continue
        sent.add(key)
        count += 1
        oc_txt = ""
        if x["oc"]:
            oc = x["oc"]
            mp_str = f" | MaxPain {oc['max_pain']}" if oc.get("max_pain") else ""
            exp_str = f" | Exp {oc['expiry']}" if oc.get("expiry") else ""
            oc_txt = f"\n  PCR {oc['pcr']}{mp_str} | PutWall {oc['put_wall']} | CallWall {oc['call_wall']}{exp_str}"
            st_num = int("".join(ch for ch in sig["strike"].split() if ch.isdigit()) or 0)
            q_hit = (oc.get("quotes") or {}).get(st_num)
            if q_hit:
                if sig["side"] == "CE" and q_hit["ce_ltp"] > 0:
                    oc_txt += f"\n  Live Opt: <b>₹{q_hit['ce_ltp']:.1f}</b> | IV {q_hit['ce_iv']}% | Δ {q_hit['ce_delta']} | θ {q_hit.get('ce_theta',0)} | OI {q_hit['ce_oi']:,} ({q_hit.get('ce_doi',0):+,}) | Vol {q_hit.get('ce_vol',0):,}"
                elif sig["side"] == "PE" and q_hit["pe_ltp"] > 0:
                    oc_txt += f"\n  Live Opt: <b>₹{q_hit['pe_ltp']:.1f}</b> | IV {q_hit['pe_iv']}% | Δ {q_hit['pe_delta']} | θ {q_hit.get('pe_theta',0)} | OI {q_hit['pe_oi']:,} ({q_hit.get('pe_doi',0):+,}) | Vol {q_hit.get('pe_vol',0):,}"
        if sig["kind"] == "HERO-ZERO":
            header = f"🎰 <b>HERO-TO-ZERO ALERT [{sig['strike']}]</b>"
            risk_line = f"⚠️ <b>HIGH RISK (Can go ₹0!):</b> Max ₹{max_hz_rs:,} (0.5% cap only!)"
        elif sig["kind"] == "BLAST":
            icon = "🚀" if sig["side"] == "CE" else "💥"
            header = f"{icon} <b>A++ BLAST {sig['side']} [{sig['strike']}]</b>"
            risk_line = f"Max Option Risk: <b>₹{max_int_rs:,}</b> (1% cap | Opt SL ~25–30%)"
        else:
            icon = "📈" if sig["side"] == "CE" else "📉"
            header = f"{icon} <b>ACTIVE {sig['side']} [{sig['strike']}]</b>"
            risk_line = f"Max Option Risk: <b>₹{max_int_rs:,}</b> (1% cap | Opt SL ~25%)"
        alerts.append(
            f"{header}\n"
            f"  Spot: <b>{x['ltp']:,.1f}</b> ({x['chg_pct']:+.2f}%) | Score <b>{sig['score']}/100</b> | MTF {x['htf']} | ADX {x['adx']}\n"
            f"  Spot SL: <b>{sig['spot_sl']}</b> | T1: <b>{sig['spot_t1']}</b> | T2: <b>{sig['spot_t2']}</b>\n"
            f"  VWAP {x['ivwap']} | ORB {x['orb_lo']}–{x['orb_hi']} | R1 {x['r1']} / S1 {x['s1']}{oc_txt}\n"
            f"  {risk_line}"
        )

    if not alerts:
        print("No ACTIVE/BLAST CE/PE setup right now (Upstox V4 checked all 4 indices).")
        return

    vix_warn = " | ⚠️ HIGH VIX" if (vix is not None and vix >= 20) else ""
    msg = (
        f"<b>⚡ ALL-INDEX ACTIVE CE/PE ({time_str})</b>\n"
        f"<b>Feed:</b> {'Upstox LIVE ✅' if any(x['oc'] and x['oc'].get('source') == 'UPSTOX' for x in results) else 'Yahoo/NSE fallback'} | <b>VIX:</b> {vix if vix else 'N/A'}{vix_warn}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        + "\n\n".join(alerts)
        + "\n\n<i>Rule: Avoid averaging losers. Option buying loses to theta in sideways markets.</i>"
    )
    send_telegram(token, chat_id, msg)
    save_sent(today_key, sent, count)


def main():
    try:
        run()
    except Exception as e:
        traceback.print_exc()
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if token and chat_id:
            send_telegram(token, chat_id, f"⚠️ <b>OPTIONS BOT ERROR</b>\n<code>{str(e)[:250]}</code>")
        raise


if __name__ == "__main__":
    main()

"""Offline experiments for the Christmas strategy review. Changes nothing live.

    python experiments.py            # writes results/experiments.json

Every experiment reuses the walk-forward predictions from the entry-time backtest, so the
model only ever sees data from before each month it trades. Each variant is scored over the
full history and over the recent stretch (since RECENT_START), when the edge seemed to fade.

  A. Maker orders: post a limit a cent above the best bid instead of paying the ask, and count
     it filled only if a later price snapshot (6 p.m., 5 a.m., 8 a.m.) crossed it. Unfilled
     orders are cancelled at 8 a.m. on the day. Kalshi's maker fee is 0.0175 x P x (1-P).
  B. New information for the market blend:
       - model disagreement (spread of the four global models),
       - recent forecast bias (each city's last 14 days of error, ending 2 days before),
       - both together.
  C. Narrow focus: trade only cities whose own trailing 180-day backtest made money.
"""
import json
import os
import pickle
import sys

import numpy as np
import pandas as pd
from scipy import stats
from sklearn.linear_model import LogisticRegression

import config
import timing
from backtest import walk_forward
from cities import load_cities
from model import bracket_bounds, logit
from strategy import has_quote, taker_fee

RECENT_START = pd.Timestamp("2026-07-01")
CACHE = os.environ.get("EXP_CACHE", os.path.join(config.RESULTS_DIR, ".exp_preds.pkl"))
MAKER_RATE = 0.0175
LATER = {"d1_12": ["d1_18", "d0_05", "d0_08"], "d0_05": ["d0_08"]}


def maker_fee(price, fee_mult=1.0):
    return np.ceil(MAKER_RATE * fee_mult * price * (1 - price) * 100 - 1e-9) / 100


# --- predictions ------------------------------------------------------------------------

def predictions(cities, slots):
    cache = pickle.load(open(CACHE, "rb")) if os.path.exists(CACHE) else {}
    for slot in slots:
        if slot in cache:
            continue
        weather = {s: timing.weather_at(s, slot) for s in cities}
        mk = pd.concat([m for m in (timing.markets_at(s, slot) for s in cities) if not m.empty], ignore_index=True)
        mk["mid"] = (mk["yes_bid"] + mk["yes_ask"]) / 2
        p = walk_forward(cities, weather=weather, markets=mk)
        # extra inputs for the experiments
        spread = {s: w[[c for c in w if c.startswith("fc1_")]].std(axis=1) for s, w in weather.items()}
        p["model_spread"] = [spread[s].get(d, np.nan) for s, d in zip(p["series"], p["date"])]
        cache[slot] = p
        pickle.dump(cache, open(CACHE, "wb"))
        print(f"  predictions for {slot}: {len(p)} rows")
    return cache


def later_quotes(cities, slot):
    """For each ticker: the quotes at the snapshots after `slot`."""
    frames = []
    for s in cities:
        q = timing._load("quotes", s)
        if not q.empty:
            frames.append(q[q["slot"].isin(LATER[slot])])
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


# --- scoring ----------------------------------------------------------------------------

def score(t, start, end, seed=0):
    """Bets, profit per $1, yearly $ at $100 a bet, and a 90% range resampling calendar days."""
    t = t[(t["date"] >= start) & (t["date"] <= end)]
    days = pd.date_range(start, end)
    out = {"bets": int(len(t))}
    if t.empty:
        return out
    r = t["pnl"] / t["price"]
    daily = pd.Series(0.0, index=days)
    s = (r * 100).groupby(t["date"]).sum()
    daily.loc[s.index] = s
    sims = np.random.default_rng(seed).choice(daily.values, size=(3000, len(days))).sum(axis=1) / len(days) * 365
    out.update(ret=float(r.mean()), win=float(t["won"].mean()), per_year=float(daily.sum() / len(days) * 365),
               range=[float(np.percentile(sims, 5)), float(np.percentile(sims, 95))],
               bets_per_day=len(t) / len(days))
    return out


def pick(rows, prob_col, price_yes, price_no, fee_fn):
    """Same selection rule as the live bot, with any pricing: best side, EV >= threshold,
    price within limits, at most MAX_PICKS_PER_CITY per city-day."""
    rows = rows[has_quote(rows) & rows[prob_col].notna()].copy()
    p, fm = rows[prob_col], rows["fee_mult"].fillna(1.0)
    py, pn = price_yes.loc[rows.index], price_no.loc[rows.index]
    ev_y = p - py - fee_fn(py, fm)
    ev_n = (1 - p) - pn - fee_fn(pn, fm)
    yes = ev_y >= ev_n
    rows["side"] = np.where(yes, "YES", "NO")
    rows["price"] = np.where(yes, py, pn)
    rows["ev"] = np.where(yes, ev_y, ev_n)
    rows = rows[(rows["ev"] >= config.EDGE_THRESHOLD) & rows["price"].between(config.MIN_PRICE, config.MAX_PRICE)]
    rows = rows.sort_values("ev", ascending=False).groupby(["series", "date"], group_keys=False).head(
        config.MAX_PICKS_PER_CITY)
    rows["won"] = np.where(rows["side"] == "YES", rows["result"], 1 - rows["result"])
    return rows


def settle(rows, fee_fn):
    rows = rows.copy()
    rows["pnl"] = rows["won"] - rows["price"] - fee_fn(rows["price"], rows["fee_mult"].fillna(1.0))
    return rows


# --- A. maker orders ----------------------------------------------------------------------

def maker(preds, cities, slot):
    lq = later_quotes(cities, slot)
    later = {k: g for k, g in lq.groupby("ticker")} if len(lq) else {}
    bid, ask = preds["yes_bid"], preds["yes_ask"]
    lim_yes = np.minimum(bid + 0.01, ask - 0.01).where(ask - bid >= 0.02, bid)   # never cross the spread
    lim_no = np.minimum((1 - ask) + 0.01, (1 - bid) - 0.01).where(ask - bid >= 0.02, 1 - ask)
    orders = pick(preds, "p_blend", lim_yes, lim_no, maker_fee)

    def filled(r):
        g = later.get(r.ticker)
        if g is None:
            return False
        if r.side == "YES":       # someone sold YES at or below our bid
            return bool((g["yes_ask"] <= r.price + 1e-9).any())
        return bool((g["yes_bid"] >= 1 - r.price - 1e-9).any())   # someone bought YES from us

    orders["filled"] = [filled(r) for r in orders.itertuples()]
    fills = settle(orders[orders["filled"]], maker_fee)
    return orders, fills


# --- B. new information --------------------------------------------------------------------

def bias14(preds):
    """Each city's mean forecast error over the 14 days ending 2 days before the market day
    (the day before isn't settled yet at a day-before entry)."""
    d = preds.drop_duplicates(["series", "date"]).dropna(subset=["mu", "observed_high"])
    out = {}
    for s, g in d.groupby("series"):
        e = (g.set_index("date")["observed_high"] - g.set_index("date")["mu"]).sort_index()
        e = e.reindex(pd.date_range(e.index.min(), e.index.max()))
        out[s] = e.rolling(14, min_periods=7).mean().shift(2)
    return pd.Series([out.get(s, pd.Series(dtype=float)).get(dt, np.nan) for s, dt in zip(preds["series"], preds["date"])],
                     index=preds.index)


def probs(preds, mu):
    b = [bracket_bounds(t, f, c) for t, f, c in zip(preds["strike_type"], preds["floor_strike"], preds["cap_strike"])]
    lo, hi = np.array([x[0] for x in b]), np.array([x[1] for x in b])
    s = preds["sigma"].values
    return stats.norm.cdf((hi - mu) / s) - stats.norm.cdf((lo - mu) / s)


def walk_blend(preds, features):
    """Refit a logistic blend every month on all earlier months, like the backtest does."""
    out = pd.Series(np.nan, index=preds.index)
    X = features(preds)
    ok = has_quote(preds) & X.notna().all(axis=1)
    months = preds["date"].dt.to_period("M")
    for m in sorted(months.unique()):
        train = ok & (months < m)
        if preds.loc[train, "date"].nunique() < config.MIN_BLEND_DAYS:
            continue
        lr = LogisticRegression(C=1.0, max_iter=500).fit(X[train], preds.loc[train, "result"])
        test = ok & (months == m)
        if test.any():
            out[test] = lr.predict_proba(X[test])[:, 1]
    return out


def info_variants(preds):
    p = preds.copy()
    p["bias"] = bias14(p)
    p["p_model_bc"] = probs(p, (p["mu"] + p["bias"].fillna(0)).values)
    lm, lk = logit(p["p_model"]), logit(p["mid"])
    base = lambda d: pd.DataFrame({"m": lm, "k": lk})
    sp = p["model_spread"].fillna(p["model_spread"].median())
    disagree = lambda d: pd.DataFrame({"m": lm, "k": lk, "ms": lm * sp, "ks": lk * sp})
    biasfix = lambda d: pd.DataFrame({"m": logit(p["p_model_bc"]), "k": lk})
    both = lambda d: pd.DataFrame({"m": logit(p["p_model_bc"]), "k": lk, "ms": logit(p["p_model_bc"]) * sp,
                                   "ks": lk * sp})
    for name, f in (("blend_base", base), ("blend_disagree", disagree), ("blend_bias", biasfix), ("blend_both", both)):
        p[name] = walk_blend(p, f)
    return p


# --- C. narrow focus ------------------------------------------------------------------------

def narrow(trades, window=180, min_trades=20):
    """Keep a trade only if its city's trades in the previous `window` days made money."""
    keep = []
    for r in trades.itertuples():
        past = trades[(trades["series"] == r.series) & (trades["date"] < r.date - pd.Timedelta(days=1))
                      & (trades["date"] >= r.date - pd.Timedelta(days=window))]
        keep.append(len(past) >= min_trades and (past["pnl"] / past["price"]).mean() > 0)
    return trades[np.array(keep, dtype=bool)]


# --- run ------------------------------------------------------------------------------------

def run():
    cities = load_cities()
    slots = ["d1_12", "d0_05", "d0_08"]
    cache = predictions(cities, slots)
    out = {"generated": pd.Timestamp.now().isoformat(timespec="minutes"), "recent_start": f"{RECENT_START:%Y-%m-%d}",
           "slots": {}}
    for slot in slots:
        preds = cache[slot]
        start, end = preds["date"].min(), preds["date"].max()
        periods = {"full": (start, end), "recent": (RECENT_START, end)}
        ask_y, ask_n = preds["yes_ask"], 1 - preds["yes_bid"]
        base = settle(pick(preds, "p_blend", ask_y, ask_n, taker_fee), taker_fee)
        res = {"label": config.ENTRY_TIMES[slot][1], "variants": {}}

        def add(name, trades, note="", **extra):
            res["variants"][name] = {"note": note, **extra, **{k: score(trades, *v) for k, v in periods.items()}}

        add("baseline", base, "Today's rule: pay the ask, taker fee")
        if slot in LATER:
            orders, fills = maker(preds, cities, slot)
            add("maker", fills, "Limit order a cent above the bid; maker fee; filled only if a later price crossed it",
                fill_rate=float(orders["filled"].mean()) if len(orders) else 0.0, orders=int(len(orders)))
        p = info_variants(preds)
        for name, note in (("blend_base", "Blend refit (check: should match baseline)"),
                           ("blend_disagree", "Blend that knows how much the models disagree"),
                           ("blend_bias", "Forecast corrected for each city's recent bias"),
                           ("blend_both", "Both of the above")):
            add(name, settle(pick(p, name, ask_y, ask_n, taker_fee), taker_fee), note)
        add("narrow", narrow(base), "Only cities whose last 180 days of backtest trades made money")
        out["slots"][slot] = res
        print(f"\n== {res['label']}")
        for k, v in res["variants"].items():
            f, r = v["full"], v["recent"]
            print(f"  {k:<15} full {f['bets']:>5} bets {f.get('ret', 0) * 100:+5.1f}c/$  ${f.get('per_year', 0):>7,.0f}/yr "
                  f"[{f.get('range', [0, 0])[0]:>7,.0f},{f.get('range', [0, 0])[1]:>7,.0f}] | recent {r['bets']:>4} bets "
                  f"{r.get('ret', 0) * 100:+5.1f}c/$ ${r.get('per_year', 0):>7,.0f}/yr "
                  f"[{r.get('range', [0, 0])[0]:>7,.0f},{r.get('range', [0, 0])[1]:>7,.0f}]"
                  + (f"  fill {v['fill_rate']:.0%}" if "fill_rate" in v else ""))
    json.dump(out, open(os.path.join(config.RESULTS_DIR, "experiments.json"), "w"), indent=2, default=float)
    return out


if __name__ == "__main__":
    sys.exit(run() and 0)

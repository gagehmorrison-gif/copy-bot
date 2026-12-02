"""
Polymarket SPORTS copy-trade bot (paper trading).
Follows sharp sports bettors only, copies pre-game bets in big markets.

Every run (every 10 minutes via GitHub Actions):
  1. Once a day, rebuilds the list of sharp wallets to follow (wallets.json).
  2. Checks what those wallets bought or sold since the last run.
  3. Logs a $10 paper copy of each real buy - at the price YOU could get now,
     not the price they got - unless the price already ran away.
  4. Closes your paper copy when they sell, settles copies when markets end.
  5. Rewrites scorecard.md.

Uses only built-in Python - nothing to install.
"""

import csv
import json
import os
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

# ---------------- Settings you can tweak ----------------
NUM_WALLETS = 300         # follow EVERY wallet that passes the bar (up to 300)
TOP_TIER = 20             # the best 20 get full-size copies; the rest get half-size
# --- The bar a wallet must clear (strict, so luck can't sneak through) ---
MIN_CLOSED_BETS = 200     # at least 200 finished sports bets
MIN_PROFIT = 5000         # at least $5K total profit
MIN_MONTHS = 6            # betting for at least 6 different months
MIN_GOOD_MONTHS = 0.6     # profitable in at least 60% of those months
MIN_ROI = 0.03            # makes at least 3 cents per dollar bet
MIN_SKILL_SCORE = 2.5     # beat the odds by enough that luck is very unlikely (see below)
MAX_ONE_BET_SHARE = 0.35  # no more than 35% of profit from a single lucky bet
ACTIVE_DAYS = 30          # must have bet in the last 30 days
MAX_BOTH_SIDES = 0.25     # skip wallets that buy both sides a lot (market makers)
SKIP_TOP_FAMOUS = 0       # set to 10 to skip the 10 most famous (most copied) wallets
MIN_THEIR_BET = 300       # only copy bets where they put in at least $300
MAX_CHASE = 0.05          # skip if price already jumped 5+ cents above what they paid
MAX_PRICE = 0.95          # skip near-locks
START_BANKROLL = 1000.0   # paper bankroll to start with
BET_PCT = 0.05            # bet 5% of the current bankroll (tier B gets half)
MAX_OPEN_PCT = 0.50       # never have more than half the bankroll in open bets
DASHBOARD_FILE = "index.html"
REFRESH_HOURS = 24        # how often to rebuild the wallet list
SPORTS_ONLY = True        # only grade and copy sports bets
PREGAME_ONLY = True       # skip bets placed after the game started
MIN_MARKET_VOLUME = 25000 # only copy in big-enough markets (so our bet won't move the price)
SPORTS_TAGS = ("nfl", "nba", "cfb", "ncaa", "cbb", "mlb", "nhl", "epl", "ufc", "mls",
               "soccer", "football", "basketball", "baseball", "hockey", "tennis", "golf",
               "laliga", "serie-a", "bundesliga", "ligue-1", "ucl", "uefa", "wnba", "boxing", "f1")
# --------------------------------------------------------

HERE = os.path.dirname(os.path.abspath(__file__))
WALLETS_FILE = os.path.join(HERE, "wallets.json")
MANUAL_FILE = os.path.join(HERE, "wallets_manual.txt")   # optional: paste wallets you want, one per line
STATE_FILE = os.path.join(HERE, "state.json")
COPIES_FILE = os.path.join(HERE, "copies.csv")
SCORECARD_FILE = os.path.join(HERE, "scorecard.md")

DATA = "https://data-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
GAMMA = "https://gamma-api.polymarket.com"

FIELDS = [
    "copied_at", "wallet", "wallet_name", "market", "outcome", "condition_id",
    "outcome_index", "token_id", "their_price", "our_price", "their_bet",
    "stake", "status", "exit_price", "profit", "closed_at",
]


# ---------------- Helpers ----------------

def is_sports(row):
    text = " ".join(str(row.get(k) or "") for k in
                    ("slug", "eventSlug", "event_slug", "title", "category")).lower()
    return any(t in text.replace("_", "-") for t in SPORTS_TAGS)


def market_info(condition_id):
    """Gamma hides finished markets unless closed=true is asked for, so try both."""
    for extra in ({}, {"closed": "true"}):
        try:
            m = as_list(get_json(f"{GAMMA}/markets", {"condition_ids": condition_id, **extra}))
            if m:
                return m[0]
        except Exception:
            pass
    return {}


def pages(url, params, max_rows, page_size=500):
    """Data API v2 pages with a cursor (offset was removed)."""
    out, params = [], dict(params, limit=min(page_size, max_rows))
    while len(out) < max_rows:
        d = get_json(url, params)
        out += as_list(d)
        cur = (d.get("pagination") or {}).get("next_cursor") if isinstance(d, dict) else None
        if not cur:
            break
        params = {k: v for k, v in params.items() if k != "limit"}
        params["cursor"] = cur
    return out[:max_rows]


def get_json(url, params=None):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "poly-copy-bot/1.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            if attempt == 2:
                raise
            time.sleep(2)


def as_list(x):
    if isinstance(x, list):
        return x
    if isinstance(x, dict):
        for k in ("data", "results", "leaderboard", "positions", "trades"):
            if isinstance(x.get(k), list):
                return x[k]
    return []


def wallet_of(row):
    return (row.get("user_id") or row.get("proxy_wallet") or row.get("proxyWallet")
            or row.get("address") or row.get("user") or "").lower()


def load(path, default):
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return default


def save(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, indent=2)


def now_utc():
    return datetime.now(timezone.utc)


def stamp():
    return now_utc().strftime("%Y-%m-%d %H:%M")


# ---------------- Step 1: find the sharp wallets ----------------

def candidate_wallets():
    """Pull a big pool of profitable wallets from the leaderboards."""
    pool, famous = {}, []
    for period in ("all", "month", "week", "day"):
        try:
            rows = pages(f"{DATA}/v2/leaderboard", {"time_period": period, "sort_by": "PNL"}, 1000)
        except Exception as e:
            print(f"Leaderboard {period} failed: {e}")
            continue
        for r in rows:
            w = wallet_of(r)
            if not w:
                continue
            pool.setdefault(w, r.get("user_name") or r.get("userName") or r.get("name") or w[:10])
            if period == "all":
                famous.append(w)
    if not pool:
        raise RuntimeError("Polymarket leaderboard returned nobody - the API may have changed")
    if os.path.exists(MANUAL_FILE):
        for line in open(MANUAL_FILE):
            w = line.strip().lower()
            if w.startswith("0x"):
                pool.setdefault(w, w[:10])
    return pool, famous[:SKIP_TOP_FAMOUS]


def closed_bets(wallet):
    """Every finished bet, newest first. 'CLOSED' alone leaves out losing bets the wallet
    never cashed out (they sit as 'REDEEMABLE'), which would make losers look sharp,
    so both are pulled and graded on total profit."""
    out = []
    for status in ("CLOSED", "REDEEMABLE"):
        try:
            out += pages(f"{DATA}/v2/positions", {
                "user": wallet, "status": status, "sort_by": "TIMESTAMP"}, 1000)
        except Exception:
            pass
    out.sort(key=lambda b: b.get("last_event_at") or 0, reverse=True)
    return out[:1000]


def looks_like_market_maker(wallet):
    """Market makers buy both sides of the same market. Real bettors mostly don't."""
    try:
        trades = as_list(get_json(f"{DATA}/v2/trades", {"user": wallet, "limit": 500}))
    except Exception:
        return False
    sides = defaultdict(set)
    for t in trades:
        if str(t.get("side", "")).upper() == "BUY":
            sides[t.get("condition_id")].add(t.get("outcome_index"))
    if not sides:
        return False
    both = sum(1 for s in sides.values() if len(s) > 1)
    return both / len(sides) > MAX_BOTH_SIDES


def grade_wallet(wallet):
    """Strict grading. The key test is the 'skill score': it compares how many bets the
    wallet actually won vs. how many it SHOULD have won at the prices it paid.
    A bettor who buys at 40c should win ~40% of the time. Winning way more than the
    prices said, over hundreds of bets, is very hard to do by luck."""
    bets = closed_bets(wallet)
    if SPORTS_ONLY:
        bets = [b for b in bets if is_sports(b)]
    if len(bets) < MIN_CLOSED_BETS:
        return None
    total, staked, biggest, wins = 0.0, 0.0, 0.0, 0
    expected, variance = 0.0, 0.0
    by_month = defaultdict(float)
    newest = 0
    for b in bets:
        pnl = float(b.get("total_pnl") or 0)
        price = float(b.get("avg_price") or 0)
        shares = float(b.get("total_size") or 0)
        total += pnl
        biggest = max(biggest, pnl)
        staked += price * shares
        wins += pnl > 0
        if 0 < price < 1:
            expected += price
            variance += price * (1 - price)
        ts = b.get("last_event_at") or b.get("end_date")
        try:
            ts = int(ts)
            ts = ts if ts < 1e12 else ts / 1000
            newest = max(newest, ts)
            month = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m")
        except Exception:
            month = str(ts)[:7] or "unknown"
        by_month[month] += pnl
    months = len(by_month)
    good = sum(1 for v in by_month.values() if v > 0) / max(1, months)
    roi = total / staked if staked else 0
    skill = (wins - expected) / variance ** 0.5 if variance else 0
    recent = newest and (now_utc().timestamp() - newest) < ACTIVE_DAYS * 86400
    checks = [
        total >= MIN_PROFIT,
        months >= MIN_MONTHS,
        good >= MIN_GOOD_MONTHS,
        roi >= MIN_ROI,
        skill >= MIN_SKILL_SCORE,
        biggest <= MAX_ONE_BET_SHARE * total,
        recent,
    ]
    if not all(checks):
        return None
    return {"profit": round(total), "closed_bets": len(bets),
            "win_rate": round(wins / len(bets), 3), "good_months": round(good, 2),
            "months": months, "roi": round(roi, 3), "skill": round(skill, 2)}


def safe_grade(wallet):
    try:
        return grade_wallet(wallet)
    except Exception as e:
        print("  couldn't grade", wallet, e)
        return None


def refresh_wallets():
    pool, famous = candidate_wallets()
    print(f"Checking {len(pool)} candidate wallets...")
    todo = [w for w in pool if w not in famous]
    with ThreadPoolExecutor(max_workers=8) as ex:   # 8 at a time so the first run fits in time
        grades = dict(zip(todo, ex.map(safe_grade, todo)))
    graded = []
    for w, name in pool.items():
        g = grades.get(w)
        if not g:
            continue
        if looks_like_market_maker(w):
            print("  skip (market maker):", name)
            continue
        g.update(wallet=w, name=name)
        # Steady beats lucky: reward profit, number of bets, and monthly consistency
        g["score"] = g["skill"]  # rank by how sure we are it's skill, not luck
        graded.append(g)
    graded.sort(key=lambda g: g["score"], reverse=True)
    picked = graded[:NUM_WALLETS]
    for i, g in enumerate(picked):
        g["tier"] = "A" if i < TOP_TIER else "B"
    save(WALLETS_FILE, {"updated": now_utc().isoformat(), "wallets": picked})
    print(f"Following {len(picked)} wallets")
    return picked


def get_wallets():
    data = load(WALLETS_FILE, None)
    if data and data.get("wallets"):
        age = now_utc() - datetime.fromisoformat(data["updated"])
        if age.total_seconds() < REFRESH_HOURS * 3600:
            return data["wallets"]
    try:
        return refresh_wallets()
    except Exception as e:
        if not (data or {}).get("wallets"):
            raise   # no old list to fall back on: fail the run so it shows a red X
        print("Wallet refresh failed, keeping old list:", e)
        return data["wallets"]


# ---------------- Step 2-4: copy, close, settle ----------------

def price_now(token_id, side):
    """side='BUY' -> what we'd pay. side='SELL' -> what we'd get."""
    # The CLOB's /price names the side of the resting order: side=SELL is the best ask
    # (what a buyer pays), side=BUY is the best bid (what a seller gets). So flip it.
    book_side = "SELL" if side == "BUY" else "BUY"
    try:
        p = float(get_json(f"{CLOB}/price", {"token_id": token_id, "side": book_side})["price"])
        return p if p > 0 else None   # 0 means nobody is offering that side
    except Exception:
        return None


def load_copies():
    if not os.path.exists(COPIES_FILE):
        return []
    with open(COPIES_FILE, newline="") as f:
        return list(csv.DictReader(f))


def save_copies(rows):
    with open(COPIES_FILE, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)


def close_copy(c, exit_price, why):
    stake, paid = float(c["stake"]), float(c["our_price"])
    c["exit_price"] = round(exit_price, 3)
    c["profit"] = round(stake / paid * exit_price - stake, 2)
    c["status"] = why
    c["closed_at"] = stamp()


def bankroll_now(copies):
    return START_BANKROLL + sum(float(c["profit"]) for c in copies if c["status"] != "open")


def check_wallets(wallets, copies, state):
    first_run = not state
    open_by_key = {(c["wallet"], c["token_id"]): c for c in copies if c["status"] == "open"}
    for wal in wallets:
        w, name = wal["wallet"], wal["name"]
        last = state.get(w, 0)
        try:
            trades = as_list(get_json(f"{DATA}/v2/trades", {"user": w, "limit": 100}))
        except Exception as e:
            print("Couldn't get trades for", name, e)
            continue
        new = sorted((t for t in trades if int(t.get("timestamp", 0)) > last),
                     key=lambda t: int(t.get("timestamp", 0)))
        if new:
            state[w] = int(new[-1]["timestamp"])
        if first_run or not last:
            continue  # first time seeing this wallet: just mark where we are, don't copy old trades
        for t in new:
            token = str(t.get("token_id") or t.get("asset"))
            side = str(t.get("side", "")).upper()
            their_price = float(t.get("price") or 0)
            their_bet = float(t.get("size") or 0) * their_price
            key = (w, token)
            if side == "SELL" and key in open_by_key:
                bid = price_now(token, "SELL")
                if bid is not None:
                    close_copy(open_by_key.pop(key), bid, "sold (they sold)")
                    print(f"CLOSED copy of {name}: {t.get('title')}")
                continue
            if side != "BUY" or their_bet < MIN_THEIR_BET or key in open_by_key:
                continue
            if SPORTS_ONLY and not is_sports(t):
                continue
            info = market_info(t.get("condition_id"))
            vol = float(info.get("volumeNum") or info.get("volume") or 0)
            if info and vol < MIN_MARKET_VOLUME:
                print(f"  skipped (small market ${vol:,.0f}): {t.get('title')}")
                continue
            start = info.get("gameStartTime") or info.get("startTime")
            if PREGAME_ONLY and start:
                try:
                    st = datetime.fromisoformat(str(start).replace("Z", "+00:00").replace(" ", "T"))
                    if st.tzinfo is None:
                        st = st.replace(tzinfo=timezone.utc)
                    if datetime.fromtimestamp(int(t["timestamp"]), timezone.utc) >= st or now_utc() >= st:
                        print(f"  skipped (game already started): {t.get('title')}")
                        continue
                except Exception:
                    pass
            bank = bankroll_now(copies)
            in_play = sum(float(c["stake"]) for c in copies if c["status"] == "open")
            stake = round(bank * BET_PCT * (1 if wal.get("tier", "A") == "A" else 0.5), 2)
            if stake <= 0 or in_play + stake > bank * MAX_OPEN_PCT:
                print(f"  skipped (too much already in open bets): {t.get('title')}")
                continue
            ours = price_now(token, "BUY")
            if ours is None or ours > MAX_PRICE or ours - their_price > MAX_CHASE:
                print(f"  skipped (price ran to {ours}): {t.get('title')}")
                continue
            c = {
                "copied_at": stamp(), "wallet": w, "wallet_name": name,
                "market": t.get("title"), "outcome": t.get("outcome"),
                "condition_id": t.get("condition_id"), "outcome_index": t.get("outcome_index"),
                "token_id": token, "their_price": round(their_price, 3),
                "our_price": round(ours, 3), "their_bet": round(their_bet),
                "stake": stake, "status": "open", "exit_price": "", "profit": "", "closed_at": "",
            }
            copies.append(c)
            open_by_key[key] = c
            print(f"NEW COPY: {name} bought {t.get('outcome')} @ {their_price:.2f}, "
                  f"we get {ours:.2f} - {t.get('title')}")


def settle(copies):
    for c in copies:
        if c["status"] != "open":
            continue
        m = market_info(c["condition_id"])
        if not m or not m.get("closed"):
            continue
        try:
            prices = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
            idx = int(c["outcome_index"])
        except Exception:
            continue
        if len(prices) <= idx or max(prices) < 0.99:
            continue
        close_copy(c, prices[idx], "settled")
        print(f"SETTLED: {c['profit']} - {c['market']}")


# ---------------- Step 5: scorecard ----------------

def write_scorecard(copies, wallets):
    done = [c for c in copies if c["status"] != "open"]
    open_ = [c for c in copies if c["status"] == "open"]
    profit = sum(float(c["profit"]) for c in done)
    staked = sum(float(c["stake"]) for c in done)
    wins = sum(1 for c in done if float(c["profit"]) > 0)
    chase = [float(c["our_price"]) - float(c["their_price"]) for c in copies]
    by_wallet = defaultdict(lambda: [0, 0.0])
    for c in done:
        by_wallet[c["wallet_name"]][0] += 1
        by_wallet[c["wallet_name"]][1] += float(c["profit"])

    L = [
        "# Copy-Trade Bot Scorecard",
        f"_Last updated {stamp()} UTC — following {len(wallets)} wallets_",
        "",
        "## The big picture",
        f"- **Finished copies:** {len(done)}  |  **Still open:** {len(open_)}",
        f"- **Record:** {wins} wins, {len(done) - wins} losses",
        f"- **Paper bankroll:** ${START_BANKROLL + profit:,.2f} (started at ${START_BANKROLL:,.0f})",
        f"- **Paper profit:** ${profit:,.2f} on ${staked:,.2f} bet"
        + (f" (**{profit / staked * 100:+.1f}%**)" if staked else ""),
        f"- **Average price jump before we got in:** {(sum(chase) / len(chase) * 100 if chase else 0):.1f}¢",
        "",
        "**How to read this:** green % after 50+ finished copies = copying works. "
        "Check the wallet table too — drop wallets that lose you money.",
        "",
        "## How each wallet is doing for you",
        "| Wallet | Finished copies | Profit |", "|---|---|---|",
    ]
    for name, (n, p) in sorted(by_wallet.items(), key=lambda x: -x[1][1]):
        L.append(f"| {name} | {n} | ${p:,.2f} |")
    L += ["", "## Last 20 finished", "| Result | Wallet | Bet | Paid | Exit | Profit |", "|---|---|---|---|---|---|"]
    for c in done[-20:][::-1]:
        L.append(f"| {'✅' if float(c['profit']) > 0 else '❌'} | {c['wallet_name']} | "
                 f"{c['outcome']} — {c['market']} | {c['our_price']} | {c['exit_price']} | {c['profit']} |")
    L += ["", "## Open copies", "| Wallet | Bet | They paid | We paid |", "|---|---|---|---|"]
    for c in open_:
        L.append(f"| {c['wallet_name']} | {c['outcome']} — {c['market']} | {c['their_price']} | {c['our_price']} |")
    L += ["", "## Wallets being followed", "| Tier | Name | Skill score | Profit | Cents per $ | Finished bets | Win rate | Good months |", "|---|---|---|---|---|---|---|---|"]
    for w in wallets:
        L.append(f"| {w.get('tier', 'A')} | {w['name']} | {w.get('skill', '')} | ${w['profit']:,} | "
                 f"{w.get('roi', 0)*100:.1f}c | {w['closed_bets']} | "
                 f"{w['win_rate']*100:.0f}% | {w['good_months']*100:.0f}% |")
    with open(SCORECARD_FILE, "w") as f:
        f.write("\n".join(L) + "\n")


# ---------------- Live dashboard (index.html) ----------------

def write_dashboard(copies, wallets):
    done = sorted((c for c in copies if c["status"] != "open"), key=lambda c: c["closed_at"])
    open_ = [c for c in copies if c["status"] == "open"]
    bank = START_BANKROLL
    points = [{"t": (done[0]["copied_at"] if done else stamp()), "v": round(bank, 2)}]
    for c in done:
        bank += float(c["profit"])
        points.append({"t": c["closed_at"], "v": round(bank, 2), "m": c["market"], "p": float(c["profit"])})
    wins = sum(1 for c in done if float(c["profit"]) > 0)
    staked = sum(float(c["stake"]) for c in done)
    profit = bank - START_BANKROLL
    today = now_utc().strftime("%Y-%m-%d")
    today_p = sum(float(c["profit"]) for c in done if c["closed_at"].startswith(today))
    recent = [{"w": float(c["profit"]) > 0, "m": f"{c['outcome']} — {c['market']}", "p": float(c["profit"]),
               "who": c["wallet_name"], "at": c["closed_at"]} for c in done[-15:][::-1]]
    opens = [{"m": f"{c['outcome']} — {c['market']}", "s": float(c["stake"]), "pr": c["our_price"],
              "who": c["wallet_name"]} for c in open_]
    data = {
        "bank": round(bank, 2), "start": START_BANKROLL, "profit": round(profit, 2),
        "pct": round(profit / START_BANKROLL * 100, 1), "today": round(today_p, 2),
        "wins": wins, "losses": len(done) - wins,
        "edge": round(profit / staked * 100, 1) if staked else 0,
        "in_play": round(sum(float(c["stake"]) for c in open_), 2),
        "following": len(wallets), "updated": stamp() + " UTC",
        "points": points, "recent": recent, "opens": opens,
    }
    html = DASH_TEMPLATE.replace("__DATA__", json.dumps(data))
    with open(os.path.join(HERE, DASHBOARD_FILE), "w") as f:
        f.write(html)


DASH_TEMPLATE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="300">
<title>Copy Bot</title>
<style>
.viz-root{color-scheme:light;--surface-1:#fff;--page:#f9f9f9;--text-primary:#191919;--text-secondary:#666;
 --series-1:#257de0;--grid:#e7e7e7;--axis:#c2c2c2;--up:#006c10;--down:#b3261e;--ring:rgba(11,11,11,.10)}
@media (prefers-color-scheme:dark){:root .viz-root{color-scheme:dark;--surface-1:#191919;--page:#0b0b0b;
 --text-primary:#efefef;--text-secondary:#9c9c9c;--series-1:#338ced;--grid:#303030;--axis:#474747;
 --up:#53c556;--down:#ff8a80;--ring:rgba(255,255,255,.10)}}
*{box-sizing:border-box}body{margin:0;font:15px/1.4 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
.viz-root{background:var(--page);color:var(--text-primary);min-height:100vh;padding:16px;max-width:760px;margin:0 auto}
h1{font-size:15px;font-weight:600;color:var(--text-secondary);margin:4px 0 2px}
.hero{font-size:44px;font-weight:700;letter-spacing:-.02em;font-variant-numeric:tabular-nums}
.delta{font-size:15px;font-weight:600}.up{color:var(--up)}.down{color:var(--down)}
.sub{color:var(--text-secondary);font-size:13px}
.card{background:var(--surface-1);border:1px solid var(--ring);border-radius:12px;padding:14px;margin-top:14px}
.tiles{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;margin-top:14px}
@media(min-width:600px){.tiles{grid-template-columns:repeat(4,1fr)}}
.tile{background:var(--surface-1);border:1px solid var(--ring);border-radius:12px;padding:12px}
.tile .k{font-size:12px;color:var(--text-secondary)}.tile .v{font-size:20px;font-weight:650;font-variant-numeric:tabular-nums}
#chart{position:relative}svg{display:block;width:100%;height:240px}
.tip{position:absolute;pointer-events:none;background:var(--surface-1);border:1px solid var(--ring);border-radius:8px;
 padding:6px 9px;font-size:12px;box-shadow:0 2px 8px rgba(0,0,0,.15);display:none;white-space:nowrap}
.row{display:flex;justify-content:space-between;gap:10px;padding:8px 0;border-top:1px solid var(--grid);font-size:14px}
.row:first-of-type{border-top:0}.row .m{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.row .p{font-variant-numeric:tabular-nums;font-weight:600;flex:none}
h2{font-size:14px;margin:0 0 6px}
</style></head>
<body><div class="viz-root">
<h1>Paper bankroll</h1>
<div class="hero" id="bank"></div>
<div><span class="delta" id="delta"></span> <span class="sub" id="since"></span></div>
<div class="tiles">
 <div class="tile"><div class="k">Today</div><div class="v" id="today"></div></div>
 <div class="tile"><div class="k">Record</div><div class="v" id="rec"></div></div>
 <div class="tile"><div class="k">Profit per $ bet</div><div class="v" id="edge"></div></div>
 <div class="tile"><div class="k">In open bets</div><div class="v" id="inplay"></div></div>
</div>
<div class="card"><h2>Bankroll over time</h2><div id="chart"><svg id="svg"></svg><div class="tip" id="tip"></div></div></div>
<div class="card"><h2>Latest results</h2><div id="recent"></div></div>
<div class="card"><h2>Open bets</h2><div id="opens"></div></div>
<p class="sub" id="upd"></p>
</div>
<script>
const D=__DATA__;
const $=id=>document.getElementById(id);
const money=v=>(v<0?'-':'')+'$'+Math.abs(v).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
const sign=v=>(v>0?'+':'')+money(v);
$('bank').textContent=money(D.bank);
const dl=$('delta');dl.textContent=(D.profit>=0?'▲ ':'▼ ')+sign(D.profit)+' ('+(D.pct>0?'+':'')+D.pct+'%)';
dl.className='delta '+(D.profit>=0?'up':'down');
$('since').textContent='since start ('+money(D.start)+')';
const td=$('today');td.textContent=sign(D.today);td.className='v '+(D.today>0?'up':D.today<0?'down':'');
$('rec').textContent=D.wins+'–'+D.losses;
$('edge').textContent=(D.edge>0?'+':'')+D.edge+'%';
$('inplay').textContent=money(D.in_play);
$('upd').textContent='Following '+D.following+' sharp bettors · updated '+D.updated+' · refreshes every 5 min';
function rows(el,items,fn,empty){el.innerHTML=items.length?items.map(fn).join(''):'<div class="sub">'+empty+'</div>'}
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
rows($('recent'),D.recent,r=>'<div class="row"><span class="m">'+(r.w?'✅ ':'❌ ')+esc(r.m)+'</span><span class="p '+(r.p>=0?'up':'down')+'">'+sign(r.p)+'</span></div>','No finished bets yet.');
rows($('opens'),D.opens,o=>'<div class="row"><span class="m">'+esc(o.m)+'</span><span class="p">'+money(o.s)+' @ '+o.pr+'</span></div>','No open bets right now.');
// chart
const svg=$('svg'),tip=$('tip'),P=D.points;
function draw(){
 const W=svg.clientWidth||600,H=240,L=56,R=12,T=12,B=26;svg.setAttribute('viewBox','0 0 '+W+' '+H);
 const vs=P.map(p=>p.v);let lo=Math.min(...vs,D.start),hi=Math.max(...vs,D.start);if(hi-lo<1){hi+=10;lo-=10}
 const pad=(hi-lo)*.1;lo-=pad;hi+=pad;
 const x=i=>L+(P.length<2?0:(W-L-R)*i/(P.length-1)),y=v=>T+(H-T-B)*(1-(v-lo)/(hi-lo));
 let g='';const css=k=>getComputedStyle(document.querySelector('.viz-root')).getPropertyValue(k);
 for(let k=0;k<=4;k++){const v=lo+(hi-lo)*k/4,yy=y(v);
  g+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+yy+'" y2="'+yy+'" stroke="'+css('--grid')+'" stroke-width="1"/>';
  g+='<text x="'+(L-8)+'" y="'+(yy+4)+'" text-anchor="end" font-size="11" fill="'+css('--text-secondary')+'">$'+Math.round(v).toLocaleString()+'</text>'}
 g+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+y(D.start)+'" y2="'+y(D.start)+'" stroke="'+css('--axis')+'" stroke-dasharray="4 4"/>';
 g+='<text x="'+L+'" y="'+(H-8)+'" font-size="11" fill="'+css('--text-secondary')+'">'+esc(P[0].t.slice(0,10))+'</text>';
 g+='<text x="'+(W-R)+'" y="'+(H-8)+'" text-anchor="end" font-size="11" fill="'+css('--text-secondary')+'">'+esc(P[P.length-1].t.slice(0,10))+'</text>';
 const d=P.map((p,i)=>(i?'L':'M')+x(i).toFixed(1)+' '+y(p.v).toFixed(1)).join(' ');
 g+='<path d="'+d+'" fill="none" stroke="'+css('--series-1')+'" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>';
 g+='<line id="xh" y1="'+T+'" y2="'+(H-B)+'" stroke="'+css('--axis')+'" visibility="hidden"/>';
 g+='<circle id="dot" r="5" fill="'+css('--series-1')+'" stroke="'+css('--surface-1')+'" stroke-width="2" visibility="hidden"/>';
 svg.innerHTML=g;
 const move=e=>{const r=svg.getBoundingClientRect(),cx=(e.touches?e.touches[0].clientX:e.clientX)-r.left;
  const i=Math.max(0,Math.min(P.length-1,Math.round((cx-L)/((W-L-R)/Math.max(1,P.length-1)))));
  const p=P[i],px=x(i),py=y(p.v);
  svg.querySelector('#xh').setAttribute('x1',px);svg.querySelector('#xh').setAttribute('x2',px);svg.querySelector('#xh').setAttribute('visibility','visible');
  const dt=svg.querySelector('#dot');dt.setAttribute('cx',px);dt.setAttribute('cy',py);dt.setAttribute('visibility','visible');
  tip.innerHTML='<b>'+money(p.v)+'</b><br><span class="sub">'+esc(p.t)+'</span>'+(p.m?'<br>'+(p.p>=0?'+':'')+money(p.p)+' · '+esc(p.m).slice(0,40):'');
  tip.style.display='block';tip.style.left=Math.min(px+10,r.width-tip.offsetWidth-4)+'px';tip.style.top=Math.max(0,py-50)+'px'};
 svg.onmousemove=move;svg.ontouchstart=move;svg.ontouchmove=move;
 svg.onmouseleave=()=>{tip.style.display='none';svg.querySelector('#xh').setAttribute('visibility','hidden');svg.querySelector('#dot').setAttribute('visibility','hidden')};
}
draw();addEventListener('resize',draw);
</script></body></html>"""


def main():
    wallets = get_wallets()
    copies = load_copies()
    state = load(STATE_FILE, {})
    check_wallets(wallets, copies, state)
    settle(copies)
    save(STATE_FILE, state)
    save_copies(copies)
    write_scorecard(copies, wallets)
    write_dashboard(copies, wallets)
    print(f"Done. {len(copies)} copies logged.")


if __name__ == "__main__":
    main()

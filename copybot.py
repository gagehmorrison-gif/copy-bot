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
USE_POLYMARKET_LEAGUES = True   # also count every league on Polymarket's official sports list
SKIP_LEAGUES = ("cs2", "lol", "lol-wild-rift", "dota2", "val", "ow", "owq", "r6siege", "pubg",
                "codmw", "mlbb", "lec", "lpl", "chess", "poker")   # esports + games: not counted
# --------------------------------------------------------

HERE = os.path.dirname(os.path.abspath(__file__))
WALLETS_FILE = os.path.join(HERE, "wallets.json")
MANUAL_FILE = os.path.join(HERE, "wallets_manual.txt")   # optional: paste wallets you want, one per line
STATE_FILE = os.path.join(HERE, "state.json")
COPIES_FILE = os.path.join(HERE, "copies.csv")
SCORECARD_FILE = os.path.join(HERE, "scorecard.md")
ACTIVITY_FILE = os.path.join(HERE, "activity.json")   # feed shown on the dashboard

DATA = "https://data-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
GAMMA = "https://gamma-api.polymarket.com"

FIELDS = [
    "copied_at", "wallet", "wallet_name", "market", "outcome", "condition_id",
    "outcome_index", "token_id", "their_price", "our_price", "their_bet",
    "stake", "status", "exit_price", "profit", "closed_at", "event_slug",
]

ACTIVITY = []   # what happened this run, newest last


def log(kind, who, wallet, bet, note):
    ACTIVITY.append({"at": stamp(), "k": kind, "who": who, "w": wallet, "m": bet or "", "n": note})


# ---------------- Helpers ----------------

LEAGUES = set()   # Polymarket's official league codes (atp, fifwc, lal, bun, ...), loaded once a run
WALLET_LIST_VERSION = 2   # bump to force a fresh wallet list when the picking logic changes


def load_leagues():
    """Polymarket starts every sports market's address with its league code
    (atp-..., fifwc-..., lal-...). Its /sports list gives all of them."""
    if not USE_POLYMARKET_LEAGUES or LEAGUES:
        return
    try:
        codes = {str(x.get("sport") or "").lower() for x in as_list(get_json(f"{GAMMA}/sports"))}
        LEAGUES.update(codes - set(SKIP_LEAGUES) - {""})
        print(f"Loaded {len(LEAGUES)} Polymarket sports leagues")
    except Exception as e:
        print("Couldn't load Polymarket's league list, using SPORTS_TAGS only:", e)


def is_sports(row):
    slugs = [str(row.get(k) or "").lower() for k in ("slug", "eventSlug", "event_slug")]
    for s in slugs:
        lead = s.split("-")[0]
        if lead in SKIP_LEAGUES or "-".join(s.split("-")[:2]) in SKIP_LEAGUES:
            return False
        if lead in LEAGUES:
            return True
    text = " ".join(slugs + [str(row.get(k) or "") for k in ("title", "category")]).lower()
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
    """Pull a big pool of profitable wallets from the leaderboards: Polymarket's SPORTS
    leaderboard first (that's where sports bettors are), then the overall one."""
    pool, famous = {}, []
    for board in ("sports", "overall"):
        before = len(pool)
        for period in ("all", "month", "week", "day"):
            try:
                rows = pages(f"{DATA}/v2/leaderboard",
                             {"time_period": period, "sort_by": "PNL", "category": board}, 1000)
            except Exception as e:
                print(f"Leaderboard {board}/{period} failed: {e}")
                continue
            for r in rows:
                w = wallet_of(r)
                if not w:
                    continue
                pool.setdefault(w, r.get("user_name") or r.get("userName") or r.get("name") or w[:10])
                if board == "sports" and period == "all":
                    famous.append(w)
        print(f"  {board} leaderboard added {len(pool) - before} candidates")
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
    save(WALLETS_FILE, {"updated": now_utc().isoformat(), "version": WALLET_LIST_VERSION,
                        "candidates": len(pool), "wallets": picked})
    print(f"Following {len(picked)} wallets (out of {len(pool)} candidates)")
    return picked


def get_wallets():
    data = load(WALLETS_FILE, None)
    if data and data.get("wallets") and data.get("version") == WALLET_LIST_VERSION:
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
    """Returns how many new trades the followed wallets made since the last run."""
    first_run = not state
    seen = 0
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
        seen += len(new)
        for t in new:
            token = str(t.get("token_id") or t.get("asset"))
            bet = f"{t.get('outcome')} — {t.get('title')}"
            side = str(t.get("side", "")).upper()
            their_price = float(t.get("price") or 0)
            their_bet = float(t.get("size") or 0) * their_price
            key = (w, token)
            if side == "SELL" and key in open_by_key:
                bid = price_now(token, "SELL")
                if bid is not None:
                    cc = open_by_key.pop(key)
                    close_copy(cc, bid, "sold (they sold)")
                    log("sold", name, w, bet, f"They sold, so we sold at {bid:.2f} ({float(cc['profit']):+.2f})")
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
                log("skip", name, w, bet, f"Market too small (${vol:,.0f} traded)")
                continue
            start = info.get("gameStartTime") or info.get("startTime")
            if PREGAME_ONLY and start:
                try:
                    st = datetime.fromisoformat(str(start).replace("Z", "+00:00").replace(" ", "T"))
                    if st.tzinfo is None:
                        st = st.replace(tzinfo=timezone.utc)
                    if datetime.fromtimestamp(int(t["timestamp"]), timezone.utc) >= st or now_utc() >= st:
                        print(f"  skipped (game already started): {t.get('title')}")
                        log("skip", name, w, bet, "Game had already started")
                        continue
                except Exception:
                    pass
            bank = bankroll_now(copies)
            in_play = sum(float(c["stake"]) for c in copies if c["status"] == "open")
            stake = round(bank * BET_PCT * (1 if wal.get("tier", "A") == "A" else 0.5), 2)
            if stake <= 0 or in_play + stake > bank * MAX_OPEN_PCT:
                print(f"  skipped (too much already in open bets): {t.get('title')}")
                log("skip", name, w, bet, "Too much already in open bets")
                continue
            ours = price_now(token, "BUY")
            if ours is None or ours > MAX_PRICE or ours - their_price > MAX_CHASE:
                print(f"  skipped (price ran to {ours}): {t.get('title')}")
                log("skip", name, w, bet, "Nobody selling right now" if ours is None else
                    f"Price moved: they paid {their_price:.2f}, now {ours:.2f}")
                continue
            c = {
                "copied_at": stamp(), "wallet": w, "wallet_name": name,
                "market": t.get("title"), "outcome": t.get("outcome"),
                "condition_id": t.get("condition_id"), "outcome_index": t.get("outcome_index"),
                "token_id": token, "their_price": round(their_price, 3),
                "our_price": round(ours, 3), "their_bet": round(their_bet),
                "stake": stake, "status": "open", "exit_price": "", "profit": "", "closed_at": "",
                "event_slug": t.get("event_slug") or t.get("slug") or "",
            }
            copies.append(c)
            open_by_key[key] = c
            print(f"NEW COPY: {name} bought {t.get('outcome')} @ {their_price:.2f}, "
                  f"we get {ours:.2f} - {t.get('title')}")
            log("copy", name, w, bet, f"They bet ${their_bet:,.0f} at {their_price:.2f}. "
                f"We bet ${stake:,.2f} at {ours:.2f}")
    return seen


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
        log("won" if float(c["profit"]) > 0 else "lost", c["wallet_name"], c["wallet"],
            f"{c['outcome']} — {c['market']}", f"Game over: {float(c['profit']):+.2f}")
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

def write_dashboard(copies, wallets, activity, seen):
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

    bets = []
    for c in sorted(copies, key=lambda c: c["copied_at"], reverse=True)[:300]:
        st = c["status"]
        if st != "open":
            st = "sold" if st.startswith("sold") else ("won" if float(c["profit"]) > 0 else "lost")
        bets.append({"at": c["copied_at"], "who": c["wallet_name"], "w": c["wallet"],
                     "m": f"{c['outcome']} — {c['market']}", "slug": c.get("event_slug") or "",
                     "their": c["their_price"], "ours": c["our_price"], "tb": c["their_bet"],
                     "stake": float(c["stake"]), "st": st,
                     "p": float(c["profit"]) if c["profit"] != "" else None})

    per = defaultdict(lambda: [0, 0.0])
    for c in copies:
        per[c["wallet"]][0] += 1
        if c["status"] != "open":
            per[c["wallet"]][1] += float(c["profit"])
    people = [{"name": w["name"], "w": w["wallet"], "tier": w.get("tier", "A"), "skill": w.get("skill", 0),
               "profit": w.get("profit", 0), "bets": w.get("closed_bets", 0), "win": w.get("win_rate", 0),
               "roi": w.get("roi", 0), "good": w.get("good_months", 0), "months": w.get("months", 0),
               "n": per[w["wallet"]][0], "p": round(per[w["wallet"]][1], 2)} for w in wallets]

    data = {
        "bank": round(bank, 2), "start": START_BANKROLL, "profit": round(profit, 2),
        "pct": round(profit / START_BANKROLL * 100, 1), "today": round(today_p, 2),
        "wins": wins, "losses": len(done) - wins,
        "edge": round(profit / staked * 100, 1) if staked else 0,
        "in_play": round(sum(float(c["stake"]) for c in open_), 2), "n_open": len(open_),
        "following": len(wallets), "updated": stamp(), "seen": seen,
        "list_updated": (load(WALLETS_FILE, {}) or {}).get("updated", ""),
        "points": points, "activity": activity[:150], "bets": bets, "people": people,
        "rules": {"min_bet": MIN_THEIR_BET, "chase": MAX_CHASE, "pct": BET_PCT},
    }
    html = DASH_TEMPLATE.replace("__DATA__", json.dumps(data).replace("</", "<\\/"))
    with open(os.path.join(HERE, DASHBOARD_FILE), "w", encoding="utf-8") as f:
        f.write(html)


DASH_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Copy Bot</title>
<style>
.viz-root{color-scheme:light;--surface-1:#fff;--surface-2:#f2f2f0;--page:#f7f7f5;--text-primary:#191919;--text-secondary:#666;
 --series-1:#257de0;--grid:#e7e7e7;--axis:#c2c2c2;--up:#006c10;--down:#b3261e;--copy:#1f5fbf;--ring:rgba(11,11,11,.10)}
@media (prefers-color-scheme:dark){:root .viz-root{color-scheme:dark;--surface-1:#191919;--surface-2:#222;--page:#0b0b0b;
 --text-primary:#efefef;--text-secondary:#9c9c9c;--series-1:#338ced;--grid:#2c2c2c;--axis:#474747;
 --up:#53c556;--down:#ff8a80;--copy:#7cb2ff;--ring:rgba(255,255,255,.10)}}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
.viz-root{background:var(--page);color:var(--text-primary);min-height:100vh}
.wrap{max-width:1180px;margin:0 auto;padding:20px 20px 48px}
a{color:inherit;text-decoration:none;border-bottom:1px solid var(--axis)}a:hover{border-color:currentColor}
.top{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:6px 16px;margin-bottom:18px}
.top h1{font-size:17px;margin:0;font-weight:650}.top h1 span{color:var(--text-secondary);font-weight:500}
.sub{color:var(--text-secondary);font-size:13px}
.live{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--up);margin-right:6px;vertical-align:1px}
.live.stale{background:var(--down)}
.head{display:grid;grid-template-columns:1fr;gap:16px}
@media(min-width:900px){.head{grid-template-columns:340px 1fr}}
.panel{background:var(--surface-1);border:1px solid var(--ring);border-radius:10px;padding:16px}
.k{font-size:12px;color:var(--text-secondary)}
.hero{font-size:42px;font-weight:700;letter-spacing:-.02em;font-variant-numeric:tabular-nums;line-height:1.1;margin:2px 0 4px}
.delta{font-size:14px;font-weight:600}.up{color:var(--up)}.down{color:var(--down)}
.tiles{display:grid;grid-template-columns:1fr 1fr;gap:14px 12px;margin-top:16px;padding-top:14px;border-top:1px solid var(--grid)}
.tiles .v{font-size:19px;font-weight:650;font-variant-numeric:tabular-nums}
#chart{position:relative}svg{display:block;width:100%;height:250px}
.tip{position:absolute;pointer-events:none;background:var(--surface-1);border:1px solid var(--ring);border-radius:8px;
 padding:6px 9px;font-size:12px;box-shadow:0 2px 8px rgba(0,0,0,.15);display:none;white-space:nowrap}
.tabs{display:flex;gap:4px;margin:26px 0 0;border-bottom:1px solid var(--ring);overflow-x:auto;overflow-y:hidden;scrollbar-width:none}
.tabs button{all:unset;cursor:pointer;padding:10px 14px;font-weight:600;font-size:14px;color:var(--text-secondary);
 border-bottom:2px solid transparent;margin-bottom:-1px;white-space:nowrap}
.tabs button[aria-selected=true]{color:var(--text-primary);border-color:var(--text-primary)}
.tabs button:focus-visible{outline:2px solid var(--series-1);outline-offset:-2px}
.tabs .n{font-weight:500;color:var(--text-secondary);margin-left:4px}
.pane{display:none;padding-top:14px}.pane.on{display:block}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:12px}
.chip{all:unset;cursor:pointer;font-size:13px;padding:5px 11px;border:1px solid var(--ring);border-radius:999px;background:var(--surface-1)}
.chip[aria-pressed=true]{background:var(--text-primary);color:var(--page);border-color:var(--text-primary)}
.chip:focus-visible{outline:2px solid var(--series-1);outline-offset:2px}
input[type=search]{font:inherit;font-size:14px;padding:7px 11px;border:1px solid var(--ring);border-radius:8px;
 background:var(--surface-1);color:inherit;min-width:220px}
.feed{background:var(--surface-1);border:1px solid var(--ring);border-radius:10px}
.ev{display:grid;grid-template-columns:110px 78px 1fr;gap:4px 14px;padding:11px 16px;border-top:1px solid var(--grid);align-items:baseline}
.ev:first-child{border-top:0}
.ev .when{font-size:13px;color:var(--text-secondary);font-variant-numeric:tabular-nums}
.tag{font-size:11px;font-weight:700;letter-spacing:.04em;text-transform:uppercase}
.tag.copy{color:var(--copy)}.tag.skip{color:var(--text-secondary)}.tag.won{color:var(--up)}.tag.lost{color:var(--down)}.tag.sold{color:var(--text-primary)}
.ev .what{min-width:0}.ev .what b{font-weight:600}.ev .note{font-size:13px;color:var(--text-secondary)}
@media(max-width:620px){.ev{grid-template-columns:1fr auto}.ev .when{grid-column:1}.ev .tag{grid-column:2;grid-row:1;text-align:right}.ev .what{grid-column:1/-1}}
.tbl{overflow-x:auto;background:var(--surface-1);border:1px solid var(--ring);border-radius:10px}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{text-align:left;padding:9px 12px;border-top:1px solid var(--grid);white-space:nowrap}
th{border-top:0;font-size:12px;font-weight:600;color:var(--text-secondary);background:var(--surface-2);position:sticky;top:0}
th.s{cursor:pointer;user-select:none}th.s:hover{color:var(--text-primary)}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
td.bet{white-space:normal;min-width:260px;max-width:420px}
.empty{padding:26px 16px;color:var(--text-secondary);font-size:14px}
.foot{margin-top:28px}
</style></head>
<body><div class="viz-root"><div class="wrap">
<div class="top">
 <h1>Copy Bot <span>· paper trading, no real money</span></h1>
 <div class="sub" id="status"></div>
</div>
<div class="head">
 <div class="panel">
  <div class="k">Paper bankroll</div>
  <div class="hero" id="bank"></div>
  <div><span class="delta" id="delta"></span> <span class="sub" id="since"></span></div>
  <div class="tiles">
   <div><div class="k">Today</div><div class="v" id="today"></div></div>
   <div><div class="k">Record</div><div class="v" id="rec"></div></div>
   <div><div class="k">Profit per $ bet</div><div class="v" id="edge"></div></div>
   <div><div class="k">In open bets</div><div class="v" id="inplay"></div></div>
  </div>
 </div>
 <div class="panel"><div class="k">Bankroll over time</div><div id="chart"><svg id="svg"></svg><div class="tip" id="tip"></div></div></div>
</div>

<div class="tabs" role="tablist">
 <button role="tab" data-t="activity">Live activity<span class="n" id="n-activity"></span></button>
 <button role="tab" data-t="bets">Our bets<span class="n" id="n-bets"></span></button>
 <button role="tab" data-t="people">Bettors we follow<span class="n" id="n-people"></span></button>
</div>

<section class="pane" id="p-activity" role="tabpanel">
 <div class="bar" id="actf">
  <button class="chip" data-f="all" aria-pressed="true">Everything</button>
  <button class="chip" data-f="copy" aria-pressed="false">Copied</button>
  <button class="chip" data-f="skip" aria-pressed="false">Skipped</button>
  <button class="chip" data-f="res" aria-pressed="false">Results</button>
 </div>
 <div class="feed" id="feed"></div>
</section>

<section class="pane" id="p-bets" role="tabpanel">
 <div class="bar" id="betf">
  <button class="chip" data-f="all" aria-pressed="true">All</button>
  <button class="chip" data-f="open" aria-pressed="false">Open</button>
  <button class="chip" data-f="done" aria-pressed="false">Finished</button>
 </div>
 <div class="tbl"><table><thead><tr><th>Copied</th><th>Bettor</th><th>Bet</th><th class="num">They bet</th>
 <th class="num">They paid</th><th class="num">We paid</th><th class="num">Our stake</th><th>Status</th><th class="num">Profit</th></tr></thead>
 <tbody id="bets"></tbody></table><div class="empty" id="bets-empty" hidden></div></div>
</section>

<section class="pane" id="p-people" role="tabpanel">
 <div class="bar"><input type="search" id="q" placeholder="Search bettors" aria-label="Search bettors">
  <span class="sub" id="ppl-note"></span></div>
 <div class="tbl"><table><thead><tr id="ph"></tr></thead><tbody id="people"></tbody></table>
 <div class="empty" id="people-empty" hidden></div></div>
</section>

<p class="sub foot" id="foot"></p>
</div></div>
<script>
const D=__DATA__;
const $=id=>document.getElementById(id);
const money=v=>(v<0?'-':'')+'$'+Math.abs(v).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
const sign=v=>(v>0?'+':'')+money(v);
const esc=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const toDate=s=>new Date(String(s).replace(' ','T')+(String(s).length<=16?':00Z':''));
const when=s=>{const d=toDate(s);return isNaN(d)?esc(s):d.toLocaleString([],{month:'short',day:'numeric',hour:'numeric',minute:'2-digit'})};
const prof=(name,w)=>'<a href="https://polymarket.com/profile/'+esc(w)+'" target="_blank" rel="noopener">'+esc(name)+'</a>';
const cents=p=>p===''||p==null?'–':Math.round(parseFloat(p)*100)+'¢';

// header
const ago=Math.round((Date.now()-toDate(D.updated))/60000);
$('status').innerHTML='<span class="live'+(ago>30?' stale':'')+'"></span>Last check '+when(D.updated)+
 ' ('+(ago<1?'just now':ago+' min ago')+') · watching '+D.following+' bettors · '+D.seen+' new trades seen';
$('bank').textContent=money(D.bank);
const dl=$('delta');dl.textContent=(D.profit>=0?'▲ ':'▼ ')+sign(D.profit)+' ('+(D.pct>0?'+':'')+D.pct+'%)';
dl.className='delta '+(D.profit>=0?'up':'down');
$('since').textContent='since start ('+money(D.start)+')';
const td=$('today');td.textContent=sign(D.today);td.className='v '+(D.today>0?'up':D.today<0?'down':'');
$('rec').textContent=D.wins+'–'+D.losses;
$('edge').textContent=(D.edge>0?'+':'')+D.edge+'%';
$('inplay').textContent=money(D.in_play)+' · '+D.n_open;
$('n-activity').textContent=D.activity.length;$('n-bets').textContent=D.bets.length;$('n-people').textContent=D.following;
$('foot').textContent='Page reloads every 5 minutes. The bot checks every 10 minutes. '+
 'It copies buys of $'+D.rules.min_bet+'+ by followed bettors, skips if the price moved more than '+
 Math.round(D.rules.chase*100)+'¢, and bets '+Math.round(D.rules.pct*100)+'% of the bankroll (half for tier B).'+
 (D.list_updated?' Bettor list rebuilt '+when(D.list_updated.slice(0,16).replace('T',' '))+'.':'');

// tabs (remembered in the URL so the auto-reload keeps your place)
const tabs=[...document.querySelectorAll('[role=tab]')];
function show(t){tabs.forEach(b=>{const on=b.dataset.t===t;b.setAttribute('aria-selected',on);b.tabIndex=on?0:-1;$('p-'+b.dataset.t).classList.toggle('on',on)});
 history.replaceState(null,'','#'+t)}
tabs.forEach((b,i)=>{b.onclick=()=>show(b.dataset.t);b.onkeydown=e=>{const d=e.key==='ArrowRight'?1:e.key==='ArrowLeft'?-1:0;
 if(d){const n=tabs[(i+d+tabs.length)%tabs.length];show(n.dataset.t);n.focus()}}});
show(['activity','bets','people'].includes(location.hash.slice(1))?location.hash.slice(1):'activity');
function chips(bar,fn){const cs=[...$(bar).querySelectorAll('.chip')];cs.forEach(c=>c.onclick=()=>{
 cs.forEach(x=>x.setAttribute('aria-pressed',x===c));fn(c.dataset.f)})}

// activity feed
const LABEL={copy:'Copied',skip:'Skipped',sold:'Sold',won:'Won',lost:'Lost'};
function feed(f){const rows=D.activity.filter(a=>f==='all'||a.k===f||(f==='res'&&['won','lost','sold'].includes(a.k)));
 $('feed').innerHTML=rows.length?rows.map(a=>'<div class="ev"><span class="when">'+when(a.at)+'</span><span class="tag '+a.k+'">'+
  (LABEL[a.k]||esc(a.k))+'</span><div class="what"><b>'+prof(a.who,a.w)+'</b> · '+esc(a.m)+'<div class="note">'+esc(a.n)+'</div></div></div>').join('')
 :'<div class="empty">'+(D.activity.length?'Nothing of this kind yet.':
  'Nothing yet. The bot only copies bets placed after it started watching, so the first ones show up here once a followed bettor makes a new sports bet.')+'</div>'}
chips('actf',feed);feed('all');

// our bets
const ST={open:'Open',won:'Won',lost:'Lost',sold:'Sold early'};
function bets(f){const rows=D.bets.filter(b=>f==='all'||(f==='open'?b.st==='open':b.st!=='open'));
 $('bets').innerHTML=rows.map(b=>'<tr><td>'+when(b.at)+'</td><td>'+prof(b.who,b.w)+'</td><td class="bet">'+
  (b.slug?'<a href="https://polymarket.com/event/'+esc(b.slug)+'" target="_blank" rel="noopener">'+esc(b.m)+'</a>':esc(b.m))+
  '</td><td class="num">$'+Number(b.tb).toLocaleString()+'</td><td class="num">'+cents(b.their)+'</td><td class="num">'+cents(b.ours)+
  '</td><td class="num">'+money(b.stake)+'</td><td class="'+(b.st==='won'?'up':b.st==='lost'?'down':'')+'">'+ST[b.st]+
  '</td><td class="num '+(b.p>0?'up':b.p<0?'down':'')+'">'+(b.p==null?'–':sign(b.p))+'</td></tr>').join('');
 const e=$('bets-empty');e.hidden=!!rows.length;e.textContent=D.bets.length?'None in this view.':'No paper bets yet.'}
chips('betf',bets);bets('all');

// bettors
const COLS=[['#','i',1],['Tier','tier'],['Bettor','name'],['Skill score','skill',1],['Their profit','profit',1],['Finished bets','bets',1],
 ['Win rate','win',1],['Cents per $','roi',1],['Good months','good',1],['Copied for us','n',1],['Our profit','p',1]];
D.people.forEach((p,i)=>p.i=i+1);
let sortK='i',sortDir=1;
$('ph').innerHTML=COLS.map(([t,k,n])=>'<th class="s'+(n?' num':'')+'" data-k="'+k+'" tabindex="0" aria-sort="none">'+t+'</th>').join('');
function people(){const q=$('q').value.trim().toLowerCase();
 const rows=D.people.filter(p=>!q||p.name.toLowerCase().includes(q)||p.w.includes(q))
  .sort((a,b)=>{const x=a[sortK],y=b[sortK];return (typeof x==='string'?x.localeCompare(y):x-y)*sortDir});
 $('people').innerHTML=rows.map(p=>'<tr><td class="num">'+p.i+'</td><td>'+esc(p.tier)+'</td><td>'+prof(p.name,p.w)+'</td><td class="num">'+p.skill+
  '</td><td class="num">$'+Math.round(p.profit).toLocaleString()+'</td><td class="num">'+p.bets.toLocaleString()+'</td><td class="num">'+
  Math.round(p.win*100)+'%</td><td class="num">'+(p.roi*100).toFixed(1)+'¢</td><td class="num">'+Math.round(p.good*100)+'% of '+p.months+
  '</td><td class="num">'+p.n+'</td><td class="num '+(p.p>0?'up':p.p<0?'down':'')+'">'+(p.n?sign(p.p):'–')+'</td></tr>').join('');
 const e=$('people-empty');e.hidden=!!rows.length;
 e.textContent=D.people.length?'No bettor matches that search.':'No bettors have passed the bar yet. The list is rebuilt once a day.'}
document.querySelectorAll('#ph th').forEach(th=>{const go=()=>{const k=th.dataset.k;sortDir=sortK===k?-sortDir:(k==='name'||k==='tier'||k==='i'?1:-1);sortK=k;
 document.querySelectorAll('#ph th').forEach(x=>x.setAttribute('aria-sort',x===th?(sortDir>0?'ascending':'descending'):'none'));people()};
 th.onclick=go;th.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();go()}}});
$('q').oninput=people;people();
$('ppl-note').textContent='Tier A (top 20) get full-size copies, tier B half-size. Click a column to sort, a name to see them on Polymarket.';

// chart
const svg=$('svg'),tip=$('tip'),P=D.points;
function draw(){
 const W=svg.clientWidth||600,H=250,L=56,R=12,T=12,B=26;svg.setAttribute('viewBox','0 0 '+W+' '+H);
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
  tip.innerHTML='<b>'+money(p.v)+'</b><br><span class="sub">'+when(p.t)+'</span>'+(p.m?'<br>'+sign(p.p)+' · '+esc(p.m).slice(0,40):'');
  tip.style.display='block';tip.style.left=Math.min(px+10,r.width-tip.offsetWidth-4)+'px';tip.style.top=Math.max(0,py-50)+'px'};
 svg.onmousemove=move;svg.ontouchstart=move;svg.ontouchmove=move;
 svg.onmouseleave=()=>{tip.style.display='none';svg.querySelector('#xh').setAttribute('visibility','hidden');svg.querySelector('#dot').setAttribute('visibility','hidden')};
}
draw();addEventListener('resize',draw);
setTimeout(()=>location.reload(),300000);
</script></body></html>"""


def main():
    load_leagues()
    wallets = get_wallets()
    copies = load_copies()
    state = load(STATE_FILE, {})
    seen = check_wallets(wallets, copies, state)
    settle(copies)
    save(STATE_FILE, state)
    save_copies(copies)
    activity = (ACTIVITY[::-1] + load(ACTIVITY_FILE, []))[:200]
    save(ACTIVITY_FILE, activity)
    write_scorecard(copies, wallets)
    write_dashboard(copies, wallets, activity, seen)
    print(f"Done. {len(copies)} copies logged, {len(ACTIVITY)} new activity items.")

if __name__ == "__main__":
    main()

"""
BetMix engine - All Sports Betting Predictions.

Every few hours (GitHub Actions) it:
  1. downloads today's games (and yesterday's results) for 5 sports from API-Sports (free plan),
  2. predicts the biggest games with a MIX of three signals:
       - Market : bookmaker odds turned into fair probabilities (football, basketball, hockey)
       - Elo    : team ratings that BetMix updates itself after every result it sees (gets smarter daily)
       - Form   : recent form + previous meetings (head-to-head)
  3. writes simple JSON files that the BetMix app reads (GitHub Pages).

Free plan limits respected: today and the 2 previous days only, 100 requests per sport per day.
Pure Python standard library, nothing to install.
"""
import json, math, os, time, urllib.request
from datetime import datetime, timezone, timedelta

KEY = os.environ.get("BETMIX_API_KEY", "").strip()
OUT = os.environ.get("BM_OUT", "docs")
DAILY_BUDGET = 92          # of 100 free requests per sport
RUN_BUDGET = 30            # per sport per run (spread over the day's runs)
LIST_EVERY_H = 2.5
PAUSE = 6.2                # per-minute limit on the free plan
KEEP_DAYS = 6
MODEL = "betmix-1.1"

SPORTS = {
    "football":   {"name": "Football",   "icon": "⚽", "base": "https://v3.football.api-sports.io",
                   "list": "/fixtures?date=", "h2h": "/fixtures/headtohead?h2h=", "odds": "/odds?fixture=",
                   "draws": True,  "hfa": 60, "draw_base": 0.27, "prior": (0.45, 0.27, 0.28)},
    "basketball": {"name": "Basketball", "icon": "🏀", "base": "https://v1.basketball.api-sports.io",
                   "list": "/games?date=", "h2h": "/games?h2h=", "odds": "/odds?game=",
                   "draws": False, "hfa": 70, "draw_base": 0.0, "prior": (0.58, 0.0, 0.42)},
    "hockey":     {"name": "Hockey",     "icon": "🏒", "base": "https://v1.hockey.api-sports.io",
                   "list": "/games?date=", "h2h": "/games/h2h?h2h=", "odds": "/odds?game=",
                   "draws": True,  "hfa": 45, "draw_base": 0.21, "prior": (0.44, 0.21, 0.35)},
    "volleyball": {"name": "Volleyball", "icon": "🏐", "base": "https://v1.volleyball.api-sports.io",
                   "list": "/games?date=", "h2h": "/games/h2h?h2h=", "odds": None,
                   "draws": False, "hfa": 55, "draw_base": 0.0, "prior": (0.56, 0.0, 0.44)},
    "handball":   {"name": "Handball",   "icon": "🤾", "base": "https://v1.handball.api-sports.io",
                   "list": "/games?date=", "h2h": "/games/h2h?h2h=", "odds": None,
                   "draws": True,  "hfa": 65, "draw_base": 0.10, "prior": (0.52, 0.10, 0.38)},
}

# bigger number = predicted first (the free plan cannot cover every game, so the popular ones go first)
LEAGUE_BOOST = {
    "football": {"Premier League": 95, "La Liga": 92, "Serie A": 92, "Bundesliga": 92, "Ligue 1": 90,
                 "UEFA Champions League": 99, "UEFA Europa League": 96, "UEFA Europa Conference League": 92,
                 "Championship": 85, "Eredivisie": 85, "Primeira Liga": 85, "Pro League": 80, "Super Lig": 84,
                 "Major League Soccer": 84, "Africa Cup of Nations": 99, "CAF Champions League": 92,
                 "FA Cup": 90, "Copa del Rey": 88, "Coppa Italia": 88, "DFB Pokal": 88},
    "basketball": {"NBA": 99, "Euroleague": 96, "EuroCup": 88, "ACB": 88, "NCAA": 80, "LNB": 80, "BBL": 78,
                   "Lega A": 80, "VTB United League": 78, "CBA": 76, "NBL": 78, "BSL": 76},
    "hockey": {"NHL": 99, "KHL": 92, "SHL": 88, "Liiga": 86, "DEL": 84, "National League": 84, "AHL": 80,
               "Extraliga": 80, "Champions League": 90},
    "volleyball": {"SuperLega": 92, "PlusLiga": 90, "Superliga": 80, "Serie A1": 88, "SV.League": 82,
                   "Champions League": 95, "Efeler Ligi": 84, "Sultanlar Ligi": 84},
    "handball": {"EHF Champions League": 98, "Bundesliga": 92, "Starligue": 88, "Liga ASOBAL": 86,
                 "EHF European League": 90, "Handboldligaen": 86},
}
COUNTRY_BOOST = {"England": 70, "Spain": 68, "Italy": 68, "Germany": 68, "France": 66, "USA": 70, "World": 72,
                 "Europe": 72, "Kenya": 75, "Nigeria": 62, "South-Africa": 62, "Turkey": 62, "Saudi-Arabia": 64,
                 "Brazil": 62, "Argentina": 60, "Russia": 58, "Poland": 58, "Japan": 55, "China": 52}
SKIP_WORDS = ("friendl", "u17", "u18", "u19", "u20", "u21", "u23", "women", "youth", "reserve", "esoccer",
              "ebasket", "simulated", "beach")

FINISHED = {"FT", "AOT", "AET", "PEN", "AP", "AW", "AWD", "WO", "AT"}
SCHEDULED = {"NS", "TBD"}
POSTPONED = {"PST", "POST", "SUSP", "INTR", "ABD", "CANC", "CAN"}

budget = {}


def log(*a):
    print("[betmix]", *a, flush=True)


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


def iso(s):
    try:
        if isinstance(s, (int, float)):
            return datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return datetime.fromisoformat(s).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return None


def parse(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def call(sport, path):
    b = budget[sport]
    if b["used"] >= DAILY_BUDGET or b["run"] >= RUN_BUDGET:
        return None
    if b["calls"]:
        time.sleep(PAUSE)
    b["used"] += 1
    b["run"] += 1
    b["calls"] += 1
    req = urllib.request.Request(SPORTS[sport]["base"] + path, headers={"x-apisports-key": KEY, "User-Agent": "BetMix"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        log(sport, "call failed", path, e)
        return None
    err = d.get("errors")
    if err:
        log(sport, "API says:", err)
        if isinstance(err, dict) and ({"requests", "rateLimit", "token"} & set(err)):
            b["run"] = RUN_BUDGET
        return None
    return d.get("response") or []


# ---------------------------------------------------------------- normalise games of every sport
def score(v):
    if isinstance(v, dict):
        v = v.get("total")
    try:
        return None if v is None else int(v)
    except Exception:
        return None


def norm(sport, g):
    if sport == "football":
        fx, lg, tm, gl = g["fixture"], g["league"], g["teams"], g["goals"]
        gid, date, short = fx["id"], fx["date"], fx["status"]["short"]
        country = lg.get("country")
        hs, as_ = gl.get("home"), gl.get("away")
    else:
        lg, tm = g["league"], g["teams"]
        gid, date, short = g["id"], g.get("date") or g.get("timestamp"), (g.get("status") or {}).get("short", "NS")
        country = (g.get("country") or {}).get("name") or lg.get("country")
        sc = g.get("scores") or {}
        hs, as_ = score(sc.get("home")), score(sc.get("away"))
    status = "finished" if short in FINISHED else "scheduled" if short in SCHEDULED else \
        "postponed" if short in POSTPONED else "live"
    return {"id": f"{sport[:2]}-{gid}", "gid": gid, "sport": sport, "leagueId": lg.get("id"),
            "league": lg.get("name") or "", "country": (country or "World").replace("-", " "),
            "kickoff": iso(date), "home": tm["home"]["name"], "away": tm["away"]["name"],
            "homeId": tm["home"]["id"], "awayId": tm["away"]["id"],
            "homeLogo": tm["home"].get("logo"), "awayLogo": tm["away"].get("logo"),
            "status": status, "hs": hs, "as": as_, "prediction": None, "result": None}


def priority(sport, g):
    name = g["league"]
    p = LEAGUE_BOOST[sport].get(name) or COUNTRY_BOOST.get(g["country"].replace(" ", "-"), 40)
    return -p


def wanted(g):
    n = (g["league"] or "").lower()
    return g["kickoff"] and g["status"] == "scheduled" and not any(w in n for w in SKIP_WORDS)


# ---------------------------------------------------------------- the three signals
def market_probs(sport, resp):
    """Fair probabilities from the first bookmaker that offers the match-result market."""
    names = ("Match Winner", "3Way Result", "Home/Away", "Moneyline", "Full Time Result")
    for item in resp or []:
        for bk in item.get("bookmakers", []):
            for bet in bk.get("bets", []):
                if bet.get("name") not in names:
                    continue
                odds = {}
                for v in bet.get("values", []):
                    k = {"Home": "home", "1": "home", "Draw": "draw", "X": "draw", "Away": "away", "2": "away"}.get(str(v.get("value")))
                    try:
                        if k:
                            odds[k] = float(v.get("odd"))
                    except Exception:
                        pass
                if "home" in odds and "away" in odds:
                    inv = {k: 1 / o for k, o in odds.items() if o > 1}
                    s = sum(inv.values())
                    p = {k: inv.get(k, 0) / s for k in ("home", "draw", "away")}
                    return p, bk.get("name")
    return None, None


def elo_probs(sport, rh, ra):
    cfg = SPORTS[sport]
    ph = 1 / (1 + 10 ** ((ra - (rh + cfg["hfa"])) / 400))
    if not cfg["draws"]:
        return {"home": ph, "draw": 0.0, "away": 1 - ph}
    d = cfg["draw_base"] * (1 - abs(ph - 0.5) * 1.2)
    d = max(0.04, d)
    return {"home": ph * (1 - d), "draw": d, "away": (1 - ph) * (1 - d)}


def h2h_probs(sport, g, games):
    cfg = SPORTS[sport]
    hw = dw = aw = 0
    for x in games:
        n = norm(sport, x)
        if n["status"] != "finished" or n["hs"] is None:
            continue
        if n["hs"] == n["as"]:
            dw += 1
            continue
        winner_id = n["homeId"] if n["hs"] > n["as"] else n["awayId"]
        if winner_id == g["homeId"]:
            hw += 1
        else:
            aw += 1
    tot = hw + dw + aw
    if not tot:
        return None, (0, 0, 0)
    ph, pd, pa = cfg["prior"]
    k = 6.0                                    # shrink small samples toward the sport's normal result split
    p = {"home": (hw + k * ph) / (tot + k), "draw": (dw + k * pd) / (tot + k) if cfg["draws"] else 0.0,
         "away": (aw + k * pa) / (tot + k)}
    s = sum(p.values())
    return {k2: v / s for k2, v in p.items()}, (hw, dw, aw)


def form_score(form):
    pts = {"W": 1.0, "D": 0.5, "L": 0.0}
    f = [pts[c] for c in (form or "")[-6:] if c in pts]
    return (sum(f) / len(f)) if f else None


# ---------------------------------------------------------------- Elo memory (grows every day)
def elo_update(sport, elo, g):
    if g["status"] != "finished" or g["hs"] is None or g["as"] is None:
        return
    seen = elo.setdefault("_seen", [])
    if g["id"] in seen:
        return
    seen.append(g["id"])
    del seen[:-3000]
    cfg = SPORTS[sport]
    th = elo.setdefault(str(g["homeId"]), {"r": 1500.0, "n": 0, "name": g["home"], "form": ""})
    ta = elo.setdefault(str(g["awayId"]), {"r": 1500.0, "n": 0, "name": g["away"], "form": ""})
    exp_h = 1 / (1 + 10 ** ((ta["r"] - (th["r"] + cfg["hfa"])) / 400))
    s_h = 1.0 if g["hs"] > g["as"] else 0.5 if g["hs"] == g["as"] else 0.0
    margin = abs(g["hs"] - g["as"])
    mult = math.log(margin + 1) + 1 if sport in ("football", "hockey", "handball") else (math.log(margin / 5 + 1) + 1)
    k = 32 if min(th["n"], ta["n"]) < 10 else 22
    delta = k * mult * (s_h - exp_h)
    th["r"] = round(th["r"] + delta, 1)
    ta["r"] = round(ta["r"] - delta, 1)
    th["n"] += 1
    ta["n"] += 1
    th["form"] = (th["form"] + ("W" if s_h == 1 else "D" if s_h == 0.5 else "L"))[-10:]
    ta["form"] = (ta["form"] + ("L" if s_h == 1 else "D" if s_h == 0.5 else "W"))[-10:]


# ---------------------------------------------------------------- the mix
def predict(sport, g, elo, h2h_resp, odds_resp):
    cfg = SPORTS[sport]
    comps, weights, why = {}, {}, []
    mk, book = market_probs(sport, odds_resp) if odds_resp is not None else (None, None)
    if mk:
        comps["market"], weights["market"] = mk, 0.55
        why.append(f"Bookmakers ({book}) rate {g['home']} {round(mk['home'] * 100)}%"
                   + (f", draw {round(mk['draw'] * 100)}%" if cfg["draws"] else "")
                   + f", {g['away']} {round(mk['away'] * 100)}%.")
    th, ta = elo.get(str(g["homeId"])), elo.get(str(g["awayId"]))
    rh, ra = (th or {}).get("r", 1500.0), (ta or {}).get("r", 1500.0)
    seen = min((th or {}).get("n", 0), (ta or {}).get("n", 0))
    conf = min(1.0, seen / 8)
    if conf > 0:
        comps["elo"], weights["elo"] = elo_probs(sport, rh, ra), 0.30 * conf
        why.append(f"BetMix Elo rating: {g['home']} {round(rh)} v {g['away']} {round(ra)} (home advantage included).")
    hp, (hw, dw, aw) = h2h_probs(sport, g, h2h_resp or [])
    fh, fa = form_score((th or {}).get("form")), form_score((ta or {}).get("form"))
    if hp:
        n = hw + dw + aw
        weights["form"] = 0.20 * min(1.0, n / 6) + 0.05
        if fh is not None and fa is not None:          # nudge head-to-head by current form
            shift = 0.10 * (fh - fa)
            hp = {"home": max(0.01, hp["home"] + shift), "draw": hp["draw"], "away": max(0.01, hp["away"] - shift)}
            s = sum(hp.values()); hp = {k: v / s for k, v in hp.items()}
        comps["form"] = hp
        why.append(f"Previous meetings: {g['home']} {hw} wins" + (f", {dw} draws" if cfg["draws"] else "")
                   + f", {g['away']} {aw} wins.")
    if (th or {}).get("form") or (ta or {}).get("form"):
        why.append(f"Recent form: {g['home']} {(th or {}).get('form', '')[-5:] or 'n/a'}, "
                   f"{g['away']} {(ta or {}).get('form', '')[-5:] or 'n/a'}.")
    if not comps:
        return None                                    # nothing reliable: do not guess
    tw = sum(weights.values())
    p = {k: sum(comps[c][k] * weights[c] for c in comps) / tw for k in ("home", "draw", "away")}
    if not cfg["draws"]:
        p["draw"] = 0.0
    if "market" not in comps:                          # without bookmakers, never claim more than 75%
        top_k = max(p, key=p.get)
        if p[top_k] > 0.75:
            extra = p[top_k] - 0.75
            p[top_k] = 0.75
            others = [k for k in p if k != top_k and (cfg["draws"] or k != "draw")]
            for k in others:
                p[k] += extra / len(others)
    s = sum(p.values()); p = {k: round(v / s, 4) for k, v in p.items()}
    pick = max(("home", "draw", "away"), key=lambda k: p[k])
    top = p[pick]
    tip, tip_p = {"home": "1", "draw": "X", "away": "2"}[pick], top
    if cfg["draws"] and top < 0.47:                    # not clear enough: safer double chance
        options = {"1X": p["home"] + p["draw"], "X2": p["away"] + p["draw"], "12": p["home"] + p["away"]}
        tip = max(options, key=options.get)
        tip_p = options[tip]
    confidence = "high" if tip_p >= 0.72 or top >= 0.62 else "medium" if tip_p >= 0.58 else "low"
    if "market" not in comps:                          # no bookmaker check: at most 'medium'
        confidence = "medium" if confidence == "high" else confidence
    if len(comps) == 1 and "market" not in comps:
        confidence = "low"                             # one weak signal only
    label = {"1": f"{g['home']} to win", "2": f"{g['away']} to win", "X": "Draw", "1X": f"{g['home']} or draw",
             "X2": f"{g['away']} or draw", "12": "No draw"}[tip]
    why.append(f"BetMix mix ({' + '.join(sorted(comps))}): {label} at {round(tip_p * 100)}%.")
    return {"prob": p, "pick": pick, "tip": tip, "tipLabel": label, "tipProb": round(tip_p, 4),
            "confidence": confidence, "signals": {k: {kk: round(vv, 4) for kk, vv in v.items()} for k, v in comps.items()},
            "weights": {k: round(v / tw, 3) for k, v in weights.items()}, "why": why[:6],
            "h2h": [{"date": (iso((x.get("fixture") or {}).get("date") or x.get("date") or x.get("timestamp")) or "")[:10],
                     "home": norm(sport, x)["home"], "away": norm(sport, x)["away"],
                     "score": f"{norm(sport, x)['hs']}-{norm(sport, x)['as']}"}
                    for x in sorted(h2h_resp or [], key=lambda x: str((x.get('fixture') or {}).get('date') or x.get('date') or ''), reverse=True)[:6]
                    if norm(sport, x)["status"] == "finished"],
            "signalsUsed": len(comps), "hasMarket": "market" in comps,
            "model": MODEL, "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def upgrade_old(sport, g):
    """Apply the newer, more careful rules to predictions made by an older engine version."""
    pr = g.get("prediction")
    if not pr or pr.get("model") == MODEL:
        return
    cfg = SPORTS[sport]
    has_m = "market" in pr.get("signals", {})
    pr["hasMarket"], pr["signalsUsed"] = has_m, len(pr.get("signals", {}))
    p = pr["prob"]
    if not has_m:
        top_k = max(p, key=p.get)
        if p[top_k] > 0.75:
            extra = p[top_k] - 0.75
            p[top_k] = 0.75
            others = [k for k in p if k != top_k and (cfg["draws"] or k != "draw")]
            for k in others:
                p[k] = round(p[k] + extra / len(others), 4)
        t = pr["tip"]
        tp = sum(p[{"1": "home", "X": "draw", "2": "away"}[c]] for c in t)
        pr["tipProb"] = round(tp, 4)
        conf = "high" if tp >= 0.72 else "medium" if tp >= 0.58 else "low"
        if conf == "high": conf = "medium"
        if pr["signalsUsed"] <= 1: conf = "low"
        pr["confidence"] = conf
        pr["why"] = [w if not w.startswith("BetMix mix") else
                     f"BetMix mix ({' + '.join(sorted(pr.get('signals', {})))}): {pr['tipLabel']} at {round(tp * 100)}%."
                     for w in pr.get("why", [])]
    pr["model"] = MODEL


def tip_correct(pred, hs, as_):
    o = "1" if hs > as_ else "X" if hs == as_ else "2"
    return o in pred["tip"] if len(pred["tip"]) == 2 else o == pred["tip"]


def settle(g):
    if g.get("result") or g["status"] != "finished" or g["hs"] is None or not g.get("prediction"):
        return
    g["result"] = {"score": f"{g['hs']}-{g['as']}", "correct": tip_correct(g["prediction"], g["hs"], g["as"])}


# ---------------------------------------------------------------- one sport
def run_sport(sport, now_dt):
    today = now_dt.strftime("%Y-%m-%d")
    yday = (now_dt - timedelta(days=1)).strftime("%Y-%m-%d")
    st = load(f"{OUT}/{sport}/state.json", {})
    if st.get("date") != today:
        st = {"date": today, "used": 0, "lastList": None, "ydayDone": False}
    budget[sport] = {"used": st.get("used", 0), "run": 0, "calls": 0}
    elo = load(f"{OUT}/{sport}/elo.json", {})
    try:
        # yesterday's final results (once a day) -> grade tips + teach Elo
        if not st.get("ydayDone"):
            resp = call(sport, SPORTS[sport]["list"] + yday)
            if resp is not None:
                yfile = load(f"{OUT}/{sport}/{yday}.json", {"date": yday, "games": []})
                byid = {x["id"]: x for x in yfile["games"]}
                for raw in resp:
                    n = norm(sport, raw)
                    elo_update(sport, elo, n)
                    old = byid.get(n["id"])
                    if old:
                        old.update(status=n["status"], hs=n["hs"], **{"as": n["as"]})
                        settle(old)
                save(f"{OUT}/{sport}/{yday}.json", yfile)
                st["ydayDone"] = True
        # today's list (every few hours)
        tfile = load(f"{OUT}/{sport}/{today}.json", {"date": today, "games": []})
        last = st.get("lastList")
        raw_list = None
        if not last or (now_dt - parse(last)).total_seconds() > LIST_EVERY_H * 3600 or not tfile["games"]:
            raw_list = call(sport, SPORTS[sport]["list"] + today)
            if raw_list is not None:
                st["lastList"] = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                save(f"{OUT}/{sport}/raw-{today}.json", raw_list)
        if raw_list is None:
            raw_list = load(f"{OUT}/{sport}/raw-{today}.json", [])
        games = [norm(sport, x) for x in raw_list]
        byid = {x["id"]: x for x in tfile["games"]}
        for x in tfile["games"]:
            upgrade_old(sport, x)
        for n in games:
            elo_update(sport, elo, n)
            old = byid.get(n["id"])
            if old:
                old.update(status=n["status"], hs=n["hs"], kickoff=n["kickoff"], **{"as": n["as"]})
                settle(old)
        # predict new games, most popular leagues first
        soon = now_dt + timedelta(minutes=10)
        todo = [n for n in games if wanted(n) and n["id"] not in byid and parse(n["kickoff"]) > soon]
        todo.sort(key=lambda n: (priority(sport, n), n["kickoff"]))
        made = 0
        per_game = 2 if SPORTS[sport]["odds"] else 1
        for n in todo:
            b = budget[sport]
            if b["used"] + per_game > DAILY_BUDGET or b["run"] + per_game > RUN_BUDGET:
                break
            h2h = call(sport, f"{SPORTS[sport]['h2h']}{n['homeId']}-{n['awayId']}")
            odds = call(sport, f"{SPORTS[sport]['odds']}{n['gid']}") if SPORTS[sport]["odds"] else None
            pr = predict(sport, n, elo, h2h, odds)
            if not pr:
                continue
            n["prediction"] = pr
            tfile["games"].append(n)
            byid[n["id"]] = n
            made += 1
        tfile["games"].sort(key=lambda x: (x["kickoff"] or "", x["league"]))
        tfile["updatedAt"] = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        save(f"{OUT}/{sport}/{today}.json", tfile)
        log(f"{sport}: new predictions {made}, today {len(tfile['games'])}, requests used today {budget[sport]['used']}")
    except Exception as e:
        log(sport, "stopped early:", repr(e))
    finally:
        st["used"] = budget[sport]["used"]
        save(f"{OUT}/{sport}/state.json", st)
        save(f"{OUT}/{sport}/elo.json", elo)
        cutoff = (now_dt - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
        for fn in os.listdir(f"{OUT}/{sport}"):
            day = fn.replace("raw-", "")[:10]
            if day[:2] == "20" and (day < cutoff or (fn.startswith("raw-") and day < yday)):
                os.remove(f"{OUT}/{sport}/{fn}")


# ---------------------------------------------------------------- summaries for the app
def summaries(now_dt):
    today = now_dt.strftime("%Y-%m-%d")
    days = sorted({(now_dt - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(KEEP_DAYS)})
    all_today, record = [], {}
    ledger = load(f"{OUT}/ledger.json", {})
    meta = {"updatedAt": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), "model": MODEL, "today": today, "sports": {}}
    for sport, cfg in SPORTS.items():
        have = [d for d in days if os.path.exists(f"{OUT}/{sport}/{d}.json")]
        meta["sports"][sport] = {"name": cfg["name"], "icon": cfg["icon"], "draws": cfg["draws"], "days": have}
        for d in have:
            for g in load(f"{OUT}/{sport}/{d}.json", {}).get("games", []):
                if g.get("result") and g.get("prediction"):
                    pr = g["prediction"]
                    ledger[g["id"]] = {"s": sport, "l": f"{g['country']} - {g['league']}", "d": d,
                                       "t": pr["tip"], "p": pr["tipProb"], "c": pr["confidence"],
                                       "ok": bool(g["result"]["correct"]), "m": bool(pr.get("hasMarket"))}
                if d == today and g.get("prediction"):
                    all_today.append(g)
    cut60 = (now_dt - timedelta(days=60)).strftime("%Y-%m-%d")
    ledger = {k: v for k, v in ledger.items() if v["d"] >= cut60}
    save(f"{OUT}/ledger.json", ledger)
    def rate(items):
        n = len(items)
        return {"games": n, "correct": sum(1 for x in items if x["ok"]),
                "rate": round(sum(1 for x in items if x["ok"]) / n, 3) if n else None}
    for window in (7, 30):
        cut = (now_dt - timedelta(days=window)).strftime("%Y-%m-%d")
        items = [v for v in ledger.values() if v["d"] >= cut]
        record[f"last{window}"] = {"all": rate(items), **{sp: rate([x for x in items if x["s"] == sp]) for sp in SPORTS}}
    bands = {}
    for name, lo, hi in (("Competitive", 0, .60), ("Moderate", .60, .70), ("Strong", .70, .80), ("Very strong", .80, 1.01)):
        bands[name] = rate([v for v in ledger.values() if lo <= v["p"] < hi])
    record["bands"] = bands
    leagues = {}
    for v in ledger.values():
        leagues.setdefault(v["l"], []).append(v)
    record["leagues"] = sorted([{"league": k, **rate(v)} for k, v in leagues.items() if len(v) >= 5],
                               key=lambda x: -x["games"])[:30]
    upcoming = [g for g in all_today if g["status"] == "scheduled"]
    def strength(g):                                   # bookmaker-checked picks first, then more signals
        pr = g["prediction"]
        return (1 if pr.get("hasMarket") else 0, pr.get("signalsUsed", 1), pr["tipProb"])
    top10 = sorted(upcoming, key=lambda g: (strength(g)[0], g["prediction"]["tipProb"]), reverse=True)[:10]
    safe = [g for g in upcoming if g["prediction"]["confidence"] != "low"
            and (g["prediction"].get("hasMarket") or g["prediction"].get("signalsUsed", 1) >= 2)]
    tips = sorted(safe, key=lambda g: g["prediction"]["tipProb"], reverse=True)[:8]
    save(f"{OUT}/top.json", {"date": today, "updatedAt": meta["updatedAt"], "top10": top10, "tips": tips})
    meta["record"] = record
    save(f"{OUT}/meta.json", meta)
    log("top10:", len(top10), "tips:", len(tips), "record:", record)


def run():
    now_dt = datetime.now(timezone.utc)
    if not KEY:
        log("no BETMIX_API_KEY secret - nothing to do")
    else:
        for sport in SPORTS:
            run_sport(sport, now_dt)
    summaries(now_dt)


if __name__ == "__main__":
    run()

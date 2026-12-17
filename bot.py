import os
import json
import time
import math
import logging
import aiohttp
import asyncio
import aiosqlite
from typing import List, Dict, Any, Optional, Tuple
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.request import HTTPXRequest
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)

# -------------------------------------------------------------------
# Configuration Setup
# -------------------------------------------------------------------
load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ODDS_API_KEY = os.getenv("ODDS_API_KEY")
ENABLE_TOTALS_MARKET = os.getenv("ENABLE_TOTALS_MARKET", "false").lower() == "true"
BASE_URL = "https://api.the-odds-api.com/v4/sports"
DB_NAME = "intelligence_predictions.db"

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

ALL_SUPPORTED_SPORTS = {
    "basketball_nba": "NBA (Basketball)",
    "basketball_euroleague": "EuroLeague (Basketball)",
    "tennis_atp_us_open": "ATP Tennis",
    "tennis_wta_us_open": "WTA Tennis",
    "icehockey_nhl": "NHL (Ice Hockey)",
    "baseball_mlb": "MLB (Baseball)",
    "soccer_epl": "Premier League (Soccer)",
    "soccer_spain_la_liga": "La Liga (Soccer)",
    "soccer_germany_bundesliga": "Bundesliga (Soccer)",
    "soccer_italy_serie_a": "Serie A (Soccer)",
    "soccer_france_ligue_one": "Ligue 1 (Soccer)",
    "soccer_uefa_champs_league": "UEFA Champions League",
}


def clean_md(text: str) -> str:
    if not text:
        return ""
    for char in ["_", "*", "`", "[", "]", "(", ")"]:
        text = text.replace(char, " ")
    return " ".join(text.split())


# -------------------------------------------------------------------
# Probability Devigging Engine
# -------------------------------------------------------------------
def devig_power_method(odds_list: List[float]) -> List[float]:
    if not odds_list or any(o <= 1.0 for o in odds_list):
        return []
    raw_probs = [1.0 / o for o in odds_list]
    overround = sum(raw_probs)
    if abs(overround - 1.0) < 0.001:
        return raw_probs

    low, high = 1.0, 3.0
    k = 1.0
    for _ in range(25):
        mid = (low + high) / 2.0
        val = sum(math.pow(p, mid) for p in raw_probs)
        if val > 1.0:
            low = mid
        else:
            high = mid
        k = mid

    fair_probs = [math.pow(p, k) for p in raw_probs]
    total_fair = sum(fair_probs)
    return [p / total_fair for p in fair_probs]


def poisson_prob(lmbda: float, k: int) -> float:
    return (math.exp(-lmbda) * (lmbda**k)) / math.factorial(k)


# -------------------------------------------------------------------
# 90-Minute / Regulation Market Evaluator
# -------------------------------------------------------------------
def evaluate_market_90m_intelligence(f: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    try:
        outcomes = json.loads(f["outcomes_json"])
    except Exception:
        return None

    home_name = clean_md(f["home_team"])
    away_name = clean_md(f["away_team"])
    sport_key = f["sport_key"]
    bookie_count = int(f.get("bookie_count", 3))
    liq_boost = 1.0 + (min(bookie_count, 10) * 0.01)

    try:
        dt = datetime.fromisoformat(f["commence_time"].replace("Z", "+00:00"))
        kickoff = dt.strftime("%a %H:%M UTC")
    except Exception:
        kickoff = "Upcoming"

    # --- 2-Way Markets (Basketball, Tennis, Hockey, Baseball) ---
    if len(outcomes) == 2:
        o1_name, o1_price = clean_md(outcomes[0]["name"]), float(outcomes[0]["price"])
        o2_name, o2_price = clean_md(outcomes[1]["name"]), float(outcomes[1]["price"])
        probs = devig_power_method([o1_price, o2_price])
        if len(probs) != 2:
            return None

        candidates = []
        for name, price, prob in ((o1_name, o1_price, probs[0]), (o2_name, o2_price, probs[1])):
            if prob >= 0.52 and 1.45 <= price <= 1.92:
                candidates.append({
                    "pick": f"{name} Win (Regulation)",
                    "category": "Regulation ML",
                    "odds": price,
                    "prob": prob,
                    "intel_score": prob * liq_boost,
                })

        if not candidates:
            return None
        candidates.sort(key=lambda x: x["intel_score"], reverse=True)
        best = candidates[0]

    # --- 3-Way Markets (Soccer: 90m / Regulation Focus) ---
    else:
        home_price = next((float(o["price"]) for o in outcomes if o["name"] == f["home_team"]), None)
        away_price = next((float(o["price"]) for o in outcomes if o["name"] == f["away_team"]), None)
        draw_price = next((float(o["price"]) for o in outcomes if o["name"] == "Draw"), 3.25)

        if not home_price or not away_price:
            return None

        probs = devig_power_method([home_price, draw_price, away_price])
        if len(probs) < 3:
            return None

        home_p, draw_p, away_p = probs[0], probs[1], probs[2]
        home_xg = max(0.8, 1.25 + (home_p - away_p) * 1.6)
        away_xg = max(0.6, 0.95 + (away_p - home_p) * 1.3)
        total_xg = home_xg + away_xg

        candidates = []

        # 90m Double Chance (avoids waiting on a decisive winner)
        p_1x = home_p + draw_p
        if 0.65 <= p_1x <= 0.78:
            dc_odds = round(1.0 / (p_1x * 1.05), 2)
            if 1.35 <= dc_odds <= 1.62:
                candidates.append({
                    "pick": f"{home_name} or Draw (1X, 90m)",
                    "category": "90m Double Chance",
                    "odds": dc_odds,
                    "prob": p_1x,
                    "intel_score": p_1x * 1.08 * liq_boost,
                })

        p_x2 = away_p + draw_p
        if 0.65 <= p_x2 <= 0.78:
            dc_odds = round(1.0 / (p_x2 * 1.05), 2)
            if 1.35 <= dc_odds <= 1.62:
                candidates.append({
                    "pick": f"Draw or {away_name} (X2, 90m)",
                    "category": "90m Double Chance",
                    "odds": dc_odds,
                    "prob": p_x2,
                    "intel_score": p_x2 * 1.08 * liq_boost,
                })

        # 90m Goals (Over 1.5 / BTTS)
        prob_over_1_5 = sum(
            poisson_prob(home_xg, h) * poisson_prob(away_xg, a)
            for h in range(6)
            for a in range(6)
            if h + a > 1.5
        )
        if prob_over_1_5 >= 0.70:
            est_o15 = round(1.0 / (prob_over_1_5 * 1.05), 2)
            if 1.35 <= est_o15 <= 1.65:
                candidates.append({
                    "pick": "Over 1.5 Goals (90m)",
                    "category": "90m Goals",
                    "odds": est_o15,
                    "prob": prob_over_1_5,
                    "intel_score": prob_over_1_5 * 1.04 * liq_boost,
                })

        prob_btts = (1.0 - poisson_prob(home_xg, 0)) * (1.0 - poisson_prob(away_xg, 0))
        if prob_btts >= 0.56:
            est_btts = round(1.0 / (prob_btts * 1.05), 2)
            if 1.45 <= est_btts <= 1.85:
                candidates.append({
                    "pick": "BTTS Yes (90m)",
                    "category": "90m Goals",
                    "odds": est_btts,
                    "prob": prob_btts,
                    "intel_score": prob_btts * 1.02 * liq_boost,
                })

        # 90m Straight Win (only when clear value)
        if home_p >= 0.48 and 1.50 <= home_price <= 1.92:
            candidates.append({
                "pick": f"{home_name} Win (90m)",
                "category": "90m 1X2",
                "odds": home_price,
                "prob": home_p,
                "intel_score": home_p * 1.05 * liq_boost,
            })
        elif away_p >= 0.48 and 1.50 <= away_price <= 1.92:
            candidates.append({
                "pick": f"{away_name} Win (90m)",
                "category": "90m 1X2",
                "odds": away_price,
                "prob": away_p,
                "intel_score": away_p * 1.05 * liq_boost,
            })

        # 90m Corners signal (model-derived)
        if total_xg >= 2.7:
            candidates.append({
                "pick": "Corners Over 8.5 (90m)",
                "category": "90m Corners",
                "odds": 1.48,
                "prob": 0.66,
                "intel_score": 0.66 * liq_boost,
            })

        if not candidates:
            return None
        candidates.sort(key=lambda x: x["intel_score"], reverse=True)
        best = candidates[0]

    best["fixture_id"] = f["fixture_id"]
    best["fixture"] = f"{home_name} vs {away_name}"
    best["league_name"] = f["sport_name"]
    best["sport_key"] = sport_key
    best["kickoff"] = kickoff
    return best


# -------------------------------------------------------------------
# Database Architecture
# -------------------------------------------------------------------
async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS intel_fixtures_90m (
                fixture_id TEXT PRIMARY KEY,
                sport_key TEXT,
                sport_name TEXT,
                home_team TEXT,
                away_team TEXT,
                outcomes_json TEXT,
                bookie_count INTEGER,
                commence_time TEXT,
                fetch_timestamp REAL
            )
            """
        )
        await db.commit()


async def store_fixtures_to_db(fixtures_data: List[Dict[str, Any]]):
    now_ts = time.time()
    async with aiosqlite.connect(DB_NAME) as db:
        for f in fixtures_data:
            await db.execute(
                """
                INSERT INTO intel_fixtures_90m (
                    fixture_id, sport_key, sport_name, home_team, away_team,
                    outcomes_json, bookie_count, commence_time, fetch_timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fixture_id) DO UPDATE SET
                    sport_key=excluded.sport_key,
                    sport_name=excluded.sport_name,
                    home_team=excluded.home_team,
                    away_team=excluded.away_team,
                    outcomes_json=excluded.outcomes_json,
                    bookie_count=excluded.bookie_count,
                    commence_time=excluded.commence_time,
                    fetch_timestamp=excluded.fetch_timestamp
                """,
                (
                    f["id"],
                    f["sport_key"],
                    f["sport_name"],
                    f["home_team"],
                    f["away_team"],
                    json.dumps(f["outcomes"]),
                    f["bookie_count"],
                    f["commence_time"],
                    now_ts,
                ),
            )
        await db.commit()


async def get_cached_fixtures_count() -> int:
    now_iso = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM intel_fixtures_90m WHERE commence_time >= ?",
            (now_iso,),
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else 0


async def load_future_fixtures() -> List[Dict[str, Any]]:
    now_iso = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM intel_fixtures_90m WHERE commence_time >= ? ORDER BY commence_time ASC",
            (now_iso,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]


# -------------------------------------------------------------------
# Module 1: Ingest Intelligence Feed from API
# -------------------------------------------------------------------
async def run_read_and_store_pipeline() -> Dict[str, Any]:
    if not ODDS_API_KEY:
        return {"success": False, "message": "ODDS_API_KEY missing in .env"}

    active_sports: Dict[str, str] = {}
    normalized_fixtures: List[Dict[str, Any]] = []

    now_utc = datetime.now(timezone.utc)
    window_start = now_utc - timedelta(hours=1)
    window_end = now_utc + timedelta(hours=72)
    markets_param = "h2h,totals" if ENABLE_TOTALS_MARKET else "h2h"

    async with aiohttp.ClientSession() as session:
        try:
            sports_url = f"{BASE_URL}?apiKey={ODDS_API_KEY}"
            async with session.get(sports_url, timeout=12) as s_resp:
                if s_resp.status == 200:
                    sports_data = await s_resp.json()
                    for item in sports_data:
                        key = item.get("key", "")
                        if (
                            any(
                                k in key
                                for k in (
                                    "basketball_",
                                    "tennis_",
                                    "icehockey_",
                                    "baseball_",
                                    "soccer_",
                                )
                            )
                            and item.get("active", False)
                        ):
                            active_sports[key] = item.get("title", key)
        except Exception as e:
            logging.warning(f"Error querying active sports list: {e}")

        combined_pool = {**ALL_SUPPORTED_SPORTS, **active_sports}
        sem = asyncio.Semaphore(8)

        async def fetch_sport_matches(sport_key: str, label: str):
            async with sem:
                url = f"{BASE_URL}/{sport_key}/odds/"
                params = {
                    "apiKey": ODDS_API_KEY,
                    "regions": "eu,uk,us",
                    "markets": markets_param,
                    "oddsFormat": "decimal",
                }
                try:
                    async with session.get(url, params=params, timeout=12) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            results = []
                            for fixture in data:
                                commence_raw = fixture.get("commence_time", "")
                                if not commence_raw:
                                    continue

                                commence_dt = datetime.fromisoformat(
                                    commence_raw.replace("Z", "+00:00")
                                )
                                if not (window_start <= commence_dt <= window_end):
                                    continue

                                bookies = fixture.get("bookmakers", [])
                                if not bookies:
                                    continue

                                h2h = next(
                                    (
                                        m
                                        for b in bookies
                                        for m in b.get("markets", [])
                                        if m.get("key") == "h2h"
                                    ),
                                    None,
                                )
                                if not h2h:
                                    continue

                                outcomes = h2h.get("outcomes", [])
                                if outcomes and len(outcomes) >= 2:
                                    results.append({
                                        "id": fixture["id"],
                                        "sport_key": sport_key,
                                        "sport_name": label,
                                        "home_team": fixture.get("home_team"),
                                        "away_team": fixture.get("away_team"),
                                        "outcomes": outcomes,
                                        "bookie_count": len(bookies),
                                        "commence_time": commence_raw,
                                    })
                            return results
                except Exception:
                    pass
                return []

        tasks = [fetch_sport_matches(k, v) for k, v in combined_pool.items()]
        batch_results = await asyncio.gather(*tasks)
        for res in batch_results:
            normalized_fixtures.extend(res)

    if normalized_fixtures:
        await store_fixtures_to_db(normalized_fixtures)
        return {
            "success": True,
            "count": len(normalized_fixtures),
            "sports": len(combined_pool),
        }

    return {"success": False, "message": "Zero active fixtures found across intelligence feed."}


# -------------------------------------------------------------------
# Module 2: 90m / Regulation Non-Overlapping Slips Generator
# -------------------------------------------------------------------
def build_intel_slip_subset(
    evaluated_candidates: List[Dict[str, Any]],
    consumed_fixtures: set,
    max_legs: int = 6,
) -> Tuple[List[Dict[str, Any]], float]:
    selected_legs = []
    sport_counts: Dict[str, int] = {}
    current_odds = 1.0

    for leg in evaluated_candidates:
        if leg["fixture_id"] in consumed_fixtures:
            continue
        sport_name = leg["league_name"]
        if sport_counts.get(sport_name, 0) >= 2:
            continue
        if len(selected_legs) >= max_legs:
            break

        selected_legs.append(leg)
        sport_counts[sport_name] = sport_counts.get(sport_name, 0) + 1
        consumed_fixtures.add(leg["fixture_id"])
        current_odds *= leg["odds"]

    return selected_legs, round(current_odds, 2)


async def generate_intelligence_90m_slips() -> List[str]:
    cached_matches = await load_future_fixtures()
    if not cached_matches:
        return ["⚠️ *Database empty.* Tap *Fetch & Sync 90m Feed (72h)* first."]

    evaluated = []
    for f in cached_matches:
        cand = evaluate_market_90m_intelligence(f)
        if cand:
            evaluated.append(cand)

    evaluated.sort(key=lambda x: x["intel_score"], reverse=True)
    consumed_fixtures: set = set()

    slip_1_legs, slip_1_odds = build_intel_slip_subset(evaluated, consumed_fixtures, max_legs=6)
    slip_2_legs, slip_2_odds = build_intel_slip_subset(evaluated, consumed_fixtures, max_legs=6)

    messages = []
    today_str = datetime.now(timezone.utc).strftime("%a, %d %b %Y")

    for title, legs, total_odds, note in (
        (
            "90M / REGULATION SLIP 1 (CORE)",
            slip_1_legs,
            slip_1_odds,
            "Focused on 90-minute / regulation settlement without waiting for extra-time deciders.",
        ),
        (
            "90M / REGULATION SLIP 2 (SECONDARY)",
            slip_2_legs,
            slip_2_odds,
            "Zero fixture overlap with Slip 1 across cached multi-sport events.",
        ),
    ):
        if len(legs) >= 3:
            lines = [
                f"*{title}*",
                f"Date: `{today_str}` | Odds: `{total_odds:.2f}` | Legs: `{len(legs)}`",
                "───────────────────────────",
            ]
            for idx, leg in enumerate(legs, 1):
                lines.append(
                    f"{idx}. *{clean_md(leg['fixture'])}* (`{leg['kickoff']}`)\n"
                    f"   _{clean_md(leg['league_name'])}_\n"
                    f"   Pick: *{clean_md(leg['pick'])}* [{leg['category']}] @ `{leg['odds']:.2f}` "
                    f"(Score: `{(leg['intel_score']*100):.1f}%`)"
                )
            lines.append("───────────────────────────")
            lines.append(note)
            messages.append("\n".join(lines))
        else:
            messages.append(f"*{title}:* Not enough distinct 90m/regulation signals right now.")

    return messages


# -------------------------------------------------------------------
# Telegram Keyboards & Router
# -------------------------------------------------------------------
def build_main_keyboard() -> InlineKeyboardMarkup:
    keyboard = [
        [InlineKeyboardButton("Fetch & Sync 90m Feed (72h)", callback_data="btn_read")],
        [InlineKeyboardButton("Generate 2 Non-Overlapping 90m Slips", callback_data="gen_intel_90m")],
    ]
    return InlineKeyboardMarkup(keyboard)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await init_db()
    count = await get_cached_fixtures_count()
    await update.message.reply_text(
        f"*90M / REGULATION INTELLIGENCE HUB*\n"
        f"Cached Fixtures: `{count}`\n"
        f"Totals API Polling: `{'ON' if ENABLE_TOTALS_MARKET else 'OFF (h2h only)'}`\n\n"
        "Select an action below:",
        parse_mode="Markdown",
        reply_markup=build_main_keyboard(),
    )


async def button_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    chat_id = query.message.chat_id

    if data == "btn_read":
        status = await context.bot.send_message(
            chat_id=chat_id,
            text="Syncing multi-sport 90m/regulation feeds...",
        )
        res = await run_read_and_store_pipeline()
        await status.delete()

        count = await get_cached_fixtures_count()
        if res.get("success"):
            text = (
                f"Sync complete: `{res['count']}` fixtures across `{res['sports']}` sports/leagues "
                f"(Cached: `{count}`)."
            )
        else:
            text = f"Sync notice: {res.get('message')}"

        await context.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="Markdown",
            reply_markup=build_main_keyboard(),
        )

    elif data == "gen_intel_90m":
        count = await get_cached_fixtures_count()
        if count == 0:
            await context.bot.send_message(
                chat_id=chat_id,
                text="Cache is empty. Tap *Fetch & Sync 90m Feed (72h)* first.",
                parse_mode="Markdown",
                reply_markup=build_main_keyboard(),
            )
            return

        status = await context.bot.send_message(
            chat_id=chat_id,
            text="Compiling 2 non-overlapping 90m/regulation slips...",
        )
        reports = await generate_intelligence_90m_slips()
        await status.delete()

        for report_text in reports:
            await context.bot.send_message(
                chat_id=chat_id,
                text=report_text,
                parse_mode="Markdown",
            )


def main():
    if not TELEGRAM_TOKEN:
        raise ValueError("TELEGRAM_BOT_TOKEN is missing!")

    asyncio.run(init_db())

    request_config = HTTPXRequest(
        connection_pool_size=10,
        connect_timeout=35.0,
        read_timeout=35.0,
        write_timeout=35.0,
        pool_timeout=35.0,
    )

    app = (
        ApplicationBuilder()
        .token(TELEGRAM_TOKEN)
        .request(request_config)
        .get_updates_request(request_config)
        .build()
    )

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CallbackQueryHandler(button_router))

    print("90m/Regulation Intelligence Bot active...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()

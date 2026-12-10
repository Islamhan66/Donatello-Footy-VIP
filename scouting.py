"""Scheduled FootyStats collection and adapters for the supplied Python models."""
import math
import threading
import time
from datetime import datetime, timedelta
from functools import lru_cache

from combo_builder import build_target_coupons, market_label, pick_match_options, select_top12_options
from data_fetcher import FootyStatsFetcher, IST_TZ
from game_scenarios import tactical_game
from matchup_analyzer import MatchupAnalyzer

REFRESH_SECONDS = 45 * 60

_lock = threading.Lock()
_snapshot = None
_attempted_at = 0
_refreshing = False
_error = None
_corners_windows = ()


@lru_cache(maxsize=1)
def matches_fetcher():
    return FootyStatsFetcher()


@lru_cache(maxsize=1)
def analyzer(corners_windows=()):
    return MatchupAnalyzer(matches_fetcher(), corners_windows=dict(corners_windows))


def set_corners_windows(windows):
    global _corners_windows
    with _lock:
        _corners_windows = tuple(sorted(windows.items()))


@lru_cache(maxsize=1)
def results_fetcher():
    return FootyStatsFetcher(cache_ttl=300)


def pick_data(pick):
    return {
        "key": pick.market_key, "prob": pick.prob, "odd": pick.odd, "warning": pick.warning,
        "labels": {
            lang: market_label(pick.market_key, pick.home_name, pick.away_name, lang)
            for lang in ("tr", "en", "ru")
        },
    }


def match_data(match):
    return {
        "match_id": match.match_id,
        "season_id": match.season_id,
        "kickoff_unix": match.kickoff_unix,
        "home_name": match.home_name,
        "away_name": match.away_name,
        "league_name": match.league_name,
        "country": match.country,
        "referee_name": match.referee_name,
        "referee_avg_yellows": match.referee_avg_yellows,
        "referee_games": match.referee_games,
        "compact_brief": match.to_compact_ai_brief(),
        "tactical_scenarios": tactical_game(match.lam_home, match.lam_away),
        "best_options": [pick_data(pick) for pick in pick_match_options(match, max_options=2)],
        "math_projections": {
            "avg_yellow_total": match.avg_yellow_total if match.has_cards else None,
            "exp_corners_home": match.exp_corners_home if match.has_corners else None,
            "exp_corners_away": match.exp_corners_away if match.has_corners else None,
            "lam_home": match.lam_home,
            "lam_away": match.lam_away,
        },
    }


def calculate_snapshot():
    with _lock:
        windows = _corners_windows
    pipeline = analyzer(windows)
    first_day = datetime.now(IST_TZ).date()
    provider_matches = []
    for day in (first_day, first_day + timedelta(days=1)):
        provider_matches.extend(
            pipeline.fetcher.get_matches_by_date(day.isoformat(), only_upcoming=True, refresh=True)
        )
    unique = {match["id"]: match for match in provider_matches if match.get("id")}
    computed = pipeline.analyze_matches_batch(list(unique.values()))
    computed.sort(key=lambda match: (match.kickoff_unix, match.match_id))
    return computed


def _refresh():
    global _snapshot, _refreshing, _error
    try:
        matches = calculate_snapshot()
    except (RuntimeError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        with _lock:
            _error = type(exc).__name__
    else:
        with _lock:
            _snapshot = (int(time.time()), matches)
            _error = None
    finally:
        with _lock:
            _refreshing = False


def request_refresh():
    global _attempted_at, _refreshing
    with _lock:
        current = int(time.time())
        if not _refreshing and current - _attempted_at >= (300 if _error else REFRESH_SECONDS):
            _attempted_at = current
            _refreshing = True
            threading.Thread(target=_refresh, name="footy-refresh", daemon=True).start()
        return {"refreshing": _refreshing, "last_success": _snapshot[0] if _snapshot else None,
                "matches_analyzed": len(_snapshot[1]) if _snapshot else None, "last_error": _error}


def snapshot():
    request_refresh()
    with _lock:
        result = _snapshot
    if not result or time.time() - result[0] > REFRESH_SECONDS + 600:
        raise RuntimeError("FootyStats snapshot missing or stale")
    return result[1]


def coming_coupons(eligible_ids, timestamp):
    matches = [match for match in snapshot() if match.match_id in eligible_ids and
               0 < match.kickoff_unix - timestamp <= 7200]
    choices = select_top12_options(matches, limit=12, strict_only=True)
    coupon = next((coupon for coupon in build_target_coupons(choices, targets=(2.5,)).values() if coupon), None)
    if not coupon:
        return None
    return {
        "legs": [{"match_id": leg.primary.match_id, "home_name": leg.primary.home_name,
                  "away_name": leg.primary.away_name, **pick_data(leg.primary)} for leg in coupon.legs],
        "probability": coupon.combined_prob,
        "odds": coupon.total_odd,
    }


def result_data(kickoffs):
    dates = {datetime.fromtimestamp(kickoff, IST_TZ).date().isoformat() for kickoff in kickoffs}
    return {
        int(match["id"]): match
        for date in sorted(dates)
        for match in results_fetcher().get_matches_by_date(date)
        if match.get("id")
    }


def _total(match, home_key, away_key):
    values = []
    for key in (home_key, away_key):
        try:
            value = float(match[key])
        except (KeyError, TypeError, ValueError):
            return None
        if not math.isfinite(value) or value < 0:
            return None
        values.append(value)
    return sum(values)


def settle_pick(market, match):
    status = str(match.get("status", "")).lower()
    if status in {"cancelled", "canceled", "abandoned", "suspended"}:
        return "void"
    if status not in {"complete", "completed", "finished", "ft"}:
        return None
    totals = {
        "goals": _total(match, "homeGoalCount", "awayGoalCount"),
        "corners": _total(match, "team_a_corners", "team_b_corners"),
        "yellow": _total(match, "team_a_yellow_cards", "team_b_yellow_cards"),
    }
    if market in {"home_win", "away_win", "draw", "dc_1x", "dc_x2", "dc_12", "btts_yes", "btts_no"}:
        if totals["goals"] is None:
            return None
        home, away = float(match["homeGoalCount"]), float(match["awayGoalCount"])
        outcomes = {"home_win": home > away, "away_win": away > home, "draw": home == away,
                    "dc_1x": home >= away, "dc_x2": away >= home, "dc_12": home != away,
                    "btts_yes": home > 0 and away > 0, "btts_no": home == 0 or away == 0}
        return "won" if outcomes[market] else "lost"
    factors = market.split("_")
    group, direction, line = ("goals", *factors) if len(factors) == 2 else factors if len(factors) == 3 else (None, None, "")
    if group not in totals or direction not in {"over", "under"} or not line.isdigit():
        return None
    total = totals[group]
    if total is None:
        return None
    threshold = int(line) / 10
    if total == threshold:
        return "void"
    win = total > threshold if direction == "over" else total < threshold
    return "won" if win else "lost"

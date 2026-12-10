"""Walk-forward comparison of recent-corner windows; never reads future fixtures."""
from statistics import mean

from data_fetcher import safe_float, safe_int
from math_engine import calculate_corner_markets
from tactical_profiler import RECENT_CORNERS_WINDOW, build_league_profile

WINDOWS = (5, RECENT_CORNERS_WINDOW, 10)
MIN_FOLD = 20
MIN_IMPROVEMENT = 0.01


def valid_match(match):
    return (str(match.get("status")).lower() in {"complete", "finished", "ft"} and
            bool(safe_int(match.get("date_unix"))) and
            all(value is not None and value >= 0 for value in [
                safe_float(match.get("team_a_corners")), safe_float(match.get("team_b_corners"))
            ]))


def probability(match, history, season, meta, window):
    profile = build_league_profile(season, history, meta, corners_window=window)
    home = profile.teams.get(safe_int(match.get("homeID")))
    away = profile.teams.get(safe_int(match.get("awayID")))
    if not home or not away or min(home.corners_games, away.corners_games) < 5:
        return None
    home_corners = min(9.5, max(2.0, profile.avg_home_corners * home.home_corn_for_ratio * away.away_corn_ag_ratio))
    away_corners = min(9.0, max(1.8, profile.avg_away_corners * away.away_corn_for_ratio * home.home_corn_ag_ratio))
    return calculate_corner_markets(home_corners, away_corners, profile.disp_corners)["corners_over_95"]


def audit_corners(matches, season, meta, limit=80, incumbent=RECENT_CORNERS_WINDOW):
    verified = sorted(filter(valid_match, matches), key=lambda match: int(match["date_unix"]))
    losses = {window: [] for window in WINDOWS}
    for index in range(max(24, len(verified) - limit), len(verified)):
        match = verified[index]
        kickoff = int(match["date_unix"])
        history = [previous for previous in verified[:index] if int(previous["date_unix"]) < kickoff]
        result = float(match["team_a_corners"]) + float(match["team_b_corners"]) > 9.5
        estimates = {window: probability(match, history, season, meta, window) for window in WINDOWS}
        if all(estimate is not None for estimate in estimates.values()):
            for window, estimate in estimates.items():
                losses[window].append((estimate - int(result)) ** 2)
    samples = len(losses[RECENT_CORNERS_WINDOW])
    if samples < 2 * MIN_FOLD:
        return {"matches": samples, "recommended_window": None}
    midpoint = samples // 2
    scores = {window: (mean(values[:midpoint]), mean(values[midpoint:])) for window, values in losses.items()}
    baseline = scores[incumbent]
    winner = min(scores, key=lambda window: sum(scores[window]))
    supported = all(old - new >= MIN_IMPROVEMENT for old, new in zip(baseline, scores[winner]))
    return {"matches": samples, "brier_by_window": scores, "recommended_window": winner if supported else None}

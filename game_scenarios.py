"""Illustrative tactical game with separate payoffs and explicit assumptions."""
from math_engine import calculate_goal_markets

ACTIONS = ("balanced", "press")
# Scenario parameters, separate from the production forecast.
PRESS_ATTACK = 1.10
PRESS_EXPOSURE = 1.08


def tactical_game(home_xg, away_xg):
    """Return pure best-response pairs under a two-action expected-points model."""
    scenarios = {}
    for home in ACTIONS:
        for away in ACTIONS:
            h = home_xg * (PRESS_ATTACK if home == "press" else 1) * (PRESS_EXPOSURE if away == "press" else 1)
            a = away_xg * (PRESS_ATTACK if away == "press" else 1) * (PRESS_EXPOSURE if home == "press" else 1)
            probabilities, _ = calculate_goal_markets(h, a)
            home_win, draw, away_win = (probabilities[k] for k in ("home_win", "draw", "away_win"))
            scenarios[(home, away)] = (3 * home_win + draw, 3 * away_win + draw)
    pairs = []
    for (home, away), (home_points, away_points) in scenarios.items():
        if (home_points >= max(scenarios[action, away][0] for action in ACTIONS)
                and away_points >= max(scenarios[home, action][1] for action in ACTIONS)):
            pairs.append({"home": home, "away": away, "expected_points": [home_points, away_points]})
    return {"assumptions": {"press_attack": PRESS_ATTACK, "press_exposure": PRESS_EXPOSURE},
            "pure_equilibria": pairs}

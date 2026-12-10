import math
from typing import Dict, List, Tuple

MAX_GOALS = 10
DEFAULT_DC_RHO = -0.08
DEFAULT_CORNER_DISPERSION = 1.35
DEFAULT_CARD_DISPERSION = 1.25
DEFAULT_OVERROUND = 1.06


def poisson_pmf(k: int, lam: float) -> float:
    if lam <= 0.0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam + k * math.log(lam) - math.lgamma(k + 1))


def negbin_pmf(k: int, mu: float, dispersion: float) -> float:
    """Negative Binomial (dispersion = Var / Mean > 1.0)."""
    if mu <= 0.02:
        return 1.0 if k == 0 else 0.0
    if dispersion <= 1.03:
        return poisson_pmf(k, mu)

    p = 1.0 / dispersion
    r = mu / (dispersion - 1.0)
    log_prob = (
        math.lgamma(k + r)
        - math.lgamma(k + 1)
        - math.lgamma(r)
        + r * math.log(p)
        + k * math.log(1.0 - p)
    )
    return math.exp(log_prob)


def negbin_over(line: float, mu: float, dispersion: float) -> float:
    threshold = int(math.floor(line)) + 1
    cdf = sum(negbin_pmf(k, mu, dispersion) for k in range(threshold))
    return max(0.01, min(0.99, 1.0 - cdf))


def negbin_under(line: float, mu: float, dispersion: float) -> float:
    return max(0.01, min(0.99, 1.0 - negbin_over(line, mu, dispersion)))


def _dixon_coles_tau(hg: int, ag: int, lam_h: float, lam_a: float, rho: float) -> float:
    if hg == 0 and ag == 0:
        return max(0.08, 1.0 - lam_h * lam_a * rho)
    if hg == 0 and ag == 1:
        return max(0.08, 1.0 + lam_h * rho)
    if hg == 1 and ag == 0:
        return max(0.08, 1.0 + lam_a * rho)
    if hg == 1 and ag == 1:
        return max(0.08, 1.0 - rho)
    return 1.0


def build_score_matrix(
    lam_home: float,
    lam_away: float,
    rho: float = DEFAULT_DC_RHO,
    max_goals: int = MAX_GOALS,
) -> List[List[float]]:
    lh = max(0.15, min(lam_home, 4.5))
    la = max(0.15, min(lam_away, 4.5))

    safe_rho = rho
    if safe_rho < 0.0:
        max_abs_rho = min(0.12, 0.80 / max(lh, la, 1.0))
        safe_rho = max(safe_rho, -max_abs_rho)

    p_h = [poisson_pmf(i, lh) for i in range(max_goals + 1)]
    p_a = [poisson_pmf(j, la) for j in range(max_goals + 1)]

    matrix: List[List[float]] = []
    total_prob = 0.0

    for i in range(max_goals + 1):
        row: List[float] = []
        for j in range(max_goals + 1):
            prob = p_h[i] * p_a[j] * _dixon_coles_tau(i, j, lh, la, safe_rho)
            row.append(prob)
            total_prob += prob
        matrix.append(row)

    if total_prob > 0.0:
        inv = 1.0 / total_prob
        for i in range(max_goals + 1):
            for j in range(max_goals + 1):
                matrix[i][j] *= inv

    return matrix


def calculate_goal_markets(
    lam_home: float,
    lam_away: float,
    rho: float = DEFAULT_DC_RHO,
) -> Tuple[Dict[str, float], List[Tuple[str, float]]]:
    """Полная сетка рынков по голам, исходам, ОЗ, форам и инд. тоталам из матрицы Диксона-Коулза."""
    matrix = build_score_matrix(lam_home, lam_away, rho=rho)

    p_home = p_draw = p_away = 0.0
    p_btts_yes = 0.0
    over_totals = {k: 0.0 for k in (1, 2, 3, 4, 5, 6)}
    home_over = {k: 0.0 for k in (1, 2, 3, 4)}
    away_over = {k: 0.0 for k in (1, 2, 3, 4)}
    h_handicaps = {h: 0.0 for h in (-2.5, -1.5, -0.5, 0.5, 1.5, 2.5)}
    a_handicaps = {h: 0.0 for h in (-2.5, -1.5, -0.5, 0.5, 1.5, 2.5)}

    scores: List[Tuple[str, float]] = []

    for i, row in enumerate(matrix):
        for j, p in enumerate(row):
            scores.append((f"{i}:{j}", p))
            tot = i + j
            if i > j:
                p_home += p
            elif i == j:
                p_draw += p
            else:
                p_away += p

            if i >= 1 and j >= 1:
                p_btts_yes += p

            for k in over_totals:
                if tot >= k:
                    over_totals[k] += p
            for k in home_over:
                if i >= k:
                    home_over[k] += p
                if j >= k:
                    away_over[k] += p
            for h in h_handicaps:
                if (i + h) > j:
                    h_handicaps[h] += p
                if (j + h) > i:
                    a_handicaps[h] += p

    scores.sort(key=lambda x: x[1], reverse=True)
    top_scores = [(sc, round(pr, 4)) for sc, pr in scores[:3]]

    probs: Dict[str, float] = {
        "home_win": round(p_home, 4),
        "draw": round(p_draw, 4),
        "away_win": round(p_away, 4),
        "dc_1x": round(min(0.99, p_home + p_draw), 4),
        "dc_x2": round(min(0.99, p_away + p_draw), 4),
        "dc_12": round(min(0.99, p_home + p_away), 4),
        "btts_yes": round(p_btts_yes, 4),
        "btts_no": round(max(0.01, 1.0 - p_btts_yes), 4),
    }

    line_map = {1: "05", 2: "15", 3: "25", 4: "35", 5: "45", 6: "55"}
    for k, suffix in line_map.items():
        po = max(0.01, min(0.99, over_totals[k]))
        probs[f"over_{suffix}"] = round(po, 4)
        probs[f"under_{suffix}"] = round(max(0.01, 1.0 - po), 4)

    for k, suffix in ((1, "05"), (2, "15"), (3, "25"), (4, "35")):
        ph = max(0.01, min(0.99, home_over[k]))
        pa = max(0.01, min(0.99, away_over[k]))
        probs[f"home_goals_over_{suffix}"] = round(ph, 4)
        probs[f"home_goals_under_{suffix}"] = round(max(0.01, 1.0 - ph), 4)
        probs[f"away_goals_over_{suffix}"] = round(pa, 4)
        probs[f"away_goals_under_{suffix}"] = round(max(0.01, 1.0 - pa), 4)

    for h in (-2.5, -1.5, -0.5, 0.5, 1.5, 2.5):
        probs[f"home_handicap_{h:+g}"] = round(max(0.01, min(0.99, h_handicaps[h])), 4)
        probs[f"away_handicap_{h:+g}"] = round(max(0.01, min(0.99, a_handicaps[h])), 4)

    return probs, top_scores


def calculate_corner_markets(
    exp_hc: float,
    exp_ac: float,
    dispersion: float = DEFAULT_CORNER_DISPERSION,
) -> Dict[str, float]:
    """Вероятности общих и индивидуальных угловых по Negative Binomial."""
    tot = exp_hc + exp_ac
    disp_tot = min(1.85, dispersion * 1.05)
    probs: Dict[str, float] = {}

    for line, suffix in (
        (6.5, "65"), (7.5, "75"), (8.5, "85"), (9.5, "95"),
        (10.5, "105"), (11.5, "115"), (12.5, "125"),
    ):
        po = negbin_over(line, tot, disp_tot)
        probs[f"corners_over_{suffix}"] = round(po, 4)
        probs[f"corners_under_{suffix}"] = round(max(0.01, 1.0 - po), 4)

    for line, suffix in (
        (2.5, "25"), (3.5, "35"), (4.5, "45"),
        (5.5, "55"), (6.5, "65"), (7.5, "75"),
    ):
        ph = negbin_over(line, exp_hc, dispersion)
        pa = negbin_over(line, exp_ac, dispersion)
        probs[f"home_corners_over_{suffix}"] = round(ph, 4)
        probs[f"home_corners_under_{suffix}"] = round(max(0.01, 1.0 - ph), 4)
        probs[f"away_corners_over_{suffix}"] = round(pa, 4)
        probs[f"away_corners_under_{suffix}"] = round(max(0.01, 1.0 - pa), 4)

    return probs


def calculate_card_markets(
    exp_hy: float,
    exp_ay: float,
    dispersion: float = DEFAULT_CARD_DISPERSION,
) -> Dict[str, float]:
    """Вероятности общих и индивидуальных жёлтых карточек по Negative Binomial."""
    tot = exp_hy + exp_ay
    disp_tot = min(1.80, dispersion * 1.05)
    probs: Dict[str, float] = {}

    for line, suffix in ((2.5, "25"), (3.5, "35"), (4.5, "45"), (5.5, "55"), (6.5, "65")):
        po = negbin_over(line, tot, disp_tot)
        probs[f"yellow_over_{suffix}"] = round(po, 4)
        probs[f"yellow_under_{suffix}"] = round(max(0.01, 1.0 - po), 4)

    for line, suffix in ((0.5, "05"), (1.5, "15"), (2.5, "25"), (3.5, "35")):
        ph = negbin_over(line, exp_hy, dispersion)
        pa = negbin_over(line, exp_ay, dispersion)
        probs[f"home_yellow_over_{suffix}"] = round(ph, 4)
        probs[f"home_yellow_under_{suffix}"] = round(max(0.01, 1.0 - ph), 4)
        probs[f"away_yellow_over_{suffix}"] = round(pa, 4)
        probs[f"away_yellow_under_{suffix}"] = round(max(0.01, 1.0 - pa), 4)

    return probs


def implied_probability(odd: float) -> float:
    if odd <= 1.01:
        return 0.99
    return min(0.99, (1.0 / odd) / DEFAULT_OVERROUND)


def compute_devigged_market_probs(real_odds: Dict[str, float]) -> Dict[str, float]:
    fair: Dict[str, float] = {}

    if all(k in real_odds for k in ("home_win", "draw", "away_win")):
        raw = [1.0 / real_odds[k] for k in ("home_win", "draw", "away_win")]
        s = sum(raw)
        p1, px, p2 = raw[0] / s, raw[1] / s, raw[2] / s
        fair["home_win"] = round(p1, 4)
        fair["draw"] = round(px, 4)
        fair["away_win"] = round(p2, 4)
        fair["dc_1x"] = round(min(0.99, p1 + px), 4)
        fair["dc_x2"] = round(min(0.99, px + p2), 4)
        fair["dc_12"] = round(min(0.99, p1 + p2), 4)

    pairs = [
        ("over_15", "under_15"),
        ("over_25", "under_25"),
        ("over_35", "under_35"),
        ("over_45", "under_45"),
        ("btts_yes", "btts_no"),
        ("corners_over_85", "corners_under_85"),
        ("corners_over_95", "corners_under_95"),
        ("corners_over_105", "corners_under_105"),
        ("yellow_over_35", "yellow_under_35"),
        ("yellow_over_45", "yellow_under_45"),
        ("yellow_over_55", "yellow_under_55"),
    ]
    for k1, k2 in pairs:
        if k1 in real_odds and k2 in real_odds:
            a, b = 1.0 / real_odds[k1], 1.0 / real_odds[k2]
            tot = a + b
            fair[k1] = round(a / tot, 4)
            fair[k2] = round(b / tot, 4)

    for k, odd in real_odds.items():
        if k not in fair and odd > 1.01:
            fair[k] = round(implied_probability(odd), 4)

    return fair
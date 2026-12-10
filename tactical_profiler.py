import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from data_fetcher import safe_float, safe_int

RECENT_GOALS_WINDOW = 6     # Окно последних матчей для повышенного веса по голам
RECENT_CORNERS_WINDOW = 6   # Окно последних матчей для угловых (5–7 игр)
RECENT_CARDS_WINDOW = 6     # Окно последних матчей для жёлтых карточек (5–7 игр)
RECENT_GOALS_WEIGHT = 0.55  # 55% последние матчи + 45% весь сезон
SHRINKAGE_PRIOR = 4.0       # Мягкое сглаживание к среднему лиги при малой выборке


def _clamp(val: float, low: float, high: float) -> float:
    return max(low, min(val, high))


def _mean(vals: List[float], default: float = 0.0) -> float:
    return (sum(vals) / len(vals)) if vals else default


def _dispersion(vals: List[float], default: float, lo: float = 1.05, hi: float = 1.85) -> float:
    """Оценка сверхдисперсии Var / Mean для Negative Binomial."""
    if len(vals) < 10:
        return default
    mu = _mean(vals)
    if mu <= 0.1:
        return default
    var = sum((x - mu) ** 2 for x in vals) / len(vals)
    return round(_clamp(var / mu, lo, hi), 3)


def _shrunk_ratio(vals: List[float], league_avg: float, prior: float = SHRINKAGE_PRIOR) -> float:
    if not vals or league_avg <= 0.05:
        return 1.0
    n = len(vals)
    smoothed = (sum(vals) + prior * league_avg) / (n + prior)
    return _clamp(smoothed / league_avg, 0.45, 2.15)


@dataclass
class TeamProfile:
    team_id: int
    name: str
    position: int
    tier: int                     # 1 = Топ, 2 = Середняк, 3 = Дно
    total_games: int
    xg_games: int
    corners_games: int
    cards_games: int

    # Коэффициенты атаки/защиты по голам (весь сезон + повышенный вес последних игр)
    home_att_ratio: float
    home_def_ratio: float
    away_att_ratio: float
    away_def_ratio: float

    # Профили против тиров соперника: tier -> (att_ratio, def_ratio, sample_count)
    home_vs_tier: Dict[int, Tuple[float, float, int]] = field(default_factory=dict)
    away_vs_tier: Dict[int, Tuple[float, float, int]] = field(default_factory=dict)

    # Коэффициенты угловых по окну последних 6 матчей
    home_corn_for_ratio: float = 1.0
    home_corn_ag_ratio: float = 1.0
    away_corn_for_ratio: float = 1.0
    away_corn_ag_ratio: float = 1.0
    flank_index: float = 1.0

    # Последние 5 матчей по угловым (для проверок и ИИ-аудита)
    corners_last5_for: List[int] = field(default_factory=list)
    corners_last5_against: List[int] = field(default_factory=list)
    corners_last5_totals: List[int] = field(default_factory=list)
    corners_last5_avg_total: float = 0.0

    # Жёлтые карточки по окну последних 6 матчей
    avg_yellow_for: float = 1.9
    avg_yellow_against: float = 1.9
    avg_yellow_cards: float = 1.9

    # Средние показатели для краткой сводки ИИ
    xg_for_avg: float = 0.0
    xg_against_avg: float = 0.0
    goals_for_avg: float = 0.0
    goals_against_avg: float = 0.0
    form_note: str = ""


@dataclass
class LeagueProfile:
    season_id: int
    name: str
    class_code: str
    class_weight: float
    is_euro_cup: bool
    is_low_cup: bool

    avg_home_goals: float
    avg_away_goals: float
    avg_home_corners: float
    avg_away_corners: float
    avg_home_yellows: float
    avg_away_yellows: float
    disp_corners: float
    disp_yellows: float

    has_xg: bool
    has_corners: bool
    has_cards: bool
    teams: Dict[int, TeamProfile] = field(default_factory=dict)


def _extract_yellows(m: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    ya = safe_float(m.get("team_a_yellow_cards"))
    yb = safe_float(m.get("team_b_yellow_cards"))
    if ya is None:
        ya = safe_float(m.get("team_a_cards_num"))
    if yb is None:
        yb = safe_float(m.get("team_b_cards_num"))
    return ya, yb


def _blend_season_and_recent(
    all_vals: List[float],
    recent_window: int,
    recent_weight: float,
    league_avg: float,
) -> float:
    if not all_vals:
        return 1.0
    season_ratio = _shrunk_ratio(all_vals, league_avg, prior=SHRINKAGE_PRIOR)
    recent_vals = all_vals[-recent_window:]
    if len(recent_vals) < 2:
        return season_ratio
    recent_ratio = _shrunk_ratio(recent_vals, league_avg, prior=2.5)
    return _clamp(
        recent_weight * recent_ratio + (1.0 - recent_weight) * season_ratio,
        0.45,
        2.15,
    )


def build_league_profile(
    season_id: int,
    matches: List[Dict[str, Any]],
    meta: Dict[str, Any],
) -> LeagueProfile:
    """Строит чистый профиль лиги и всех её команд из завершённых матчей сезона."""
    now_ts = int(time.time())
    completed: List[Dict[str, Any]] = []

    for m in matches:
        status = str(m.get("status") or "").strip().lower()
        if status not in ("complete", "finished", "ft"):
            continue
        hg = safe_int(m.get("homeGoalCount"))
        ag = safe_int(m.get("awayGoalCount"))
        hid = safe_int(m.get("homeID"))
        aid = safe_int(m.get("awayID"))
        if not hid or not aid or hg is None or ag is None:
            continue
        ts = safe_int(m.get("date_unix"), 0) or 0
        if ts > now_ts + 3600:
            continue
        completed.append(m)

    completed.sort(key=lambda x: safe_int(x.get("date_unix"), 0) or 0)

    # 1. Турнирная таблица для тиров (1=Топ, 2=Середняк, 3=Дно)
    pts: Dict[int, int] = defaultdict(int)
    gd: Dict[int, int] = defaultdict(int)
    gf: Dict[int, int] = defaultdict(int)
    team_names: Dict[int, str] = {}

    hg_all: List[float] = []
    ag_all: List[float] = []
    hc_all: List[float] = []
    ac_all: List[float] = []
    tot_c_all: List[float] = []
    hy_all: List[float] = []
    ay_all: List[float] = []
    tot_y_all: List[float] = []
    xg_matches_cnt = 0

    for m in completed:
        hid = safe_int(m.get("homeID"))
        aid = safe_int(m.get("awayID"))
        hg = safe_int(m.get("homeGoalCount"), 0) or 0
        ag = safe_int(m.get("awayGoalCount"), 0) or 0

        if m.get("home_name"):
            team_names[hid] = str(m["home_name"]).strip()
        if m.get("away_name"):
            team_names[aid] = str(m["away_name"]).strip()

        pts[hid] += 3 if hg > ag else (1 if hg == ag else 0)
        pts[aid] += 3 if ag > hg else (1 if hg == ag else 0)
        gd[hid] += hg - ag
        gd[aid] += ag - hg
        gf[hid] += hg
        gf[aid] += ag

        hg_all.append(min(float(hg), 5.0))
        ag_all.append(min(float(ag), 5.0))

        hxg = safe_float(m.get("team_a_xg"))
        axg = safe_float(m.get("team_b_xg"))
        if hxg is not None and axg is not None and (hxg > 0.0 or axg > 0.0):
            xg_matches_cnt += 1

        hc = safe_float(m.get("team_a_corners"))
        ac = safe_float(m.get("team_b_corners"))
        if hc is not None and ac is not None:
            hc_all.append(hc)
            ac_all.append(ac)
            tot_c_all.append(hc + ac)

        hy, ay = _extract_yellows(m)
        if hy is not None and ay is not None:
            hy_all.append(hy)
            ay_all.append(ay)
            tot_y_all.append(hy + ay)

    ranked_ids = sorted(pts.keys(), key=lambda t: (pts[t], gd[t], gf[t]), reverse=True)
    n_teams = max(1, len(ranked_ids))
    pos_map: Dict[int, int] = {tid: idx + 1 for idx, tid in enumerate(ranked_ids)}
    tier_map: Dict[int, int] = {}
    top_cut = max(1, round(n_teams * 0.30))
    bot_cut = max(top_cut + 1, round(n_teams * 0.70))
    for tid, pos in pos_map.items():
        if pos <= top_cut:
            tier_map[tid] = 1
        elif pos > bot_cut:
            tier_map[tid] = 3
        else:
            tier_map[tid] = 2

    # Средние по лиге с мягким байесовским приором
    prior_n = 20.0
    avg_hg = (sum(hg_all) + prior_n * 1.48) / (len(hg_all) + prior_n)
    avg_ag = (sum(ag_all) + prior_n * 1.18) / (len(ag_all) + prior_n)
    avg_hc = (sum(hc_all) + 12.0 * 5.20) / (len(hc_all) + 12.0) if hc_all else 5.20
    avg_ac = (sum(ac_all) + 12.0 * 4.35) / (len(ac_all) + 12.0) if ac_all else 4.35
    avg_hy = (sum(hy_all) + 12.0 * 1.95) / (len(hy_all) + 12.0) if hy_all else 1.95
    avg_ay = (sum(ay_all) + 12.0 * 2.15) / (len(ay_all) + 12.0) if ay_all else 2.15

    disp_c = _dispersion(tot_c_all, default=1.35, lo=1.08, hi=1.80)
    disp_y = _dispersion(tot_y_all, default=1.25, lo=1.06, hi=1.70)

    has_xg = len(completed) > 0 and (xg_matches_cnt / len(completed)) >= 0.45
    has_corners = len(completed) > 0 and (len(hc_all) / len(completed)) >= 0.50
    has_cards = len(completed) > 0 and (len(hy_all) / len(completed)) >= 0.50

    # 2. Сбор историй по каждой команде
    team_records: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for m in completed:
        hid = safe_int(m.get("homeID"))
        aid = safe_int(m.get("awayID"))
        hg = float(safe_int(m.get("homeGoalCount"), 0) or 0)
        ag = float(safe_int(m.get("awayGoalCount"), 0) or 0)
        hxg = safe_float(m.get("team_a_xg"))
        axg = safe_float(m.get("team_b_xg"))
        valid_xg = hxg is not None and axg is not None and (hxg > 0.0 or axg > 0.0)
        hc = safe_float(m.get("team_a_corners"))
        ac = safe_float(m.get("team_b_corners"))
        hy, ay = _extract_yellows(m)

        # Комбинированная метрика гола (60% xG + 40% фактические голы, если есть xG)
        h_perf = (0.60 * min(hxg, 4.5) + 0.40 * min(hg, 5.0)) if valid_xg else min(hg, 5.0)
        a_perf = (0.60 * min(axg, 4.5) + 0.40 * min(ag, 5.0)) if valid_xg else min(ag, 5.0)

        team_records[hid].append({
            "is_home": True,
            "opp_tier": tier_map.get(aid, 2),
            "gf": hg, "ga": ag,
            "perf_for": h_perf, "perf_ag": a_perf,
            "xg_for": hxg if valid_xg else None, "xg_ag": axg if valid_xg else None,
            "c_for": hc, "c_ag": ac,
            "y_for": hy, "y_ag": ay,
        })
        team_records[aid].append({
            "is_home": False,
            "opp_tier": tier_map.get(hid, 2),
            "gf": ag, "ga": hg,
            "perf_for": a_perf, "perf_ag": h_perf,
            "xg_for": axg if valid_xg else None, "xg_ag": hxg if valid_xg else None,
            "c_for": ac, "c_ag": hc,
            "y_for": ay, "y_ag": hy,
        })

    # 3. Построение профилей команд
    teams: Dict[int, TeamProfile] = {}
    avg_c_any = 0.5 * (avg_hc + avg_ac)

    for tid, recs in team_records.items():
        home_recs = [r for r in recs if r["is_home"]]
        away_recs = [r for r in recs if not r["is_home"]]

        all_perf_for = [r["perf_for"] for r in recs]
        all_perf_ag = [r["perf_ag"] for r in recs]

        # Голы: весь сезон + повышенный вес последних игр (дом/выезд + страховка общими играми)
        h_for_vals = [r["perf_for"] for r in home_recs] or all_perf_for
        h_ag_vals = [r["perf_ag"] for r in home_recs] or all_perf_ag
        a_for_vals = [r["perf_for"] for r in away_recs] or all_perf_for
        a_ag_vals = [r["perf_ag"] for r in away_recs] or all_perf_ag

        # Смешиваем домашние/выездные показатели (70%) с общей формой команды (30%)
        avg_g_any = 0.5 * (avg_hg + avg_ag)
        overall_att = _blend_season_and_recent(all_perf_for, RECENT_GOALS_WINDOW, RECENT_GOALS_WEIGHT, avg_g_any)
        overall_def = _blend_season_and_recent(all_perf_ag, RECENT_GOALS_WINDOW, RECENT_GOALS_WEIGHT, avg_g_any)

        home_att = 0.70 * _blend_season_and_recent(h_for_vals, RECENT_GOALS_WINDOW, RECENT_GOALS_WEIGHT, avg_hg) + 0.30 * overall_att
        home_def = 0.70 * _blend_season_and_recent(h_ag_vals, RECENT_GOALS_WINDOW, RECENT_GOALS_WEIGHT, avg_ag) + 0.30 * overall_def
        away_att = 0.70 * _blend_season_and_recent(a_for_vals, RECENT_GOALS_WINDOW, RECENT_GOALS_WEIGHT, avg_ag) + 0.30 * overall_att
        away_def = 0.70 * _blend_season_and_recent(a_ag_vals, RECENT_GOALS_WINDOW, RECENT_GOALS_WEIGHT, avg_hg) + 0.30 * overall_def

        # Профиль против тиров соперника (если есть >= 2 матчей, мягко подмешиваем 35%)
        home_vs_tier: Dict[int, Tuple[float, float, int]] = {}
        away_vs_tier: Dict[int, Tuple[float, float, int]] = {}
        for tr in (1, 2, 3):
            ht_recs = [r for r in home_recs if r["opp_tier"] == tr]
            if len(ht_recs) >= 2:
                t_att = _shrunk_ratio([r["perf_for"] for r in ht_recs], avg_hg, prior=3.0)
                t_def = _shrunk_ratio([r["perf_ag"] for r in ht_recs], avg_ag, prior=3.0)
                home_vs_tier[tr] = (round(0.65 * home_att + 0.35 * t_att, 3), round(0.65 * home_def + 0.35 * t_def, 3), len(ht_recs))
            else:
                home_vs_tier[tr] = (round(home_att, 3), round(home_def, 3), len(ht_recs))

            at_recs = [r for r in away_recs if r["opp_tier"] == tr]
            if len(at_recs) >= 2:
                t_att = _shrunk_ratio([r["perf_for"] for r in at_recs], avg_ag, prior=3.0)
                t_def = _shrunk_ratio([r["perf_ag"] for r in at_recs], avg_hg, prior=3.0)
                away_vs_tier[tr] = (round(0.65 * away_att + 0.35 * t_att, 3), round(0.65 * away_def + 0.35 * t_def, 3), len(at_recs))
            else:
                away_vs_tier[tr] = (round(away_att, 3), round(away_def, 3), len(at_recs))

        # Угловые: строго по окну последних 6 матчей
        c_recs = [r for r in recs if r["c_for"] is not None and r["c_ag"] is not None]
        c_recent = c_recs[-RECENT_CORNERS_WINDOW:]
        hc_recent = [r for r in home_recs if r["c_for"] is not None and r["c_ag"] is not None][-RECENT_CORNERS_WINDOW:]
        ac_recent = [r for r in away_recs if r["c_for"] is not None and r["c_ag"] is not None][-RECENT_CORNERS_WINDOW:]

        c_all_for_r = _shrunk_ratio([r["c_for"] for r in c_recent], avg_c_any, prior=2.5)
        c_all_ag_r = _shrunk_ratio([r["c_ag"] for r in c_recent], avg_c_any, prior=2.5)

        h_cf = 0.65 * _shrunk_ratio([r["c_for"] for r in hc_recent], avg_hc, prior=2.5) + 0.35 * c_all_for_r if hc_recent else c_all_for_r
        h_ca = 0.65 * _shrunk_ratio([r["c_ag"] for r in hc_recent], avg_ac, prior=2.5) + 0.35 * c_all_ag_r if hc_recent else c_all_ag_r
        a_cf = 0.65 * _shrunk_ratio([r["c_for"] for r in ac_recent], avg_ac, prior=2.5) + 0.35 * c_all_for_r if ac_recent else c_all_for_r
        a_ca = 0.65 * _shrunk_ratio([r["c_ag"] for r in ac_recent], avg_hc, prior=2.5) + 0.35 * c_all_ag_r if ac_recent else c_all_ag_r

        last5_c = c_recs[-5:]
        c5_for = [int(round(r["c_for"])) for r in last5_c]
        c5_ag = [int(round(r["c_ag"])) for r in last5_c]
        c5_tot = [f + a for f, a in zip(c5_for, c5_ag)]
        flank_idx = round(_mean([r["c_for"] for r in c_recent], avg_c_any) / max(1.0, avg_c_any), 2)

        # Жёлтые карточки: строго по окну последних 6 матчей
        y_recs = [r for r in recs if r["y_for"] is not None and r["y_ag"] is not None]
        y_recent = y_recs[-RECENT_CARDS_WINDOW:]
        avg_y_for = _mean([r["y_for"] for r in y_recent], 0.5 * (avg_hy + avg_ay))
        avg_y_ag = _mean([r["y_ag"] for r in y_recent], 0.5 * (avg_hy + avg_ay))

        # Сводные средние и форма последних 5 игр (только для текста карточки)
        xg_recs = [r for r in recs if r["xg_for"] is not None and r["xg_ag"] is not None]
        last5 = recs[-5:]
        w_cnt = sum(1 for r in last5 if r["gf"] > r["ga"])
        d_cnt = sum(1 for r in last5 if r["gf"] == r["ga"])
        l_cnt = sum(1 for r in last5 if r["gf"] < r["ga"])
        form_note = f"посл. {len(last5)}: {w_cnt}В-{d_cnt}Н-{l_cnt}П" if last5 else ""

        teams[tid] = TeamProfile(
            team_id=tid,
            name=team_names.get(tid, f"Team #{tid}"),
            position=pos_map.get(tid, n_teams),
            tier=tier_map.get(tid, 2),
            total_games=len(recs),
            xg_games=len(xg_recs),
            corners_games=len(c_recs),
            cards_games=len(y_recs),
            home_att_ratio=round(home_att, 3),
            home_def_ratio=round(home_def, 3),
            away_att_ratio=round(away_att, 3),
            away_def_ratio=round(away_def, 3),
            home_vs_tier=home_vs_tier,
            away_vs_tier=away_vs_tier,
            home_corn_for_ratio=round(h_cf, 3),
            home_corn_ag_ratio=round(h_ca, 3),
            away_corn_for_ratio=round(a_cf, 3),
            away_corn_ag_ratio=round(a_ca, 3),
            flank_index=flank_idx,
            corners_last5_for=c5_for,
            corners_last5_against=c5_ag,
            corners_last5_totals=c5_tot,
            corners_last5_avg_total=round(_mean([float(x) for x in c5_tot], 0.0), 1),
            avg_yellow_for=round(avg_y_for, 2),
            avg_yellow_against=round(avg_y_ag, 2),
            avg_yellow_cards=round(avg_y_for, 2),
            xg_for_avg=round(_mean([r["xg_for"] for r in xg_recs[-10:]], 0.0), 2),
            xg_against_avg=round(_mean([r["xg_ag"] for r in xg_recs[-10:]], 0.0), 2),
            goals_for_avg=round(_mean([r["gf"] for r in recs[-10:]], 0.0), 2),
            goals_against_avg=round(_mean([r["ga"] for r in recs[-10:]], 0.0), 2),
            form_note=form_note,
        )

    return LeagueProfile(
        season_id=season_id,
        name=str(meta.get("name") or f"League #{season_id}"),
        class_code=str(meta.get("class_code") or "C"),
        class_weight=float(meta.get("class_weight") or 0.62),
        is_euro_cup=bool(meta.get("is_euro_cup", False)),
        is_low_cup=bool(meta.get("is_low_cup", False)),
        avg_home_goals=round(avg_hg, 3),
        avg_away_goals=round(avg_ag, 3),
        avg_home_corners=round(avg_hc, 2),
        avg_away_corners=round(avg_ac, 2),
        avg_home_yellows=round(avg_hy, 2),
        avg_away_yellows=round(avg_ay, 2),
        disp_corners=disp_c,
        disp_yellows=disp_y,
        has_xg=has_xg,
        has_corners=has_corners,
        has_cards=has_cards,
        teams=teams,
    )

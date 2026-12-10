import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from data_fetcher import FootyStatsFetcher, extract_real_odds, safe_int
from math_engine import (
    calculate_card_markets,
    calculate_corner_markets,
    calculate_goal_markets,
    compute_devigged_market_probs,
    implied_probability,
)
from tactical_profiler import LeagueProfile, TeamProfile, build_league_profile

logger = logging.getLogger(__name__)

MIN_GAMES_STRICT = 7        # Минимум туров для Топ-12 и Конструктора купонов
MIN_GAMES_LEAGUE = 3        # Минимум туров при ручном выборе лиги
MARKET_WARN_DIFF = 0.15     # Флаг ⚠️, если модель выше линии БК на 15%+
PROFILE_CACHE_TTL = 7200    # Кэш профилей лиг на 2 часа

BLOCKED_TEAM_RE = re.compile(
    r"(?:\b(?:II|III|IV|B|C|Reserves?|Youth|U18|U19|U20|U21|U23|Jong)\b|\s2$)",
    re.IGNORECASE,
)


def _clamp(val: float, low: float, high: float) -> float:
    return max(low, min(val, high))


def is_blocked_team_name(name: str) -> bool:
    return bool(name and BLOCKED_TEAM_RE.search(name.strip()))


@dataclass
class MatchAnalysis:
    match_id: int
    season_id: int
    league_name: str
    league_class: str
    is_euro_cup: bool
    is_low_cup: bool
    kickoff_unix: int
    home_id: int
    away_id: int
    home_name: str
    away_name: str
    referee_name: Optional[str]
    country: str = ""
    referee_avg_yellows: Optional[float] = None
    referee_games: int = 0

    # Футбольный контекст
    home_tier: int = 2
    away_tier: int = 2
    home_league_class: str = "C"
    away_league_class: str = "C"
    scenario: str = ""
    home_flank_index: float = 1.0
    away_flank_index: float = 1.0
    home_games: int = 0
    away_games: int = 0
    min_team_games: int = 0
    has_xg: bool = False
    has_corners: bool = False
    has_cards: bool = False
    used_domestic_profiles: bool = False
    is_blocked_team: bool = False
    notes: List[str] = field(default_factory=list)

    # Математический прогноз
    lam_home: float = 0.0
    lam_away: float = 0.0
    exp_corners_home: float = 0.0
    exp_corners_away: float = 0.0
    exp_yellow_home: float = 0.0
    exp_yellow_away: float = 0.0
    avg_yellow_total: float = 0.0
    top_scores: List[Tuple[str, float]] = field(default_factory=list)

    # Сводка для ИИ-аудита
    home_ai_stats: str = ""
    away_ai_stats: str = ""
    corners_last5_summary: str = ""

    # Вероятности модели, реальные кэфы БК и мягкие предупреждения ⚠️
    probs: Dict[str, float] = field(default_factory=dict)
    raw_probs: Dict[str, float] = field(default_factory=dict)
    real_odds: Dict[str, float] = field(default_factory=dict)
    market_probs: Dict[str, float] = field(default_factory=dict)
    market_warnings: Dict[str, bool] = field(default_factory=dict)

    @property
    def is_cup_match(self) -> bool:
        return self.is_euro_cup or self.is_low_cup

    @property
    def eligible_for_top12(self) -> bool:
        """Входной шлюз для Топ-12 и Конструктора купонов."""
        if self.is_low_cup or self.is_blocked_team:
            return False
        if not self.has_xg:
            return False
        if self.min_team_games < MIN_GAMES_STRICT:
            return False
        if not self.real_odds:
            return False
        return True

    def to_compact_ai_brief(self) -> str:
        parts = [
            f"Матч: {self.home_name} — {self.away_name} | Турнир: {self.league_name}",
            f"Модель: Голы {self.lam_home:.2f}:{self.lam_away:.2f} | "
            f"Угл. {self.exp_corners_home + self.exp_corners_away:.1f} ({self.exp_corners_home:.1f}:{self.exp_corners_away:.1f}) | "
            f"ЖК ~{self.avg_yellow_total:.1f}",
        ]
        if self.is_cup_match:
            parts.append(f"Классы лиг: {self.home_league_class} vs {self.away_league_class} ({self.scenario})")
        if self.referee_name:
            ref_extra = (
                f" (ср. {self.referee_avg_yellows:.2f} ЖК за {self.referee_games} игр)"
                if (self.referee_avg_yellows is not None and self.referee_games >= 5)
                else ""
            )
            parts.append(f"Арбитр: {self.referee_name}{ref_extra}")
        if self.home_ai_stats:
            parts.append(self.home_ai_stats)
        if self.away_ai_stats:
            parts.append(self.away_ai_stats)
        if self.corners_last5_summary:
            parts.append(self.corners_last5_summary)
        if self.notes:
            parts.append("Заметки: " + "; ".join(self.notes))
        return "\n".join(parts)


class MatchupAnalyzer:
    def __init__(self, fetcher: FootyStatsFetcher, *, corners_windows: Optional[Dict[int, int]] = None):
        self.fetcher = fetcher
        self.corners_windows = corners_windows or {}
        self._league_profiles: Dict[int, Tuple[float, LeagueProfile]] = {}

    def clear_cache(self) -> None:
        self._league_profiles.clear()

    def get_league_profile(self, season_id: int, fallback_name: str = "") -> LeagueProfile:
        entry = self._league_profiles.get(season_id)
        if entry and (time.time() - entry[0]) <= PROFILE_CACHE_TTL:
            return entry[1]

        meta = self.fetcher.get_league_meta(season_id, fallback_name)
        matches = self.fetcher.get_league_matches(season_id)
        if season_id in self.corners_windows:
            profile = build_league_profile(season_id, matches, meta, corners_window=self.corners_windows[season_id])
        else:
            profile = build_league_profile(season_id, matches, meta)
        self._league_profiles[season_id] = (time.time(), profile)
        return profile

    def _resolve_team_context(
        self,
        team_id: int,
        comp_season_id: int,
        comp_profile: LeagueProfile,
        is_cup: bool,
    ) -> Tuple[Optional[TeamProfile], LeagueProfile, bool]:
        """Для кубков и еврокубков подтягивает базу команды из её домашнего чемпионата."""
        if is_cup:
            dom_sid = self.fetcher.find_domestic_season_for_team(team_id)
            if dom_sid and dom_sid != comp_season_id:
                dom_profile = self.get_league_profile(dom_sid)
                dom_team = dom_profile.teams.get(team_id)
                if dom_team and dom_team.total_games >= MIN_GAMES_LEAGUE:
                    return dom_team, dom_profile, True

        return comp_profile.teams.get(team_id), comp_profile, False

    @staticmethod
    def _determine_scenario(
        h_tier: int,
        a_tier: int,
        h_weight: float,
        a_weight: float,
        is_cup: bool,
    ) -> str:
        if is_cup and abs(h_weight - a_weight) >= 0.12:
            if h_weight > a_weight:
                return "Фаворит vs Автобус (перевес класса лиги дома)"
            return "Автобус vs Фаворит (перевес класса лиги гостей)"

        if h_tier == 1 and a_tier == 1:
            return "Топ vs Топ"
        if h_tier == 1 and a_tier == 3:
            return "Фаворит vs Автобус"
        if h_tier == 3 and a_tier == 1:
            return "Автобус vs Фаворит"
        if h_tier == 3 and a_tier == 3:
            return "Аутсайдер vs Аутсайдер"
        if h_tier == 2 and a_tier == 2:
            return "Середняк vs Середняк"
        return "Сбалансированный матч"

    def analyze_match(self, match: Dict[str, Any], strict: bool = False) -> Optional[MatchAnalysis]:
        match_id = safe_int(match.get("id"))
        season_id = safe_int(match.get("competition_id"))
        home_id = safe_int(match.get("homeID"))
        away_id = safe_int(match.get("awayID"))
        if not match_id or not season_id or not home_id or not away_id:
            return None

        home_name = str(match.get("home_name") or "Home").strip()
        away_name = str(match.get("away_name") or "Away").strip()
        blocked_team = is_blocked_team_name(home_name) or is_blocked_team_name(away_name)

        league_meta = match.get("_league_meta") or self.fetcher.get_league_meta(
            season_id, str(match.get("competition_name") or "")
        )
        is_euro = bool(league_meta.get("is_euro_cup", False))
        is_low_cup = bool(league_meta.get("is_low_cup", False))
        is_cup = is_euro or is_low_cup

        if strict and (is_low_cup or blocked_team):
            return None

        real_odds = extract_real_odds(match)
        if not real_odds:
            return None

        comp_profile = self.get_league_profile(season_id, str(league_meta.get("name") or ""))
        h_prof, h_lg, h_dom = self._resolve_team_context(home_id, season_id, comp_profile, is_cup)
        a_prof, a_lg, a_dom = self._resolve_team_context(away_id, season_id, comp_profile, is_cup)

        if not h_prof or not a_prof:
            return None

        min_games = min(h_prof.total_games, a_prof.total_games)
        if strict and min_games < MIN_GAMES_STRICT:
            return None
        if not strict and min_games < MIN_GAMES_LEAGUE:
            return None

        has_xg = h_lg.has_xg and a_lg.has_xg
        if strict and not has_xg:
            return None

        has_corners = (
            h_lg.has_corners
            and a_lg.has_corners
            and h_prof.corners_games >= 4
            and a_prof.corners_games >= 4
        )
        has_cards = (
            h_lg.has_cards
            and a_lg.has_cards
            and h_prof.cards_games >= 4
            and a_prof.cards_games >= 4
        )

        # Классы лиг учитываются ТОЛЬКО в кубках/еврокубках; внутри чемпионата k_class = 1.0
        same_league = h_lg.season_id == a_lg.season_id
        if same_league or not is_cup:
            target_tier_for_home = a_prof.tier
            target_tier_for_away = h_prof.tier
            k_class = 1.0
            base_hg = comp_profile.avg_home_goals
            base_ag = comp_profile.avg_away_goals
            base_hc = comp_profile.avg_home_corners
            base_ac = comp_profile.avg_away_corners
            disp_c = comp_profile.disp_corners
            disp_y = comp_profile.disp_yellows
        else:
            if a_lg.class_weight - h_lg.class_weight >= 0.10:
                target_tier_for_home, target_tier_for_away = 1, 2
            elif h_lg.class_weight - a_lg.class_weight >= 0.10:
                target_tier_for_home, target_tier_for_away = 2, 1
            else:
                target_tier_for_home, target_tier_for_away = 1, 1

            raw_k = h_lg.class_weight / max(0.45, a_lg.class_weight)
            k_class = _clamp(raw_k ** 0.85, 0.62, 1.60)
            base_hg = 0.5 * (h_lg.avg_home_goals + a_lg.avg_home_goals)
            base_ag = 0.5 * (h_lg.avg_away_goals + a_lg.avg_away_goals)
            base_hc = 0.5 * (h_lg.avg_home_corners + a_lg.avg_home_corners)
            base_ac = 0.5 * (h_lg.avg_away_corners + a_lg.avg_away_corners)
            disp_c = 0.5 * (h_lg.disp_corners + a_lg.disp_corners)
            disp_y = 0.5 * (h_lg.disp_yellows + a_lg.disp_yellows)

        h_att, h_def, _ = h_prof.home_vs_tier.get(
            target_tier_for_home, (h_prof.home_att_ratio, h_prof.home_def_ratio, 0)
        )
        a_att, a_def, _ = a_prof.away_vs_tier.get(
            target_tier_for_away, (a_prof.away_att_ratio, a_prof.away_def_ratio, 0)
        )

        # 1. Голы (Диксон-Коулз)
        lam_home = _clamp(base_hg * h_att * a_def * k_class, 0.20, 3.80)
        lam_away = _clamp(base_ag * a_att * h_def / k_class, 0.20, 3.80)

        # 2. Угловые (Negative Binomial по окну последних 6 игр)
        k_corn = k_class ** 0.45
        exp_hc = _clamp(base_hc * h_prof.home_corn_for_ratio * a_prof.away_corn_ag_ratio * k_corn, 2.0, 9.5)
        exp_ac = _clamp(base_ac * a_prof.away_corn_for_ratio * h_prof.home_corn_ag_ratio / k_corn, 1.8, 9.0)

        # 3. Жёлтые карточки (Negative Binomial по окну последних 6 игр + поправка на судью)
        exp_hy = _clamp(0.55 * h_prof.avg_yellow_for + 0.45 * a_prof.avg_yellow_against, 0.7, 4.5)
        exp_ay = _clamp(0.55 * a_prof.avg_yellow_for + 0.45 * h_prof.avg_yellow_against, 0.7, 4.8)

        league_matches = self.fetcher.get_league_matches(season_id)
        referee_name = self.fetcher.get_match_referee_name(match)
        ref_avg_y, ref_games = self.fetcher.get_referee_season_stats(match, league_matches, max_games=20)
        if ref_avg_y is not None and ref_games >= 5:
            lg_tot_y = max(2.5, comp_profile.avg_home_yellows + comp_profile.avg_away_yellows)
            ref_mult = _clamp(0.55 + 0.45 * (ref_avg_y / lg_tot_y), 0.85, 1.25)
            exp_hy = _clamp(exp_hy * ref_mult, 0.7, 4.8)
            exp_ay = _clamp(exp_ay * ref_mult, 0.7, 5.0)

        probs, top_scores = calculate_goal_markets(lam_home, lam_away)
        if has_corners:
            probs.update(calculate_corner_markets(exp_hc, exp_ac, dispersion=disp_c))
        if has_cards:
            probs.update(calculate_card_markets(exp_hy, exp_ay, dispersion=disp_y))

        fair_market = compute_devigged_market_probs(real_odds)
        market_warnings: Dict[str, bool] = {}
        for m_key, odd in real_odds.items():
            p_model = probs.get(m_key)
            if p_model is None:
                continue
            p_bookie = fair_market.get(m_key, implied_probability(odd))
            market_warnings[m_key] = (p_model - p_bookie) >= MARKET_WARN_DIFF

        notes: List[str] = []
        if h_prof.form_note:
            notes.append(f"{home_name}: {h_prof.form_note}")
        if a_prof.form_note:
            notes.append(f"{away_name}: {a_prof.form_note}")
        if is_euro and not (h_dom and a_dom):
            notes.append("часть данных взята из короткой выборки еврокубка")

        scenario = self._determine_scenario(
            h_prof.tier, a_prof.tier, h_lg.class_weight, a_lg.class_weight, is_cup
        )

        home_ai_stats = (
            f"Хозяева ({home_name}, {h_prof.total_games} игр): "
            f"голы {h_prof.goals_for_avg:.2f}/{h_prof.goals_against_avg:.2f}, "
            f"xG {h_prof.xg_for_avg:.2f}/{h_prof.xg_against_avg:.2f}"
        )
        away_ai_stats = (
            f"Гости ({away_name}, {a_prof.total_games} игр): "
            f"голы {a_prof.goals_for_avg:.2f}/{a_prof.goals_against_avg:.2f}, "
            f"xG {a_prof.xg_for_avg:.2f}/{a_prof.xg_against_avg:.2f}"
        )

        c5_summary = ""
        if has_corners and h_prof.corners_last5_totals and a_prof.corners_last5_totals:
            h_c5 = ", ".join(
                f"{f}-{ag}(Σ{t})"
                for f, ag, t in zip(h_prof.corners_last5_for, h_prof.corners_last5_against, h_prof.corners_last5_totals)
            )
            a_c5 = ", ".join(
                f"{f}-{ag}(Σ{t})"
                for f, ag, t in zip(a_prof.corners_last5_for, a_prof.corners_last5_against, a_prof.corners_last5_totals)
            )
            c5_summary = (
                f"Угловые посл. 5 — {home_name}: [{h_c5}] (ср. {h_prof.corners_last5_avg_total:.1f}); "
                f"{away_name}: [{a_c5}] (ср. {a_prof.corners_last5_avg_total:.1f})"
            )

        return MatchAnalysis(
            match_id=match_id,
            season_id=season_id,
            league_name=str(league_meta.get("name") or comp_profile.name),
            country=str(league_meta.get("country") or ""),
            league_class=str(league_meta.get("class_code") or comp_profile.class_code),
            is_euro_cup=is_euro,
            is_low_cup=is_low_cup,
            kickoff_unix=safe_int(match.get("date_unix"), 0) or 0,
            home_id=home_id,
            away_id=away_id,
            home_name=home_name,
            away_name=away_name,
            referee_name=referee_name,
            referee_avg_yellows=ref_avg_y,
            referee_games=ref_games,
            home_tier=h_prof.tier,
            away_tier=a_prof.tier,
            home_league_class=h_lg.class_code,
            away_league_class=a_lg.class_code,
            scenario=scenario,
            home_flank_index=h_prof.flank_index,
            away_flank_index=a_prof.flank_index,
            home_games=h_prof.total_games,
            away_games=a_prof.total_games,
            min_team_games=min_games,
            has_xg=has_xg,
            has_corners=has_corners,
            has_cards=has_cards,
            used_domestic_profiles=(h_dom and a_dom),
            is_blocked_team=blocked_team,
            notes=notes,
            lam_home=round(lam_home, 2),
            lam_away=round(lam_away, 2),
            exp_corners_home=round(exp_hc, 2),
            exp_corners_away=round(exp_ac, 2),
            exp_yellow_home=round(exp_hy, 2),
            exp_yellow_away=round(exp_ay, 2),
            avg_yellow_total=round(exp_hy + exp_ay, 2),
            top_scores=top_scores,
            home_ai_stats=home_ai_stats,
            away_ai_stats=away_ai_stats,
            corners_last5_summary=c5_summary,
            probs=probs,
            raw_probs=probs,
            real_odds=real_odds,
            market_probs=fair_market,
            market_warnings=market_warnings,
        )

    def analyze_matches_batch(
        self,
        matches: List[Dict[str, Any]],
        strict: bool = False,
    ) -> List[MatchAnalysis]:
        results: List[MatchAnalysis] = []
        for m in matches:
            try:
                res = self.analyze_match(m, strict=strict)
                if res is not None:
                    results.append(res)
            except Exception as exc:
                logger.warning("Пропуск матча %s: %s", m.get("id"), exc)
        return results

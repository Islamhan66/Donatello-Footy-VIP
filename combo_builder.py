import itertools
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Dict, List, Optional, Tuple

from matchup_analyzer import MatchAnalysis

IST_TZ = timezone(timedelta(hours=3))

MIN_REAL_ODD = 1.45
MAX_REAL_ODD = 2.35
MIN_MODEL_PROB = 0.54
COUPON_TARGETS = (2.5, 3.5, 4.5, 6.0)
MAX_COUPON_WAVE_SEC = 7200  # Разброс старта матчей внутри одного купона <= 2 часов

ALLOWED_MARKETS = (
    "home_win",
    "away_win",
    "dc_1x",
    "dc_x2",
    "dc_12",
    "over_15",
    "over_25",
    "over_35",
    "under_25",
    "under_35",
    "btts_yes",
    "btts_no",
    "corners_over_75",
    "corners_over_85",
    "corners_over_95",
    "corners_over_105",
    "corners_over_115",
    "corners_under_75",
    "corners_under_85",
    "corners_under_95",
    "corners_under_105",
    "corners_under_115",
    "yellow_over_35",
    "yellow_over_45",
    "yellow_under_45",
    "yellow_under_55",
)

ALL_SCANNER_MARKETS = (
    "home_win", "draw", "away_win", "dc_1x", "dc_x2", "dc_12",
    "btts_yes", "btts_no",
    *(f"{side}_{line}" for side in ("over", "under") for line in ("05", "15", "25", "35", "45", "55")),
    *(f"corners_{side}_{line}" for side in ("over", "under") for line in ("65", "75", "85", "95", "105", "115", "125")),
    *(f"yellow_{side}_{line}" for side in ("over", "under") for line in ("25", "35", "45", "55", "65")),
)

TIER_LABELS = {1: "Топ", 2: "Середняк", 3: "Дно"}
BOT_SIGNATURE = "\n\n🟣 <i>Donatello Quant • @DonaQuantBot</i>"

CARD_UI: Dict[str, Dict[str, str]] = {
    "ru": {
        "cor_unit": "угл",
        "yc_unit": "ЖК",
        "expected": "📊 <b>Ожидаемо в матче:</b>",
        "total": "Всего:",
        "sec_result": "<b>🏆 Исходы</b>",
        "sec_goals": "<b>⚽ Голы и ОЗ</b>",
        "sec_corners": "<b>🚩 Угловые</b>",
        "sec_cards": "<b>🟨 Карточки</b>",
        "p1": "П1", "px": "Х", "p2": "П2",
        "dc1x": "1Х", "dcx2": "Х2", "dc12": "12",
        "over_pref": "ТБ: ", "under_pref": "ТМ: ", "btts_pref": "ОЗ: ",
        "yes": "Да", "no": "Нет",
        "top2": "<b>⭐ Топ-2 варианта:</b>",
        "warn_lineup": " ⚠️ <i>состав</i>",
        "batch_hdr": "📦 <b>Пачка {b_idx}/{total} · {title}</b>",
        "cpn_empty": (
            "🎫 <b>Конструктор купонов ({target:.1f}+)</b>\n\n"
            "Недостаточно чистых матчей в одной 2-часовой волне для сборки купона {target:.1f}+."
        ),
        "cpn_title": "🎫 <b>Купон дня — цель {target:.1f}+</b>",
        "cpn_stats": "💰 <b>Итоговый кэф:</b> <code>{odd:.2f}</code> | 📈 <b>Шанс модели:</b> <code>{prob:.1f}%</code>",
        "cpn_main": "Осн.:",
        "cpn_alt": "Альт.:",
        "cpn_footer": "\n<i>Все матчи в купоне стартуют в пределах 2 часов — составы выйдут почти одновременно.</i>",
    },
    "en": {
        "cor_unit": "cor",
        "yc_unit": "YC",
        "expected": "📊 <b>Match Expectations:</b>",
        "total": "Total:",
        "sec_result": "<b>🏆 Match Result</b>",
        "sec_goals": "<b>⚽ Goals & BTTS</b>",
        "sec_corners": "<b>🚩 Corners</b>",
        "sec_cards": "<b>🟨 Yellow Cards</b>",
        "p1": "W1", "px": "D", "p2": "W2",
        "dc1x": "1X", "dcx2": "X2", "dc12": "12",
        "over_pref": "Over: ", "under_pref": "Under: ", "btts_pref": "BTTS: ",
        "yes": "Yes", "no": "No",
        "top2": "<b>⭐ Top-2 Picks:</b>",
        "warn_lineup": " ⚠️ <i>lineup</i>",
        "batch_hdr": "📦 <b>Batch {b_idx}/{total} · {title}</b>",
        "cpn_empty": (
            "🎫 <b>Coupon Builder ({target:.1f}+)</b>\n\n"
            "Not enough clean matches within a 2-hour kickoff wave to build a {target:.1f}+ coupon."
        ),
        "cpn_title": "🎫 <b>Daily Coupon — Target {target:.1f}+</b>",
        "cpn_stats": "💰 <b>Total odds:</b> <code>{odd:.2f}</code> | 📈 <b>Model prob:</b> <code>{prob:.1f}%</code>",
        "cpn_main": "Main:",
        "cpn_alt": "Alt:",
        "cpn_footer": "\n<i>All matches in this coupon kick off within 2 hours — lineups drop together.</i>",
    },
    "tr": {
        "cor_unit": "korn",
        "yc_unit": "SK",
        "expected": "📊 <b>Maç Beklentisi:</b>",
        "total": "Toplam:",
        "sec_result": "<b>🏆 Maç Sonucu</b>",
        "sec_goals": "<b>⚽ Goller ve KG</b>",
        "sec_corners": "<b>🚩 Kornerler</b>",
        "sec_cards": "<b>🟨 Sarı Kartlar</b>",
        "p1": "MS1", "px": "X", "p2": "MS2",
        "dc1x": "1X", "dcx2": "X2", "dc12": "12",
        "over_pref": "Üst: ", "under_pref": "Alt: ", "btts_pref": "KG: ",
        "yes": "Var", "no": "Yok",
        "top2": "<b>⭐ En İyi 2 Seçenek:</b>",
        "warn_lineup": " ⚠️ <i>kadro</i>",
        "batch_hdr": "📦 <b>Paket {b_idx}/{total} · {title}</b>",
        "cpn_empty": (
            "🎫 <b>Kupon Oluşturucu ({target:.1f}+)</b>\n\n"
            "2 saatlik zaman diliminde {target:.1f}+ kupon oluşturacak kadar temiz maç bulunamadı."
        ),
        "cpn_title": "🎫 <b>Günün Kuponu — Hedef {target:.1f}+</b>",
        "cpn_stats": "💰 <b>Toplam oran:</b> <code>{odd:.2f}</code> | 📈 <b>Model şansı:</b> <code>{prob:.1f}%</code>",
        "cpn_main": "Ana:",
        "cpn_alt": "Alt.:",
        "cpn_footer": "\n<i>Kuponun tüm maçları 2 saat içinde başlar — kadrolar eş zamanlı açıklanır.</i>",
    },
}


def _norm_lang(lang: str) -> str:
    code = (lang or "ru").strip().lower()
    return code if code in CARD_UI else "ru"


def market_family(market_key: str) -> str:
    if "corners_" in market_key:
        return "corners"
    if "yellow_" in market_key:
        return "yellow"
    if market_key.startswith(("over_", "under_", "btts_")) or "goals_" in market_key:
        return "goals"
    return "result"


def _extended_label(key: str, home: str, away: str, lang: str = "ru") -> str:
    m = re.fullmatch(r"(?:(home|away)_)?(?:(goals|corners|yellow)_)?(over|under)_(\d+5)", key)
    if not m:
        return key
    team, metric, direction, line = m.groups()
    metric = metric or "goals"
    val = f"{int(line) / 10:g}"
    code = _norm_lang(lang)

    if code == "en":
        m_name = {"goals": "Total Goals", "corners": "Total Corners", "yellow": "Yellow Cards"}[metric]
        side = "Under" if direction == "under" else "Over"
        if team:
            t_name = home if team == "home" else away
            return f"{m_name} ({t_name}): {side} {val}"
        return f"{m_name}: {side} {val}"

    if code == "tr":
        m_name = {"goals": "Toplam Gol", "corners": "Toplam Korner", "yellow": "Sarı Kartlar"}[metric]
        side = "Alt" if direction == "under" else "Üst"
        if team:
            t_name = home if team == "home" else away
            return f"{m_name} ({t_name}): {val} {side}"
        return f"{m_name}: {val} {side}"

    m_name = {"goals": "Общие голы", "corners": "Общие угловые", "yellow": "Жёлтые карточки"}[metric]
    side = "ТМ" if direction == "under" else "ТБ"
    if team:
        t_name = home if team == "home" else away
        return f"{m_name} ({t_name}): {side} {val}"
    return f"{m_name}: {side} {val}"


def market_label(market_key: str, home_name: str, away_name: str, lang: str = "ru") -> str:
    code = _norm_lang(lang)

    if code == "en":
        fixed = {
            "home_win": f"Result: {home_name} Win",
            "draw": "Result: Draw (X)",
            "away_win": f"Result: {away_name} Win",
            "dc_1x": f"Double Chance: 1X ({home_name})",
            "dc_x2": f"Double Chance: X2 ({away_name})",
            "dc_12": "Double Chance: 12 (No Draw)",
            "btts_yes": "BTTS: Yes",
            "btts_no": "BTTS: No",
        }
    elif code == "tr":
        fixed = {
            "home_win": f"Maç Sonucu: {home_name} Kazanır",
            "draw": "Maç Sonucu: Beraberlik (X)",
            "away_win": f"Maç Sonucu: {away_name} Kazanır",
            "dc_1x": f"Çifte Şans: 1X ({home_name})",
            "dc_x2": f"Çifte Şans: X2 ({away_name})",
            "dc_12": "Çifte Şans: 12 (Beraberlik Yok)",
            "btts_yes": "Karşılıklı Gol: Var",
            "btts_no": "Karşılıklı Gol: Yok",
        }
    else:
        fixed = {
            "home_win": f"Исход: Победа 1 ({home_name})",
            "draw": "Исход: Ничья (Х)",
            "away_win": f"Исход: Победа 2 ({away_name})",
            "dc_1x": f"Двойной шанс: 1Х ({home_name})",
            "dc_x2": f"Двойной шанс: Х2 ({away_name})",
            "dc_12": "Двойной шанс: 12 (без ничьи)",
            "btts_yes": "Обе забьют: Да",
            "btts_no": "Обе забьют: Нет",
        }

    return fixed.get(market_key, _extended_label(market_key, home_name, away_name, lang=code))


def format_kickoff(unix_ts: int) -> str:
    if not unix_ts:
        return "--:--"
    return datetime.fromtimestamp(unix_ts, tz=IST_TZ).strftime("%H:%M")


@dataclass
class BetPick:
    match_id: int
    season_id: int
    league_name: str
    kickoff_unix: int
    home_name: str
    away_name: str
    market_key: str
    market_text: str
    odd: float
    prob: float
    warning: bool
    analysis: MatchAnalysis


@dataclass
class MatchOptionSet:
    analysis: MatchAnalysis
    options: List[BetPick] = field(default_factory=list)

    @property
    def primary(self) -> Optional[BetPick]:
        return self.options[0] if self.options else None

    @property
    def secondary(self) -> Optional[BetPick]:
        return self.options[1] if len(self.options) > 1 else None

    @property
    def best_prob(self) -> float:
        return self.options[0].prob if self.options else 0.0

    @property
    def best_odd(self) -> float:
        return self.options[0].odd if self.options else 0.0


@dataclass
class CouponLeg:
    match_set: MatchOptionSet
    primary: BetPick
    alternative: Optional[BetPick] = None


@dataclass
class BuiltCoupon:
    target_odds: float
    legs: List[CouponLeg] = field(default_factory=list)
    total_odd: float = 0.0
    combined_prob: float = 0.0

    @property
    def match_ids(self) -> List[int]:
        return [leg.primary.match_id for leg in self.legs]


def _is_corner_market_safe(analysis: MatchAnalysis, market_key: str) -> bool:
    """Фильтр угловых для всех линий (7.5–11.5): режет ТМ на верховых матчах и слабые ТБ."""
    if not market_key.startswith("corners_"):
        return True
    if not analysis.has_corners:
        return False

    m = re.fullmatch(r"corners_(over|under)_(\d+5)", market_key)
    if not m:
        return True
    direction, raw_line = m.groups()
    line = int(raw_line) / 10.0
    exp_total = (analysis.exp_corners_home or 0.0) + (analysis.exp_corners_away or 0.0)

    summary = getattr(analysis, "corners_last5_summary", "") or ""
    last5_avgs = [
        float(x)
        for x in re.findall(r"\b(\d+\.\d+)\b", summary)
        if 4.0 <= float(x) <= 20.0
    ]

    if direction == "under":
        if exp_total > (line - 0.8):
            return False
        if any(v >= (line - 0.5) for v in last5_avgs):
            return False
    else:
        if exp_total < (line + 0.3):
            return False

    return True


def pick_match_options(
    analysis: MatchAnalysis,
    max_options: int = 2,
    min_odd: float = MIN_REAL_ODD,
    max_odd: float = MAX_REAL_ODD,
    min_prob: float = MIN_MODEL_PROB,
) -> List[BetPick]:
    candidates: List[Tuple[float, float, str]] = []
    for m_key in ALLOWED_MARKETS:
        odd = analysis.real_odds.get(m_key)
        prob = analysis.probs.get(m_key)
        if odd is None or prob is None:
            continue
        if odd < min_odd or odd > max_odd:
            continue
        if prob < min_prob:
            continue
        if not _is_corner_market_safe(analysis, m_key):
            continue
        candidates.append((prob, odd, m_key))

    if not candidates:
        return []

    # Чистые варианты идут выше вариантов с флагом ⚠️
    candidates.sort(
        key=lambda x: (x[0] - (0.08 if analysis.market_warnings.get(x[2]) else 0.0), x[1]),
        reverse=True,
    )

    selected: List[BetPick] = []
    used_families = set()
    for prob, odd, m_key in candidates:
        fam = market_family(m_key)
        if fam in used_families:
            continue
        used_families.add(fam)
        selected.append(
            BetPick(
                match_id=analysis.match_id,
                season_id=analysis.season_id,
                league_name=analysis.league_name,
                kickoff_unix=analysis.kickoff_unix,
                home_name=analysis.home_name,
                away_name=analysis.away_name,
                market_key=m_key,
                market_text=market_label(m_key, analysis.home_name, analysis.away_name, lang="ru"),
                odd=odd,
                prob=prob,
                warning=bool(analysis.market_warnings.get(m_key, False)),
                analysis=analysis,
            )
        )
        if len(selected) >= max_options:
            break

    return selected


def select_top12_options(
    analyses: List[MatchAnalysis],
    limit: int = 12,
    strict_only: bool = True,
) -> List[MatchOptionSet]:
    sets: List[MatchOptionSet] = []
    seen = set()

    for a in analyses:
        if a.match_id in seen:
            continue
        if strict_only and not a.eligible_for_top12:
            continue
        opts = pick_match_options(a, max_options=2)
        if opts:
            sets.append(MatchOptionSet(analysis=a, options=opts))
            seen.add(a.match_id)

    sets.sort(key=lambda s: (s.best_prob, s.best_odd), reverse=True)
    return sets[:limit]


def build_target_coupons(
    option_sets: List[MatchOptionSet],
    targets: Tuple[float, ...] = COUPON_TARGETS,
) -> Dict[float, Optional[BuiltCoupon]]:
    """Собирает купоны строго внутри одной временной волны (разброс старта <= 2 часов)."""
    pool = option_sets[:16]
    result: Dict[float, Optional[BuiltCoupon]] = {t: None for t in targets}
    if len(pool) < 2:
        return result

    used_match_counts: Dict[int, int] = {}
    used_pick_keys: set = set()

    for target in targets:
        max_cap = target * 1.95 if target <= 4.5 else target * 2.20
        sizes = (2, 3)

        best_coupon: Optional[BuiltCoupon] = None
        best_score = -1e9

        for size in sizes:
            if len(pool) < size:
                continue
            for comb in itertools.combinations(pool, size):
                kickoffs = [ms.analysis.kickoff_unix for ms in comb if ms.analysis.kickoff_unix]
                if len(kickoffs) >= 2 and (max(kickoffs) - min(kickoffs)) > MAX_COUPON_WAVE_SEC:
                    continue

                legs: List[CouponLeg] = []
                tot_odd = 1.0
                tot_prob = 1.0
                reuse_penalty = 0.0
                families = set()

                for ms in comb:
                    p1 = ms.options[0]
                    p2 = ms.options[1] if len(ms.options) > 1 else None

                    if p2 and (p1.match_id, p1.market_key) in used_pick_keys and (p2.match_id, p2.market_key) not in used_pick_keys:
                        chosen, alt = p2, p1
                    else:
                        chosen, alt = p1, p2

                    tot_odd *= chosen.odd
                    tot_prob *= chosen.prob
                    families.add(market_family(chosen.market_key))
                    reuse_penalty += 0.22 * used_match_counts.get(chosen.match_id, 0)
                    if (chosen.match_id, chosen.market_key) in used_pick_keys:
                        reuse_penalty += 0.15
                    legs.append(CouponLeg(match_set=ms, primary=chosen, alternative=alt))

                if tot_odd < target or tot_odd > max_cap:
                    continue

                score = tot_prob + 0.03 * len(families) - reuse_penalty
                if score > best_score:
                    best_score = score
                    best_coupon = BuiltCoupon(
                        target_odds=target,
                        legs=legs,
                        total_odd=round(tot_odd, 2),
                        combined_prob=round(tot_prob, 4),
                    )

        result[target] = best_coupon
        if best_coupon:
            for leg in best_coupon.legs:
                mid = leg.primary.match_id
                used_match_counts[mid] = used_match_counts.get(mid, 0) + 1
                used_pick_keys.add((mid, leg.primary.market_key))

    return result


# ===================== КОМПАКТНЫЕ КАРТОЧКИ ДЛЯ КЛИЕНТА =====================

def _pct(analysis: MatchAnalysis, key: str) -> Optional[str]:
    prob = analysis.probs.get(key)
    if prob is None:
        return None
    return f"{round(prob * 100)}%"


def _fmt_inline_group(
    analysis: MatchAnalysis,
    items: List[Tuple[str, str]],
    prefix: str = "",
    brackets: bool = False,
) -> Optional[str]:
    parts: List[str] = []
    for key, lbl in items:
        p_str = _pct(analysis, key)
        if not p_str:
            continue
        if brackets:
            parts.append(f"{lbl} (<b>{p_str}</b>)")
        else:
            parts.append(f"{lbl} <b>{p_str}</b>")
    if not parts:
        return None
    joined = " · ".join(parts)
    return f"{prefix}{joined}" if prefix else joined


def format_match_card(
    idx: int,
    analysis: MatchAnalysis,
    options: Optional[List[BetPick]] = None,
    lang: str = "ru",
) -> str:
    """Компактная карточка матча на выбранном языке (RU / EN / TR)."""
    code = _norm_lang(lang)
    ui = CARD_UI[code]
    t_str = format_kickoff(analysis.kickoff_unix)
    prefix = f"{idx}. " if idx > 0 else ""

    lines = [
        f"<b>{prefix}⏰ {t_str} · {escape(analysis.home_name)} — {escape(analysis.away_name)}</b>",
    ]
    if analysis.is_cup_match:
        lines.append(
            f"🏆 <i>{escape(analysis.league_name)}</i> ({analysis.home_league_class} vs {analysis.away_league_class})"
        )
    else:
        lines.append(f"🏆 <i>{escape(analysis.league_name)}</i>")

    h_parts = [f"⚽ <b>{analysis.lam_home:.2f}</b>"]
    a_parts = [f"⚽ <b>{analysis.lam_away:.2f}</b>"]
    t_parts = [f"⚽ <b>{analysis.lam_home + analysis.lam_away:.1f}</b>"]

    if analysis.has_corners:
        h_parts.append(f"🚩 <b>{analysis.exp_corners_home:.1f}</b> {ui['cor_unit']}")
        a_parts.append(f"🚩 <b>{analysis.exp_corners_away:.1f}</b> {ui['cor_unit']}")
        t_parts.append(f"🚩 <b>{analysis.exp_corners_home + analysis.exp_corners_away:.1f}</b> {ui['cor_unit']}")

    if analysis.has_cards:
        h_parts.append(f"🟨 <b>{analysis.exp_yellow_home:.1f}</b> {ui['yc_unit']}")
        a_parts.append(f"🟨 <b>{analysis.exp_yellow_away:.1f}</b> {ui['yc_unit']}")
        t_parts.append(f"🟨 <b>{analysis.avg_yellow_total:.1f}</b> {ui['yc_unit']}")

    lines.append("\n" + ui["expected"])
    lines.append(f"• {escape(analysis.home_name)}: " + " · ".join(h_parts))
    lines.append(f"• {escape(analysis.away_name)}: " + " · ".join(a_parts))
    lines.append(f"• <i>{ui['total']}</i> " + " · ".join(t_parts))

    res_1x2 = _fmt_inline_group(
        analysis,
        [("home_win", ui["p1"]), ("draw", ui["px"]), ("away_win", ui["p2"])],
    )
    res_dc = _fmt_inline_group(
        analysis,
        [("dc_1x", ui["dc1x"]), ("dc_x2", ui["dcx2"]), ("dc_12", ui["dc12"])],
    )
    if res_1x2 or res_dc:
        lines.append("\n" + ui["sec_result"])
        if res_1x2:
            lines.append(res_1x2)
        if res_dc:
            lines.append(res_dc)

    g_over = _fmt_inline_group(
        analysis,
        [("over_15", "1.5"), ("over_25", "2.5"), ("over_35", "3.5")],
        prefix=ui["over_pref"],
        brackets=True,
    )
    g_under = _fmt_inline_group(
        analysis,
        [("under_25", "2.5"), ("under_35", "3.5")],
        prefix=ui["under_pref"],
        brackets=True,
    )
    g_btts = _fmt_inline_group(
        analysis,
        [("btts_yes", ui["yes"]), ("btts_no", ui["no"])],
        prefix=ui["btts_pref"],
    )
    if g_over or g_under or g_btts:
        lines.append("\n" + ui["sec_goals"])
        if g_over:
            lines.append(g_over)
        if g_under:
            lines.append(g_under)
        if g_btts:
            lines.append(g_btts)

    c_over = _fmt_inline_group(
        analysis,
        [
            ("corners_over_75", "7.5"),
            ("corners_over_85", "8.5"),
            ("corners_over_95", "9.5"),
            ("corners_over_105", "10.5"),
            ("corners_over_115", "11.5"),
        ],
        prefix=ui["over_pref"],
        brackets=True,
    )
    c_under = _fmt_inline_group(
        analysis,
        [
            ("corners_under_75", "7.5"),
            ("corners_under_85", "8.5"),
            ("corners_under_95", "9.5"),
            ("corners_under_105", "10.5"),
            ("corners_under_115", "11.5"),
        ],
        prefix=ui["under_pref"],
        brackets=True,
    )
    if c_over or c_under:
        lines.append("\n" + ui["sec_corners"])
        if c_over:
            lines.append(c_over)
        if c_under:
            lines.append(c_under)

    y_over = _fmt_inline_group(
        analysis,
        [("yellow_over_35", "3.5"), ("yellow_over_45", "4.5")],
        prefix=ui["over_pref"],
        brackets=True,
    )
    y_under = _fmt_inline_group(
        analysis,
        [("yellow_under_45", "4.5"), ("yellow_under_55", "5.5")],
        prefix=ui["under_pref"],
        brackets=True,
    )
    if y_over or y_under:
        lines.append("\n" + ui["sec_cards"])
        if y_over:
            lines.append(y_over)
        if y_under:
            lines.append(y_under)

    if options:
        lines.append("\n" + ui["top2"])
        for o_idx, opt in enumerate(options[:2], start=1):
            m_lbl = market_label(opt.market_key, opt.home_name, opt.away_name, lang=code)
            warn = ui["warn_lineup"] if opt.warning else ""
            lines.append(f"{o_idx}. {escape(m_lbl)} — <b>{round(opt.prob * 100)}%</b>{warn}")

    return "\n".join(lines)


def format_option_batches(
    option_sets: List[MatchOptionSet],
    title: str,
    batch_size: int = 3,
    lang: str = "ru",
) -> List[Tuple[str, List[MatchOptionSet]]]:
    if not option_sets:
        return []

    code = _norm_lang(lang)
    ui = CARD_UI[code]
    batches: List[Tuple[str, List[MatchOptionSet]]] = []
    total = len(option_sets)

    if total == 4 and batch_size == 3:
        chunks = [option_sets[:2], option_sets[2:]]
    else:
        chunks = [option_sets[i : i + batch_size] for i in range(0, total, batch_size)]

    global_idx = 1
    for b_idx, chunk in enumerate(chunks, start=1):
        header = ui["batch_hdr"].format(b_idx=b_idx, total=len(chunks), title=escape(title))
        cards = []
        for ms in chunk:
            cards.append(format_match_card(global_idx, ms.analysis, ms.options, lang=code))
            global_idx += 1
        body = "\n\n────────────\n\n".join(cards)
        batches.append((f"{header}\n\n{body}", chunk))

    return batches


def format_coupon_message(
    coupon: Optional[BuiltCoupon],
    target_odds: float,
    lang: str = "ru",
) -> str:
    code = _norm_lang(lang)
    ui = CARD_UI[code]

    if not coupon or not coupon.legs:
        return ui["cpn_empty"].format(target=target_odds) + BOT_SIGNATURE

    lines = [
        ui["cpn_title"].format(target=target_odds),
        "━━━━━━━━━━━━━━━━━━",
        ui["cpn_stats"].format(odd=coupon.total_odd, prob=coupon.combined_prob * 100),
    ]

    for idx, leg in enumerate(coupon.legs, start=1):
        p = leg.primary
        hhmm = format_kickoff(p.kickoff_unix)
        p_lbl = market_label(p.market_key, p.home_name, p.away_name, lang=code)
        warn = ui["warn_lineup"] if p.warning else ""
        lines.append(
            f"\n<b>{idx}. [{hhmm}] {escape(p.home_name)} vs {escape(p.away_name)}</b>\n"
            f"   🏆 <i>{escape(p.league_name)}</i>\n"
            f"   ✅ <b>{ui['cpn_main']}</b> {escape(p_lbl)} — <b>{p.odd:.2f}</b> ({round(p.prob * 100)}%){warn}"
        )
        if leg.alternative:
            a = leg.alternative
            a_lbl = market_label(a.market_key, a.home_name, a.away_name, lang=code)
            a_warn = " ⚠️" if a.warning else ""
            lines.append(
                f"   🔄 <b>{ui['cpn_alt']}</b> {escape(a_lbl)} — <b>{a.odd:.2f}</b> ({round(a.prob * 100)}%){a_warn}"
            )

    lines.append(ui["cpn_footer"] + BOT_SIGNATURE)
    return "\n".join(lines)


# ===================== ПОЛНАЯ ПОДРОБНАЯ ПАЧКА СТРОГО ДЛЯ ИИ =====================

def format_ai_batch_prompt(option_sets: List[MatchOptionSet], title: str) -> str:
    """Полная пачка со всеми кэфами, угловыми 7.5–11.5, ЖК, судьёй и ⚠️ — только для Gemini."""
    blocks: List[str] = [f"Данные для аудита ({title})\n"]

    for idx, ms in enumerate(option_sets, start=1):
        a = ms.analysis
        t_str = format_kickoff(a.kickoff_unix)
        h_tier = TIER_LABELS.get(a.home_tier, "?")
        a_tier = TIER_LABELS.get(a.away_tier, "?")
        scores_str = ", ".join(f"{sc} ({p * 100:.1f}%)" for sc, p in a.top_scores)

        lines = [
            f"#{idx} {a.home_name} vs {a.away_name} ({t_str})",
            f"Турнир: {a.league_name} | Классы: {a.home_league_class} vs {a.away_league_class}",
            f"Профиль: {h_tier} vs {a_tier} — {a.scenario}",
            f"Модель: Голы {a.lam_home:.2f}:{a.lam_away:.2f} | "
            f"Угл. {a.exp_corners_home + a.exp_corners_away:.1f} ({a.exp_corners_home:.1f}:{a.exp_corners_away:.1f}) | "
            f"ЖК ~{a.avg_yellow_total:.1f} ({a.exp_yellow_home:.1f}:{a.exp_yellow_away:.1f}) | "
            f"Фланги {a.home_flank_index:.2f}:{a.away_flank_index:.2f}",
        ]
        if scores_str:
            lines.append(f"Топ-3 счёта: {scores_str}")
        if a.referee_name:
            lines.append(f"Судья: {a.referee_name} (ср. {a.referee_avg_yellows or '?'} ЖК / {a.referee_games} игр)")
        if a.notes:
            lines.append("Заметки: " + "; ".join(a.notes))
        if a.corners_last5_summary:
            lines.append(a.corners_last5_summary)

        sections = [
            ("Исходы / ДШ", [
                ("home_win", "П1"), ("draw", "Х"), ("away_win", "П2"),
                ("dc_1x", "1Х"), ("dc_x2", "Х2"), ("dc_12", "12"),
            ]),
            ("Голы и ОЗ", [
                ("over_15", "ТБ 1.5"), ("over_25", "ТБ 2.5"), ("under_25", "ТМ 2.5"),
                ("under_35", "ТМ 3.5"), ("btts_yes", "ОЗ Да"), ("btts_no", "ОЗ Нет"),
            ]),
            ("Угловые", [
                ("corners_over_75", "ТБ 7.5"), ("corners_over_85", "ТБ 8.5"),
                ("corners_over_95", "ТБ 9.5"), ("corners_over_105", "ТБ 10.5"),
                ("corners_over_115", "ТБ 11.5"),
                ("corners_under_75", "ТМ 7.5"), ("corners_under_85", "ТМ 8.5"),
                ("corners_under_95", "ТМ 9.5"), ("corners_under_105", "ТМ 10.5"),
                ("corners_under_115", "ТМ 11.5"),
            ]),
            ("Жёлтые карточки", [
                ("yellow_over_35", "ТБ 3.5"), ("yellow_over_45", "ТБ 4.5"),
                ("yellow_under_45", "ТМ 4.5"), ("yellow_under_55", "ТМ 5.5"),
            ]),
        ]

        for sec_name, items in sections:
            rows = []
            for k, lbl in items:
                p = a.probs.get(k)
                o = a.real_odds.get(k)
                if p is None:
                    continue
                if o is None and sec_name not in ("Угловые", "Жёлтые карточки"):
                    continue
                odd_txt = f"кэф {o:.2f}" if o is not None else "кэф н/д"
                w = " ⚠️" if a.market_warnings.get(k) else ""
                rows.append(f"- {lbl}: {p * 100:.1f}% ({odd_txt}){w}")
            if rows:
                lines.append(f"\n{sec_name}:")
                lines.extend(rows)

        if ms.options:
            lines.append("\nПредложенные варианты (1.45+):")
            for o_idx, opt in enumerate(ms.options[:2], start=1):
                w = " ⚠️ проверь состав" if opt.warning else ""
                lines.append(f"{o_idx}. {opt.market_text} ({opt.odd:.2f} | {opt.prob * 100:.1f}%){w}")

        blocks.append("\n".join(lines))

    return "\n\n━━━━━━━━━━━━\n\n".join(blocks)
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests


logger = logging.getLogger(__name__)

BASE_URL = "https://api.football-data-api.com"
IST_TZ = timezone(timedelta(hours=3))

# Веса классов лиг (для выравнивания силы команд в еврокубках)
LEAGUE_CLASS_RULES: List[Tuple[str, float, List[str]]] = [
    ("S", 1.00, [
        "england premier league", "spain la liga", "italy serie a", "germany bundesliga",
    ]),
    ("A", 0.88, [
        "france ligue 1", "portugal liga nos", "portugal primeira liga",
        "netherlands eredivisie", "belgium pro league", "brazil serie a",
    ]),
    ("B", 0.78, [
        "turkey süper lig", "turkey super lig", "england championship",
        "italy serie b", "germany 2. bundesliga", "spain segunda",
        "czech republic first league", "greece super league", "scotland premiership",
        "austria bundesliga", "switzerland super league", "denmark superliga",
        "poland ekstraklasa", "ukraine premier league", "croatia prvaliga",
        "croatia hnl", "norway eliteserien", "sweden allsvenskan",
        "japan j1 league", "south korea k league 1", "usa mls",
        "argentina primera", "mexico liga mx", "saudi arabia pro league",
    ]),
]

EURO_CUP_KEYWORDS = [
    "champions league", "europa league", "conference league",
    "copa libertadores", "copa sudamericana", "afc champions",
    "club world cup", "uefa super cup",
]

DOMESTIC_CUP_KEYWORDS = [
    "cup", "copa", "pokal", "coppa", "coupe", "kupa", "beker", "taça", "taca",
    "trophy", "shield", "supercopa", "super cup", "friendly", "friendlies",
]


def safe_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    if val is None or isinstance(val, bool) or val == "":
        return default
    try:
        f = float(val)
        return f if f >= 0 else default
    except (ValueError, TypeError):
        return default


def safe_int(val: Any, default: Optional[int] = None) -> Optional[int]:
    if val is None or isinstance(val, bool) or val == "":
        return default
    try:
        i = int(float(val))
        return i if i >= 0 else default
    except (ValueError, TypeError):
        return default


def safe_odd(val: Any) -> Optional[float]:
    """Возвращает только реальный кэф БК (> 1.01). Нули и мусор отсекаются."""
    f = safe_float(val)
    if f is not None and f > 1.01:
        return round(f, 2)
    return None


def classify_league(league_name: str) -> Tuple[str, float]:
    """Возвращает (класс S/A/B/C, числовой вес лиги)."""
    low = (league_name or "").lower()
    for code, weight, keywords in LEAGUE_CLASS_RULES:
        if any(k in low for k in keywords):
            return code, weight
    return "C", 0.62


def is_euro_cup(league_name: str) -> bool:
    low = (league_name or "").lower()
    return any(k in low for k in EURO_CUP_KEYWORDS)


def is_low_priority_cup(league_name: str) -> bool:
    """Товарищеские, молодёжные, женские и локальные кубки для отсева из конструктора чека."""
    low = (league_name or "").lower()
    bad_markers = ["u19", "u20", "u21", "u23", "youth", "women", "fem", "reserve", "friendly", "friendlies"]
    if any(b in low for b in bad_markers):
        return True
    if not is_euro_cup(low) and any(c in low for c in DOMESTIC_CUP_KEYWORDS):
        return True
    return False


def extract_real_odds(match: Dict[str, Any]) -> Dict[str, float]:
    """Вытаскивает строго реальные кэфы из FootyStats API без выдуманных кэфов."""
    raw_map = {
        "home_win": match.get("odds_ft_1"),
        "draw": match.get("odds_ft_x"),
        "away_win": match.get("odds_ft_2"),
        "dc_1x": match.get("odds_doublechance_1x"),
        "dc_x2": match.get("odds_doublechance_x2"),
        "dc_12": match.get("odds_doublechance_12"),
        "over_05": match.get("odds_ft_over05"),
        "over_15": match.get("odds_ft_over15"),
        "over_25": match.get("odds_ft_over25"),
        "over_35": match.get("odds_ft_over35"),
        "over_45": match.get("odds_ft_over45"),
        "under_15": match.get("odds_ft_under15"),
        "under_25": match.get("odds_ft_under25"),
        "under_35": match.get("odds_ft_under35"),
        "under_45": match.get("odds_ft_under45"),
        "btts_yes": match.get("odds_btts_yes"),
        "btts_no": match.get("odds_btts_no"),
        "corners_over_75": match.get("odds_corners_over_75"),
        "corners_over_85": match.get("odds_corners_over_85"),
        "corners_over_95": match.get("odds_corners_over_95"),
        "corners_over_105": match.get("odds_corners_over_105"),
        "corners_under_85": match.get("odds_corners_under_85"),
        "corners_under_95": match.get("odds_corners_under_95"),
        "corners_under_105": match.get("odds_corners_under_105"),
        "yellow_over_25": match.get("odds_cards_over_25") or match.get("odds_yellow_over_25"),
        "yellow_over_35": match.get("odds_cards_over_35") or match.get("odds_yellow_over_35"),
        "yellow_over_45": match.get("odds_cards_over_45") or match.get("odds_yellow_over_45"),
        "yellow_over_55": match.get("odds_cards_over_55") or match.get("odds_yellow_over_55"),
        "yellow_under_35": match.get("odds_cards_under_35") or match.get("odds_yellow_under_35"),
        "yellow_under_45": match.get("odds_cards_under_45") or match.get("odds_yellow_under_45"),
        "yellow_under_55": match.get("odds_cards_under_55") or match.get("odds_yellow_under_55"),
    }       
    odds: Dict[str, float] = {}
    for k, v in raw_map.items():
        ov = safe_odd(v)
        if ov is not None:
            odds[k] = ov
    return odds


class FootyStatsFetcher:
    def __init__(self, api_key: Optional[str] = None, cache_ttl: int = 7200):
        self.api_key = api_key or os.getenv("FOOTYSTATS_API_KEY", "").strip()
        if not self.api_key:
            raise ValueError("Не задан FOOTYSTATS_API_KEY в переменных окружения")
        self.cache_ttl = cache_ttl
        self._local = threading.local()
        self._lock = threading.RLock()

        self._cache: Dict[str, Tuple[float, Any]] = {}
        self._season_meta: Dict[int, Dict[str, Any]] = {}
        self._team_domestic_map: Dict[int, int] = {}
        self._domestic_index_built_at: float = 0.0

    def _get_session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({"User-Agent": "DonatelloQuant/4.0"})
            self._local.session = sess
        return sess

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()
            self._season_meta.clear()
            self._team_domestic_map.clear()
            self._domestic_index_built_at = 0.0

    def _get_cached(self, key: str) -> Optional[Any]:
        with self._lock:
            entry = self._cache.get(key)
            if not entry:
                return None
            ts, data = entry
            if time.time() - ts > self.cache_ttl:
                self._cache.pop(key, None)
                return None
            return data

    def _set_cached(self, key: str, data: Any) -> None:
        with self._lock:
            self._cache[key] = (time.time(), data)

    def _request(self, endpoint: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        req_params = {"key": self.api_key}
        if params:
            req_params.update(params)
        url = f"{BASE_URL}/{endpoint}"
        try:
            resp = self._get_session().get(url, params=req_params, timeout=25)
            resp.raise_for_status()
            payload = resp.json()
            if not payload.get("success", True):
                logger.warning("FootyStats API rejected %s", endpoint)
            return payload
        except Exception as exc:
            logger.error("Ошибка запроса FootyStats (%s): %s", endpoint, type(exc).__name__)
            return {"success": False, "data": []}

    def get_chosen_leagues(self) -> Dict[int, Dict[str, Any]]:
        """Загружает выбранные лиги аккаунта и строит словарь season_id -> метаданные."""
        if self._season_meta and self._get_cached("league_list_loaded"):
            return self._season_meta

        payload = self._request("league-list", {"chosen_leagues_only": "true"})
        leagues = payload.get("data", []) or []
        meta: Dict[int, Dict[str, Any]] = {}

        for lg in leagues:
            name = lg.get("name", "Unknown League")
            country = lg.get("country", "")
            full_name = f"{country} {name}".strip() if country and country.lower() not in name.lower() else name
            cls_code, cls_weight = classify_league(full_name)
            euro = is_euro_cup(full_name)
            low_cup = is_low_priority_cup(full_name)

            seasons = lg.get("season", []) or []
            for idx, s in enumerate(seasons):
                sid = safe_int(s.get("id"))
                if sid is None:
                    continue
                meta[sid] = {
                    "season_id": sid,
                    "name": full_name,
                    "short_name": name,
                    "country": country,
                    "year": s.get("year"),
                    "is_latest": idx == len(seasons) - 1,
                    "class_code": cls_code,
                    "class_weight": cls_weight,
                    "is_euro_cup": euro,
                    "is_low_cup": low_cup,
                }

        with self._lock:
            self._season_meta = meta
        self._set_cached("league_list_loaded", True)
        return meta

    def get_league_meta(self, season_id: int, fallback_name: str = "") -> Dict[str, Any]:
        meta_map = self.get_chosen_leagues()
        if season_id in meta_map:
            return meta_map[season_id]
        cls_code, cls_weight = classify_league(fallback_name)
        return {
            "season_id": season_id,
            "name": fallback_name or f"League #{season_id}",
            "short_name": fallback_name or f"League #{season_id}",
            "country": "",
            "year": None,
            "is_latest": True,
            "class_code": cls_code,
            "class_weight": cls_weight,
            "is_euro_cup": is_euro_cup(fallback_name),
            "is_low_cup": is_low_priority_cup(fallback_name),
        }

    def get_matches_by_date(
        self, date_str: Optional[str] = None, only_upcoming: bool = False, *, refresh: bool = False
    ) -> List[Dict[str, Any]]:
        """Загружает матчи на конкретную дату (YYYY-MM-DD, по умолчанию сегодня IST)."""
        if not date_str:
            date_str = datetime.now(IST_TZ).strftime("%Y-%m-%d")

        cache_key = f"date_matches:{date_str}"
        cached = None if refresh else self._get_cached(cache_key)
        if cached is None:
            all_matches: List[Dict[str, Any]] = []
            page = 1
            while page <= 5:
                payload = self._request("todays-matches", {"date": date_str, "page": page})
                if payload.get("success") is False:
                    raise RuntimeError("FootyStats match list unavailable")
                batch = payload.get("data", []) or []
                all_matches.extend(batch)
                pager = payload.get("pager", {}) or {}
                max_page = safe_int(pager.get("max_page"), 1) or 1
                if page >= max_page or not batch:
                    break
                page += 1
            self._set_cached(cache_key, all_matches)
            cached = all_matches

        league_map = self.get_chosen_leagues()
        now_ts = int(time.time())
        result: List[Dict[str, Any]] = []

        for m in cached:
            if only_upcoming:
                status = (m.get("status") or "").lower()
                if status in ("complete", "finished", "ft", "canceled", "postponed"):
                    continue
                kickoff = safe_int(m.get("date_unix"), 0) or 0
                if kickoff and kickoff < now_ts - 300:
                    continue

            sid = safe_int(m.get("competition_id"))
            if sid and sid in league_map:
                m["_league_meta"] = league_map[sid]
            else:
                m["_league_meta"] = self.get_league_meta(sid or 0, m.get("competition_name", ""))
            result.append(m)

        return result

    def get_todays_matches(self, only_upcoming: bool = True) -> List[Dict[str, Any]]:
        today_str = datetime.now(IST_TZ).strftime("%Y-%m-%d")
        return self.get_matches_by_date(today_str, only_upcoming=only_upcoming)

    def get_yesterdays_matches(self) -> List[Dict[str, Any]]:
        yest_str = (datetime.now(IST_TZ) - timedelta(days=1)).strftime("%Y-%m-%d")
        return self.get_matches_by_date(yest_str, only_upcoming=False)

    def get_league_matches(self, season_id: int) -> List[Dict[str, Any]]:
        """Все матчи выбранного сезона (кэшируются на 2 часа)."""
        cache_key = f"league_matches:{season_id}"
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        payload = self._request("league-matches", {"season_id": season_id})
        matches = payload.get("data", []) or []
        self._set_cached(cache_key, matches)
        return matches

    def get_league_teams(self, season_id: int) -> List[Dict[str, Any]]:
        """Список команд сезона (нужен для быстрого маппинга домашних лиг в еврокубках)."""
        cache_key = f"league_teams:{season_id}"
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        payload = self._request("league-teams", {"season_id": season_id})
        teams = payload.get("data", []) or []
        self._set_cached(cache_key, teams)
        return teams

    def find_domestic_season_for_team(self, team_id: int) -> Optional[int]:
        """Для еврокубков находит домашний чемпионат команды среди активных лиг аккаунта."""
        if not team_id:
            return None

        with self._lock:
            need_rebuild = (time.time() - self._domestic_index_built_at > 43200) or not self._team_domestic_map

        if need_rebuild:
            meta_map = self.get_chosen_leagues()
            domestic_seasons = [
                sid for sid, info in meta_map.items()
                if info.get("is_latest") and not info.get("is_euro_cup") and not info.get("is_low_cup")
            ]
            new_map: Dict[int, int] = {}
            for sid in domestic_seasons:
                teams = self.get_league_teams(sid)
                for t in teams:
                    tid = safe_int(t.get("id"))
                    if tid:
                        new_map[tid] = sid
            with self._lock:
                self._team_domestic_map = new_map
                self._domestic_index_built_at = time.time()

        return self._team_domestic_map.get(team_id)

    def get_match_referee_name(self, match: Dict[str, Any]) -> Optional[str]:
        ref_id = safe_int(match.get("refereeID"))
        if not ref_id:
            return None
        ref_name = match.get("referee_name") or match.get("referee")
        if ref_name and str(ref_name).strip():
            return str(ref_name).strip()
        return f"ID {ref_id}"

    def get_referee_season_stats(
        self,
        match: Dict[str, Any],
        league_matches: List[Dict[str, Any]],
        max_games: int = 20,
    ) -> Tuple[Optional[float], int]:
        """
        Считает средние жёлтые карточки назначенного арбитра по уже загруженным матчам сезона
        без дополнительных запросов к API. Возвращает (avg_yellows, games_count).
        """
        ref_id = safe_int(match.get("refereeID"))
        if not ref_id or not league_matches:
            return None, 0

        now_ts = int(time.time())
        yellows: List[Tuple[int, float]] = []
        for m in league_matches:
            if safe_int(m.get("refereeID")) != ref_id:
                continue
            status = str(m.get("status") or "").strip().lower()
            if status not in ("complete", "finished", "ft"):
                continue
            d_ts = safe_int(m.get("date_unix"), 0) or 0
            if d_ts <= 0 or d_ts + 10800 > now_ts:
                continue
            ya = safe_float(m.get("team_a_yellow_cards"))
            yb = safe_float(m.get("team_b_yellow_cards"))
            if ya is None:
                ya = safe_float(m.get("team_a_cards_num"))
            if yb is None:
                yb = safe_float(m.get("team_b_cards_num"))
            if ya is not None and yb is not None:
                yellows.append((d_ts, ya + yb))

        if not yellows:
            return None, 0

        yellows.sort(key=lambda x: x[0], reverse=True)
        recent = [y for _, y in yellows[:max_games]]
        return round(sum(recent) / len(recent), 2), len(recent)

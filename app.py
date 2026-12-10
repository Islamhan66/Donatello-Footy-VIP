"""Telegram VIP bot. n8n calls authenticated jobs; Telegram calls the webhook."""
import hmac
import json
import os
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from flask import Flask, abort, jsonify, request

import scouting
from poster import match_poster

app = Flask(__name__)
DAY = 86400
VIP_INVOICE_AGE = 1800
QUOTE_AGE = 2700
TELEGRAM_DELETE_WINDOW = 48 * 3600


def setting(name):
    return os.environ[name]


@contextmanager
def database():
    path = os.environ.get("DATABASE_PATH", "/data/vip.sqlite3")
    with closing(sqlite3.connect(path, timeout=10)) as connection, connection:
        connection.row_factory = sqlite3.Row
        yield connection


def init_database():
    with database() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS invoices (
                payload TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
                stars INTEGER NOT NULL, created_at INTEGER NOT NULL,
                charge TEXT UNIQUE, paid_at INTEGER, checkout_id TEXT
            );
            CREATE TABLE IF NOT EXISTS members (
                user_id INTEGER PRIMARY KEY, expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS matches (
                match_id INTEGER PRIMARY KEY, kickoff INTEGER NOT NULL,
                preview TEXT NOT NULL, analysis TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS deliveries (
                kind TEXT NOT NULL, target TEXT NOT NULL, item TEXT NOT NULL,
                created_at INTEGER NOT NULL, status TEXT NOT NULL,
                PRIMARY KEY(kind, target, item)
            );
            CREATE TABLE IF NOT EXISTS vip_messages (
                user_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                sent_at INTEGER NOT NULL,
                PRIMARY KEY(user_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS preferences (
                user_id INTEGER PRIMARY KEY, language TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS predictions (
                audience TEXT NOT NULL, match_id INTEGER NOT NULL, market_key TEXT NOT NULL,
                probability REAL NOT NULL, kickoff INTEGER NOT NULL,
                captured_at INTEGER NOT NULL, is_primary INTEGER NOT NULL,
                state TEXT, final_score TEXT, settled_at INTEGER,
                PRIMARY KEY(audience, match_id, market_key)
            );
        """)


def now():
    return int(time.time())


def telegram(method, *, token_env="BOT_TOKEN", photo=None, **params):
    # Avoid logging the request URL because the token is part of it.
    try:
        url = f"https://api.telegram.org/bot{setting(token_env)}/{method}"
        if photo is None:
            result = requests.post(url, json=params, timeout=10)
        else:
            data = {key: json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list))
                    else value for key, value in params.items()}
            result = requests.post(url, data=data, files={"photo": ("match.jpg", photo, "image/jpeg")},
                                   timeout=15)
        payload = result.json()
    except (requests.RequestException, ValueError):
        raise RuntimeError(f"Telegram {method}: response unavailable") from None
    if not result.ok or not payload.get("ok"):
        raise RuntimeError(f"Telegram {method}: HTTP {result.status_code}")
    return payload.get("result")


def authorized(header, env):
    supplied = request.headers.get(header, "")
    expected = os.environ.get(env)
    if not expected or not supplied or not hmac.compare_digest(supplied, expected):
        abort(401)


def local_time(timestamp=None):
    return datetime.fromtimestamp(
        now() if timestamp is None else timestamp,
        ZoneInfo(os.environ.get("BOT_TIMEZONE", "Europe/Istanbul")),
    )


def bot_button(label, payload):
    username = setting("BOT_USERNAME").lstrip("@")
    return {"inline_keyboard": [[{
        "text": label,
        "url": f"https://t.me/{username}?start={payload}",
    }]]}


def subscribe_button(language="tr"):
    text = {"tr": "24 saat VIP satın al", "en": "Buy 24-hour VIP", "ru": "Купить VIP на 24 часа"}
    return bot_button(text[language], "vip")


def user_language(user):
    with database() as db:
        row = db.execute("SELECT language FROM preferences WHERE user_id = ?", (user,)).fetchone()
    return row["language"] if row else "tr"


def checkout_price():
    return int(setting("VIP_STARS_PRICE"))


def send_invoice(user):
    if os.environ.get("STARS_CHECKOUT_ENABLED") != "1":
        telegram("sendMessage", chat_id=user, text="Продажа VIP пока закрыта.")
        return
    price = checkout_price()
    if price < 1:
        raise RuntimeError("VIP_STARS_PRICE must be positive")
    payload = f"vip24_{uuid.uuid4().hex}"
    with database() as db:
        db.execute("INSERT INTO invoices VALUES (?, ?, ?, ?, NULL, NULL, NULL)",
                   (payload, user, price, now()))
    telegram("sendInvoice", chat_id=user, title="VIP на 24 часа",
             description="Разборы матчей в личных сообщениях бота на 24 часа.",
             payload=payload, currency="XTR", provider_token="", start_parameter="vip",
             prices=[{"label": "VIP на 24 часа", "amount": price}])


def checkout_matches(invoice, user, details):
    return (invoice is not None and invoice["user_id"] == user
            and details.get("currency") == "XTR"
            and details.get("total_amount") == invoice["stars"])


def pre_checkout(query):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        invoice = db.execute("SELECT * FROM invoices WHERE payload = ?",
                             (query.get("invoice_payload"),)).fetchone()
        valid = (checkout_matches(invoice, query["from"]["id"], query)
                 and not invoice["charge"] and now() - invoice["created_at"] <= VIP_INVOICE_AGE
                 and invoice["checkout_id"] in (None, query["id"]))
        if valid:
            db.execute("UPDATE invoices SET checkout_id = ? WHERE payload = ?",
                       (query["id"], invoice["payload"]))
    args = {"pre_checkout_query_id": query["id"], "ok": valid}
    if not valid:
        args["error_message"] = "Этот счёт устарел. Откройте /vip и получите новый."
    telegram("answerPreCheckoutQuery", **args)


def grant_access(user, payment):
    charge = payment.get("telegram_payment_charge_id")
    if not charge:
        return None
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        invoice = db.execute("SELECT * FROM invoices WHERE payload = ?",
                             (payment.get("invoice_payload"),)).fetchone()
        if not checkout_matches(invoice, user, payment):
            return None
        if not invoice["checkout_id"] or invoice["charge"] or db.execute(
            "SELECT 1 FROM invoices WHERE charge = ?", (charge,)
        ).fetchone():
            return None
        member = db.execute("SELECT expires_at FROM members WHERE user_id = ?",
                            (user,)).fetchone()
        expires = max(now(), member["expires_at"] if member else 0) + DAY
        db.execute("UPDATE invoices SET charge = ?, paid_at = ? WHERE payload = ?",
                   (charge, now(), invoice["payload"]))
        db.execute("""INSERT INTO members VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET expires_at = excluded.expires_at""",
                   (user, expires))
    return expires


def active_member(db, user):
    return db.execute(
        "SELECT 1 FROM members WHERE user_id = ? AND expires_at > ?", (user, now())
    ).fetchone() is not None


def send_vip_message(user, text, **params):
    with database() as db:
        if not active_member(db, user):
            return False
    message = telegram("sendMessage", chat_id=user, text=text, protect_content=True,
                       link_preview_options={"is_disabled": True}, **params)
    with database() as db:
        db.execute("INSERT INTO vip_messages VALUES (?, ?, ?)",
                   (user, message["message_id"], now()))
    return True


def show_vip_matches(user, match_id=None):
    with database() as db:
        has_access = active_member(db, user)
        items = []
        if has_access and match_id is None:
            items = db.execute(
                "SELECT match_id, preview FROM matches WHERE kickoff > ? ORDER BY kickoff LIMIT 3", (now(),)
            ).fetchall()
        elif has_access:
            items = db.execute(
                "SELECT analysis FROM matches WHERE match_id = ?", (match_id,)
            ).fetchall()
    if not has_access:
        telegram("sendMessage", chat_id=user, text="Купите VIP, чтобы открыть разбор.",
                 reply_markup=subscribe_button())
    elif not items:
        telegram("sendMessage", chat_id=user, text="Разбор пока недоступен.")
    elif match_id is not None:
        send_vip_message(user, items[0]["analysis"])
    else:
        for item in items:
            send_vip_message(user, item["preview"],
                             reply_markup=bot_button("Открыть разбор", f"match_{item['match_id']}"))


def handle_message(message):
    chat = message.get("chat", {})
    if chat.get("type") != "private":
        return
    user = chat["id"]
    if payment := message.get("successful_payment"):
        if expires := grant_access(user, payment):
            text = local_time(expires).strftime("%d.%m.%Y %H:%M %Z")
            telegram("sendMessage", chat_id=user,
                     text=f"Оплата принята. VIP действует до {text}. Ближайшие разборы доступны по /matches.")
        return
    command = message.get("text", "").strip()
    if command in ("/lang tr", "/lang en", "/lang ru"):
        language = command[-2:]
        with database() as db:
            db.execute("""INSERT INTO preferences VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET language = excluded.language""", (user, language))
        replies = {"tr": "Dil Türkçe olarak seçildi.", "en": "Language set to English.",
                   "ru": "Выбран русский язык."}
        telegram("sendMessage", chat_id=user, text=replies[language])
    elif command == "/lang":
        telegram("sendMessage", chat_id=user, text="Türkçe /lang tr\nEnglish /lang en\nРусский /lang ru")
    elif command in ("/start vip", "/vip"):
        send_invoice(user)
    elif command.startswith("/start match_"):
        match_id = command.removeprefix("/start match_")
        if match_id.isascii() and match_id.isdigit() and len(match_id) <= 18:
            show_vip_matches(user, int(match_id))
    elif command == "/matches":
        show_vip_matches(user)
    elif command in ("/paysupport", "/terms"):
        text = (f"VIP действует 24 часа с момента оплаты. Материалы приходят в этот чат. "
                f"Вопросы по оплате и возврату: {setting('PAYMENT_SUPPORT')}.")
        telegram("sendMessage", chat_id=user, text=text)
    elif command.startswith("/start"):
        replies = {
            "tr": "VIP futbol analizleri. /vip — erişim, /matches — maçlar, /lang — dil, /terms — koşullar.",
            "en": "VIP football analysis. /vip — access, /matches — matches, /lang — language, /terms — terms.",
            "ru": "VIP-разборы футбольных матчей. /vip — доступ, /matches — матчи, /lang — язык, /terms — условия.",
        }
        telegram("sendMessage", chat_id=user, text=replies[user_language(user)])


@app.post("/telegram")
def webhook():
    authorized("X-Telegram-Bot-Api-Secret-Token", "TELEGRAM_WEBHOOK_SECRET")
    update = request.get_json()
    if "pre_checkout_query" in update:
        pre_checkout(update["pre_checkout_query"])
    elif "message" in update:
        handle_message(update["message"])
    return jsonify(ok=True)


def source_matches():
    if not os.environ.get("MATH_API_URL"):
        return [scouting.match_data(match) for match in scouting.snapshot()]
    headers = {}
    if key := os.environ.get("MATH_API_KEY"):
        headers["X-API-Key"] = key
    response = requests.get(setting("MATH_API_URL"), headers=headers, timeout=10)
    response.raise_for_status()
    snapshot = response.json()
    if snapshot.get("status") != "ok" or now() - int(snapshot["updated_at"]) > QUOTE_AGE:
        raise RuntimeError("Math snapshot unavailable or stale")
    return sorted(snapshot["matches"], key=lambda match: int(match["kickoff_unix"]))


def match_preview(match):
    kickoff = local_time(int(match["kickoff_unix"])).strftime("%d.%m %H:%M %Z")
    return f"{match['home_name']} — {match['away_name']}\n{match['league_name']} · {kickoff}"


def pick_summary(match, language="tr"):
    entries = [match_preview(match)]
    for option in match.get("best_options", ()):
        label = option.get("labels", {}).get(language) or option.get("label") or option["key"]
        probability = float(option["prob"])
        prefix = {"tr": "Ana tahmin", "en": "Main pick", "ru": "Основной исход"}[language]
        entries.append(f"{prefix}: {label} · {probability:.1%}" if len(entries) == 1
                       else f"{label} · {probability:.1%}")
    return "\n".join(entries)


def record_predictions(db, audience, match):
    if db.execute("SELECT 1 FROM predictions WHERE audience = ? AND match_id = ?",
                  (audience, int(match["match_id"]))).fetchone():
        return
    db.executemany(
        "INSERT OR IGNORE INTO predictions VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)",
        [(audience, int(match["match_id"]), option["key"], option["prob"],
          int(match["kickoff_unix"]), now(), index == 0)
         for index, option in enumerate(match["best_options"])],
    )


def prepare_analysis(match):
    preview = pick_summary(match)
    p = match.get("math_projections", {})
    lines = [preview, "", "Расчётная модель"]
    for label, value in (
        ("Судья", match.get("referee_name")),
        ("Среднее жёлтых у судьи", match.get("referee_avg_yellows")),
        ("Модель — жёлтые за матч", p.get("avg_yellow_total")),
        ("Модель — ожидаемые голы хозяев", p.get("lam_home")),
        ("Модель — ожидаемые голы гостей", p.get("lam_away")),
    ):
        if value is not None and value != "":
            shown = f"{value:.2f}" if isinstance(value, float) else str(value)
            lines.append(f"{label}: {shown}")
    context = grounded_context(match)
    return ("\n".join(lines) + "\n\n" + context)[:3900]


def grounded_context(match):
    fallback = "Составы, дисквалификации и мотивация — нет подтверждённых данных."
    identity = {key: match.get(key) for key in (
        "home_name", "away_name", "league_name", "kickoff_unix", "referee_name"
    )}
    identity["math_summary"] = match.get("compact_brief")
    prompt = (
        "Краткий предматчевый разбор на русском для указанного матча. "
        "Проверь актуальные назначения судьи, официальные или ожидаемые составы, "
        "дисквалификации и турнирную мотивацию через поиск. "
        "Различай подтверждённый состав и прогноз. Для каждого подтверждения укажи "
        "название источника и дату. Если информации нет, прямо так и укажи. "
        "Не пересчитывай вероятности, не давай гарантий, максимум 170 слов. "
        + json.dumps(identity, ensure_ascii=False)
    )
    try:
        model = setting("GEMINI_MODEL")
        response = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": setting("GEMINI_API_KEY")},
            json={"contents": [{"parts": [{"text": prompt}]}],
                  "tools": [{"google_search": {}}]},
            timeout=20,
        )
        response.raise_for_status()
        candidate = response.json()["candidates"][0]
        grounding = candidate.get("groundingMetadata", {})
        urls = [chunk["web"]["uri"] for chunk in grounding.get("groundingChunks", [])
                if chunk.get("web", {}).get("uri", "").startswith("https://")]
        variants = [part["text"] for part in candidate["content"]["parts"]
                    if "text" in part and not part.get("thought")]
        if not urls or not variants:
            return fallback
        return "Контекст Gemini\n" + "\n".join(variants)[:1800] + "\nИсточники\n" + "\n".join(urls[:4])
    except (requests.RequestException, KeyError, IndexError, ValueError):
        app.logger.warning("Grounded context unavailable for match %s", match.get("match_id"))
        return fallback


def send_once(kind, target, item, text, *, photo=None, **params):
    with database() as db:
        attempt = db.execute(
            "INSERT OR IGNORE INTO deliveries VALUES (?, ?, ?, ?, 'sending')",
            (kind, str(target), str(item), now()),
        ).rowcount
    if not attempt:
        return False
    status = "failed"
    try:
        if kind == "vip":
            status = "sent" if send_vip_message(target, text, **params) else "skipped"
        elif kind in ("report", "control", "director_match"):
            telegram("sendMessage", token_env="DIRECTOR_BOT_TOKEN", chat_id=target, text=text, **params)
            status = "sent"
        elif photo:
            telegram("sendPhoto", chat_id=target, caption=text[:1024], photo=photo, **params)
            status = "sent"
        else:
            telegram("sendMessage", chat_id=target, text=text, **params)
            status = "sent"
    except RuntimeError:
        app.logger.warning("Delivery failed: %s item %s", kind, item)
    finally:
        with database() as db:
            db.execute("UPDATE deliveries SET status = ? WHERE kind = ? AND target = ? AND item = ?",
                       (status, kind, str(target), str(item)))
    return status == "sent"


@app.post("/jobs/matches")
def collect_matches():
    authorized("X-Job-Token", "JOB_TOKEN")
    try:
        choices = source_matches()
    except RuntimeError:
        return jsonify(status="waiting_for_footy_snapshot"), 503
    prepared = 0
    with database() as db:
        known = {row["match_id"] for row in db.execute("SELECT match_id FROM matches")}
    for match in choices:
        match_id, kickoff = int(match["match_id"]), int(match["kickoff_unix"])
        if not 0 < kickoff - now() <= 3600 or match_id in known or not match.get("best_options"):
            continue
        analysis = prepare_analysis(match)
        with database() as db:
            inserted = db.execute("INSERT OR IGNORE INTO matches VALUES (?, ?, ?, ?)",
                                  (match_id, kickoff, pick_summary(match), analysis)).rowcount
            if inserted:
                record_predictions(db, "vip", match)
        prepared += 1
        if prepared >= 2:
            break
    with database() as db:
        items = db.execute("SELECT * FROM matches WHERE kickoff > ? ORDER BY kickoff", (now(),)).fetchall()
        members = db.execute("SELECT * FROM members WHERE expires_at > ?", (now(),)).fetchall()
    sent = 0
    for item in items:
        if owner := os.environ.get("OWNER_CHAT_ID"):
            send_once("director_match", int(owner), item["match_id"], item["analysis"],
                      link_preview_options={"is_disabled": True})
        for member in members:
            if member["expires_at"] > now():
                sent += send_once("vip", member["user_id"], item["match_id"], item["preview"],
                                  reply_markup=bot_button("Открыть разбор", f"match_{item['match_id']}"))
    return jsonify(prepared=prepared, vip_messages=sent)


@app.post("/jobs/refresh")
def refresh_footy():
    authorized("X-Job-Token", "JOB_TOKEN")
    if not os.environ.get("FOOTYSTATS_API_KEY"):
        return jsonify(status="missing_footy_key"), 503
    return jsonify(scouting.request_refresh())


@app.post("/jobs/coupons")
def publish_coupon():
    authorized("X-Job-Token", "JOB_TOKEN")
    with database() as db:
        match_ids = {row["match_id"] for row in db.execute(
            "SELECT match_id FROM matches WHERE kickoff > ?", (now(),)
        )}
        members = db.execute("SELECT user_id FROM members WHERE expires_at > ?", (now(),)).fetchall()
    if len(match_ids) < 2 or not members:
        return jsonify(sent=0)
    try:
        coupon = scouting.coming_coupons(match_ids, now())
    except RuntimeError:
        return jsonify(status="waiting_for_footy_snapshot"), 503
    if not coupon:
        return jsonify(sent=0)
    lines = ["VIP kombine"]
    for leg in coupon["legs"]:
        lines.append(f"{leg['home_name']} — {leg['away_name']}: {leg['labels']['tr']}")
    lines.append(f"Toplam oran {coupon['odds']:.2f} · model tahmini {coupon['probability']:.1%}")
    # One coupon per user's local day.
    sent = sum(send_once("vip", member["user_id"], f"coupon_{local_time().date()}",
                         "\n".join(lines)) for member in members)
    return jsonify(sent=sent)


def purge_expired_messages(user):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if active_member(db, user):
            return 0, 0
        oldest = now() - TELEGRAM_DELETE_WINDOW
        too_old = db.execute("DELETE FROM vip_messages WHERE user_id = ? AND sent_at <= ?",
                             (user, oldest)).rowcount
        ids = [row["message_id"] for row in db.execute(
            "SELECT message_id FROM vip_messages WHERE user_id = ? ORDER BY sent_at LIMIT 100",
            (user,),
        )]
        if ids:
            telegram("deleteMessages", chat_id=user, message_ids=ids)
            db.executemany("DELETE FROM vip_messages WHERE user_id = ? AND message_id = ?",
                           [(user, message_id) for message_id in ids])
    return len(ids), too_old


@app.post("/jobs/expire")
def expire():
    authorized("X-Job-Token", "JOB_TOKEN")
    with database() as db:
        members = db.execute("""
            SELECT members.user_id, members.expires_at FROM members
            WHERE expires_at <= ? AND (
                EXISTS (SELECT 1 FROM vip_messages WHERE vip_messages.user_id = members.user_id)
                OR NOT EXISTS (
                    SELECT 1 FROM deliveries
                    WHERE kind = 'renewal' AND target = CAST(members.user_id AS TEXT)
                        AND item = CAST(members.expires_at AS TEXT)
                )
            ) ORDER BY expires_at LIMIT 20
        """, (now(),)).fetchall()
    removed = too_old = prompted = errors = 0
    for member in members:
        user = member["user_id"]
        try:
            deleted, skipped = purge_expired_messages(user)
        except RuntimeError:
            errors += 1
            continue
        removed += deleted
        too_old += skipped
        with database() as db:
            renewed = active_member(db, user)
        if not renewed:
            prompted += send_once("renewal", user, member["expires_at"],
                                  "VIP-доступ закончился. Продлить ещё на 24 часа?",
                                  reply_markup=bot_button("Продлить на 24 часа", "vip"))
    return jsonify(messages_removed=removed, outside_delete_window=too_old,
                   renewal_notices=prompted, removal_errors=errors)


@app.post("/jobs/free")
def publish_free():
    authorized("X-Job-Token", "JOB_TOKEN")
    try:
        matches = [match for match in source_matches() if int(match["kickoff_unix"]) > now()]
    except RuntimeError:
        return jsonify(status="waiting_for_footy_snapshot"), 503
    if not matches:
        return jsonify(published=False)
    day = local_time().date()
    today = [match for match in matches if local_time(int(match["kickoff_unix"])).date() == day]
    selected = [match for match in today if match.get("best_options")][:2]
    group = setting("FREE_CHAT_ID")
    target = group if group.startswith("@") else int(group)
    if not today:
        return jsonify(published=False)
    greeting = (f"Merhaba! Bugün takip listemizde {len(today)} maç var. "
                "24 saatlik VIP erişimiyle maç analizlerini botta alabilirsiniz.")
    send_once("free_announcement", target, day.isoformat(), greeting, reply_markup=subscribe_button("tr"))
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        for match in selected:
            record_predictions(db, "free", match)
    sent = 0
    for match in selected:
        photo = match_poster(match["home_name"], match["away_name"], match["league_name"],
                             local_time(int(match["kickoff_unix"])).strftime("%d.%m · %H:%M"),
                             float(match["best_options"][0]["prob"]))
        sent += send_once("free", target, match["match_id"], pick_summary(match), photo=photo,
                          reply_markup=subscribe_button("tr"))
    return jsonify(published=bool(sent), matches=sent)


def final_score(match):
    try:
        home, away = int(match["homeGoalCount"]), int(match["awayGoalCount"])
    except (KeyError, TypeError, ValueError):
        return None
    return f"{home}:{away}" if min(home, away) >= 0 else None


@app.post("/jobs/results")
def settle_results():
    authorized("X-Job-Token", "JOB_TOKEN")
    with database() as db:
        due = db.execute("""
            SELECT * FROM predictions WHERE kickoff BETWEEN ? AND ? AND is_primary = 1
            AND EXISTS (
                SELECT 1 FROM deliveries WHERE kind = predictions.audience
                AND item = CAST(predictions.match_id AS TEXT) AND status = 'sent'
            )
            ORDER BY kickoff
        """, (now() - 3 * DAY, now())).fetchall()
    if not due:
        return jsonify(resolved=0)
    try:
        results = scouting.result_data({row["kickoff"] for row in due})
    except (RuntimeError, ValueError):
        return jsonify(status="waiting_for_footy_results"), 503
    published = updated = 0
    with database() as db:
        all_picks = db.execute("SELECT * FROM predictions WHERE kickoff BETWEEN ? AND ? AND state IS NULL",
                              (now() - 3 * DAY, now())).fetchall()
        for prediction in all_picks:
            raw = results.get(prediction["match_id"], {})
            state = scouting.settle_pick(prediction["market_key"], raw)
            if state:
                updated += db.execute("""
                    UPDATE predictions SET state = ?, final_score = ?, settled_at = ?
                    WHERE audience = ? AND match_id = ? AND market_key = ? AND state IS NULL
                """, (state, final_score(raw) if state != "void" else None, now(),
                      prediction["audience"], prediction["match_id"], prediction["market_key"])).rowcount
    for prediction in due:
        raw = results.get(prediction["match_id"])
        if not raw:
            continue
        published += send_score_update(prediction, raw)
    return jsonify(resolved=updated, score_messages=published)


def send_score_update(prediction, raw):
    match_id = prediction["match_id"]
    score = final_score(raw)
    state = scouting.settle_pick(prediction["market_key"], raw)
    if state is None and (not score or score == "0:0" or now() - prediction["kickoff"] > 3 * 3600):
        return 0
    if state is None and str(raw.get("status", "")).lower() in {"complete", "completed", "finished", "ft"}:
        return 0
    standings = {"won": "Ana tahmin tuttu.", "lost": "Ana tahmin tutmadı.", "void": "Tahmin iptal/iade."}
    text = f"{raw.get('home_name', 'Ev sahibi')} — {raw.get('away_name', 'Deplasman')}"
    if state:
        text += (f"\nMaç sonucu: {score}" if score else "\nMaç iptal edildi") + f"\n{standings[state]}"
        item = f"final_{match_id}"
    else:
        text += f"\nGüncel skor: {score}"
        item = f"score_{match_id}_{score}"
    if prediction["audience"] == "free":
        group = setting("FREE_CHAT_ID")
        target = group if group.startswith("@") else int(group)
        return send_once("free_score", target, item, text)
    with database() as db:
        recipients = db.execute("""
            SELECT members.user_id FROM members JOIN deliveries
            ON CAST(members.user_id AS TEXT) = deliveries.target
            WHERE members.expires_at > ? AND deliveries.kind = 'vip'
                AND deliveries.item = ? AND deliveries.status = 'sent'
        """, (now(), str(match_id))).fetchall()
    return sum(send_once("vip", row["user_id"], item, text) for row in recipients)


def outcome_counts(db, audience, start, end):
    rows = db.execute("""
        SELECT coalesce(state, 'pending') AS status, count(*) AS number
        FROM predictions WHERE audience = ? AND is_primary = 1 AND kickoff >= ? AND kickoff < ?
        AND EXISTS (
            SELECT 1 FROM deliveries WHERE kind = predictions.audience
            AND item = CAST(predictions.match_id AS TEXT) AND status = 'sent'
        )
        GROUP BY status
    """, (audience, start, end)).fetchall()
    return {row["status"]: row["number"] for row in rows}


def day_start():
    return int(local_time().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


@app.post("/jobs/report")
def report():
    authorized("X-Job-Token", "JOB_TOKEN")
    cutoff = now() - DAY
    with database() as db:
        counts = db.execute(
            "SELECT kind, status, count(*) AS n FROM deliveries WHERE created_at >= ? GROUP BY kind, status",
            (cutoff,),
        ).fetchall()
        active = db.execute("SELECT count(*) FROM members WHERE expires_at > ?", (now(),)).fetchone()[0]
        paid, stars = db.execute(
            "SELECT count(*), coalesce(sum(stars), 0) FROM invoices WHERE paid_at >= ?", (cutoff,)
        ).fetchone()
        analyzed = db.execute("SELECT count(*) FROM matches WHERE kickoff >= ?", (cutoff,)).fetchone()[0]
        starts = day_start()
        vip = outcome_counts(db, "vip", starts, starts + DAY)
        free = outcome_counts(db, "free", starts, starts + DAY)
        subscribers = db.execute("SELECT user_id FROM members WHERE expires_at > ?", (now(),)).fetchall()
    report_lines = [
        "Сводка за последние 24 часа",
        f"Покупок VIP: {paid} · получено Stars: {stars} · активных VIP: {active}",
        f"Матчей с разбором за период и к будущим играм: {analyzed}",
    ]
    for title, values in (("VIP", vip), ("Бесплатная группа", free)):
        report_lines.append(f"{title}: {values.get('won', 0)} зашло, {values.get('lost', 0)} не зашло, "
                            f"{values.get('pending', 0)} в ожидании, {values.get('void', 0)} отменено")
    names = {"free": "Бесплатная группа", "free_score": "Счёт в бесплатной группе",
             "free_announcement": "Анонсы", "vip": "VIP",
             "report": "Отчёт", "control": "Контролёр",
             "director_match": "Разборы для Бориса", "renewal": "Предложения продлить VIP"}
    statuses = {"sent": "доставлено", "failed": "сбой", "sending": "доставка не подтверждена",
                "skipped": "доступ закончился"}
    for row in counts:
        report_lines.append(f"{names[row['kind']]} · {statuses[row['status']]}: {row['n']}")
    local_day = local_time().date().isoformat()
    director_sent = False
    if owner := os.environ.get("OWNER_CHAT_ID"):
        director_sent = send_once("report", int(owner), local_day, "\n".join(report_lines))
    vip_digest = (f"VIP gün özeti · {local_day}\n"
                  f"{sum(vip.values())} tahmin · {vip.get('won', 0)} tuttu · {vip.get('lost', 0)} tutmadı\n"
                  f"Bekleyen: {vip.get('pending', 0)} · İptal/iade: {vip.get('void', 0)}")
    vip_sent = sum(send_once("vip", row["user_id"], f"digest_{local_day}", vip_digest)
                   for row in subscribers) if vip else 0
    return jsonify(sent=director_sent, vip_summaries=vip_sent)


@app.post("/jobs/check")
def control():
    authorized("X-Job-Token", "JOB_TOKEN")
    issues = []
    try:
        source_matches()
    except (requests.RequestException, RuntimeError, KeyError, ValueError):
        issues.append("Нет актуальных данных от Python-сервиса.")
    with database() as db:
        missing = db.execute(
            "SELECT count(*) FROM deliveries WHERE kind IN ('vip', 'free', 'report', 'director_match') "
            "AND created_at BETWEEN ? AND ? AND status IN ('failed', 'sending')",
            (now() - 3600, now() - 120),
        ).fetchone()[0]
    if missing:
        issues.append(f"Проблемы с доставкой за последний час: {missing}.")
    if issues:
        if owner := os.environ.get("OWNER_CHAT_ID"):
            send_once("control", int(owner), str(now() // 3600),
                      "Контролёр\n" + "\n".join(issues))
    return jsonify(issues=issues)


@app.post("/jobs/setup-telegram")
def configure_telegram():
    authorized("X-Job-Token", "JOB_TOKEN")
    identity = telegram("getMe")
    username = setting("BOT_USERNAME").lstrip("@")
    if identity.get("username", "").casefold() != username.casefold():
        return jsonify(error="BOT_TOKEN belongs to a different bot"), 409
    webhook_url = f"https://{setting('RAILWAY_PUBLIC_DOMAIN')}/telegram"
    current_url = telegram("getWebhookInfo").get("url")
    if current_url and current_url != webhook_url:
        return jsonify(error="Telegram bot already has a different webhook"), 409
    telegram("setWebhook", url=webhook_url, secret_token=setting("TELEGRAM_WEBHOOK_SECRET"),
             allowed_updates=["message", "pre_checkout_query"])
    return jsonify(configured=True, username=username)


@app.post("/jobs/preflight")
def preflight():
    authorized("X-Job-Token", "JOB_TOKEN")
    group_ready = False
    webhook_ready = False
    director = None
    try:
        bot = telegram("getMe")
        group = setting("FREE_CHAT_ID")
        target = group if group.startswith("@") else int(group)
        membership = telegram("getChatMember", chat_id=target, user_id=bot["id"])
        group_ready = (membership.get("status") in {"administrator", "creator"}
                       and membership.get("can_post_messages", True))
        webhook_ready = telegram("getWebhookInfo").get("url") == (
            f"https://{setting('RAILWAY_PUBLIC_DOMAIN')}/telegram"
        )
    except (KeyError, ValueError, RuntimeError):
        pass
    try:
        director = telegram("getMe", token_env="DIRECTOR_BOT_TOKEN").get("username")
    except (KeyError, RuntimeError):
        pass
    return jsonify(
        telegram_webhook=webhook_ready, free_group_ready=group_ready,
        director_bot=director, director_chat_set=bool(os.environ.get("OWNER_CHAT_ID")),
        footy_key_set=bool(os.environ.get("FOOTYSTATS_API_KEY")),
        gemini_key_set=bool(os.environ.get("GEMINI_API_KEY")),
        checkout_enabled=os.environ.get("STARS_CHECKOUT_ENABLED") == "1",
    )


@app.get("/health")
def health():
    with database() as db:
        db.execute("SELECT 1 FROM members LIMIT 1")
    return jsonify(ok=True)


init_database()

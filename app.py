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

app = Flask(__name__)
DAY = 86400
VIP_INVOICE_AGE = 1800
QUOTE_AGE = 2700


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
        """)


def now():
    return int(time.time())


def telegram(method, **params):
    # Avoid logging the request URL because the token is part of it.
    try:
        result = requests.post(
            f"https://api.telegram.org/bot{setting('BOT_TOKEN')}/{method}",
            json=params, timeout=10,
        )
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
        ZoneInfo(setting("BOT_TIMEZONE")),
    )


def subscribe_button():
    username = setting("BOT_USERNAME").lstrip("@")
    return {"inline_keyboard": [[{
        "text": "Купить VIP на 24 часа",
        "url": f"https://t.me/{username}?start=vip",
    }]]}


def checkout_price():
    return int(setting("VIP_STARS_PRICE"))


def send_invoice(user):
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
    if command in ("/start vip", "/vip"):
        send_invoice(user)
    elif command == "/matches":
        with database() as db:
            active = db.execute(
                "SELECT 1 FROM members WHERE user_id = ? AND expires_at > ?", (user, now())
            ).fetchone()
            items = db.execute(
                "SELECT analysis FROM matches WHERE kickoff > ? ORDER BY kickoff LIMIT 3", (now(),)
            ).fetchall() if active else []
        if items:
            for item in items:
                telegram("sendMessage", chat_id=user, text=item["analysis"],
                         link_preview_options={"is_disabled": True})
        else:
            reply = "Ближайшие разборы скоро появятся." if active else "Для доступа к разборам откройте /vip."
            telegram("sendMessage", chat_id=user, text=reply)
    elif command in ("/paysupport", "/terms"):
        text = (f"VIP действует 24 часа с момента оплаты. Материалы приходят в этот чат. "
                f"Вопросы по оплате и возврату: {setting('PAYMENT_SUPPORT')}.")
        telegram("sendMessage", chat_id=user, text=text)
    elif command.startswith("/start"):
        telegram("sendMessage", chat_id=user,
                 text="VIP-разборы футбольных матчей. /vip — купить доступ, /matches — ближайшие матчи, /terms — условия.")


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


def prepare_analysis(match):
    preview = match_preview(match)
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
    prompt = (
        "Краткий предматчевый разбор на русском для указанного матча. "
        "Проверь актуальные назначения судьи, официальные или ожидаемые составы, "
        "дисквалификации и турнирную мотивацию через поиск. "
        "Различай подтверждённый состав и прогноз. Для каждого подтверждения укажи "
        "название источника и дату. Если информации нет, прямо так и укажи. "
        "Не пересчитывай вероятности, не давай гарантий, максимум 130 слов. "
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


def send_once(kind, target, item, text, **params):
    with database() as db:
        attempt = db.execute(
            "INSERT OR IGNORE INTO deliveries VALUES (?, ?, ?, ?, 'sending')",
            (kind, str(target), str(item), now()),
        ).rowcount
    if not attempt:
        return False
    status = "failed"
    try:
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
    choices = source_matches()
    prepared = 0
    with database() as db:
        known = {row["match_id"] for row in db.execute("SELECT match_id FROM matches")}
    for match in choices:
        match_id, kickoff = int(match["match_id"]), int(match["kickoff_unix"])
        if not 0 < kickoff - now() <= 3600 or match_id in known:
            continue
        analysis = prepare_analysis(match)
        with database() as db:
            db.execute("INSERT OR IGNORE INTO matches VALUES (?, ?, ?, ?)",
                       (match_id, kickoff, match_preview(match), analysis))
        prepared += 1
        if prepared >= 2:
            break
    with database() as db:
        items = db.execute("SELECT * FROM matches WHERE kickoff > ? ORDER BY kickoff", (now(),)).fetchall()
        members = db.execute("SELECT * FROM members WHERE expires_at > ?", (now(),)).fetchall()
    sent = 0
    for item in items:
        for member in members:
            if member["expires_at"] > now():
                sent += send_once("vip", member["user_id"], item["match_id"], item["analysis"],
                                  link_preview_options={"is_disabled": True})
    return jsonify(prepared=prepared, vip_messages=sent)


@app.post("/jobs/free")
def publish_free():
    authorized("X-Job-Token", "JOB_TOKEN")
    matches = [match for match in source_matches() if int(match["kickoff_unix"]) > now()]
    if not matches:
        return jsonify(published=False)
    previews = "\n\n".join(match_preview(match) for match in matches[:3])
    text = f"Ближайшие матчи\n\n{previews}\n\nВ VIP — расчёты и предматчевые разборы."
    group = setting("FREE_CHAT_ID")
    target = group if group.startswith("@") else int(group)
    sent = send_once("free", target, local_time().date().isoformat(),
                     text, reply_markup=subscribe_button())
    return jsonify(published=sent)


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
    report_lines = [
        "Сводка за последние 24 часа",
        f"Покупок VIP: {paid} · получено Stars: {stars} · активных VIP: {active}",
        f"Матчей с разбором за период и к будущим играм: {analyzed}",
    ]
    names = {"free": "Бесплатная группа", "vip": "VIP", "report": "Отчёт", "control": "Контролёр"}
    statuses = {"sent": "доставлено", "failed": "сбой", "sending": "доставка не подтверждена"}
    for row in counts:
        report_lines.append(f"{names[row['kind']]} · {statuses[row['status']]}: {row['n']}")
    return jsonify(sent=send_once("report", setting("OWNER_CHAT_ID"), local_time().date().isoformat(),
                                   "\n".join(report_lines)))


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
            "SELECT count(*) FROM deliveries WHERE kind IN ('vip', 'free', 'report') "
            "AND created_at BETWEEN ? AND ? AND status != 'sent'",
            (now() - 3600, now() - 120),
        ).fetchone()[0]
    if missing:
        issues.append(f"Проблемы с доставкой за последний час: {missing}.")
    if issues:
        send_once("control", setting("OWNER_CHAT_ID"), str(now() // 3600),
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


@app.get("/health")
def health():
    with database() as db:
        db.execute("SELECT 1 FROM members LIMIT 1")
    return jsonify(ok=True)


init_database()

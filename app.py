import os, re, json, sqlite3, hmac, smtplib, threading
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from zoneinfo import ZoneInfo
from flask import Flask, jsonify, request, g, send_from_directory

app = Flask(__name__, static_folder="static")
DB_PATH = os.environ.get("DB_PATH", "salon.db")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
CONFIG_PATH = os.environ.get("CONFIG_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "salon.json"))
with open(CONFIG_PATH, encoding="utf-8") as f:
    CFG = json.load(f)
SALON = CFG["name"]
SALON_ADDRESS = CFG.get("address", "")
SMTP_HOST = os.environ.get("SMTP_HOST", "")  # leeg = mails worden alleen getoond in de console
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
MAIL_FROM = os.environ.get("MAIL_FROM", SMTP_USER or "afspraken@example.com")
TZ = ZoneInfo("Europe/Amsterdam")


def today():
    return datetime.now(TZ).date()


def send_mail(to, subject, body):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = f"{SALON} <{MAIL_FROM}>", to, subject
    m.set_content(body)
    if not SMTP_HOST:
        print(f"--- MAIL (dry-run) aan {to}\n{subject}\n{body}\n---")
        return
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as s:
            s.starttls()
            if SMTP_USER:
                s.login(SMTP_USER, SMTP_PASS)
            s.send_message(m)
    except Exception as e:  # een mislukte mail mag een boeking nooit blokkeren
        print("Mail mislukt:", e)


def when(d, t):
    return f"{datetime.strptime(d, '%Y-%m-%d').strftime('%d-%m-%Y')} om {t.zfill(5)}"


def confirmation(b):
    send_mail(b["email"], f"Je afspraak bij {SALON}",
              f"Hoi {b['name']},\n\nJe afspraak staat vast:\n{b['svc']} bij {b['pro']}\n{when(b['date'], b['time'])}\n"
              f"{SALON_ADDRESS}\n\nKun je niet? Bel of mail ons op tijd, dan geven we de plek aan iemand anders.\n\n{SALON}")

SERVICES = {x["id"]: (x["name"], x["price"]) for x in CFG["services"]}
PROS = {x["id"]: x["name"] for x in CFG["pros"]}
CLOSED = set(CFG.get("closed_weekdays", [0, 6]))  # 0 = maandag
TIMES = []
_m, _end, _step = (lambda h, m: int(h) * 60 + int(m))(*CFG["open"].split(":")), (lambda h, m: int(h) * 60 + int(m))(*CFG["close"].split(":")), CFG.get("slot_minutes", 30)
while _m + _step <= _end:
    TIMES.append(f"{_m // 60}:{_m % 60:02d}")
    _m += _step


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d:
        d.close()


def init_db():
    with sqlite3.connect(DB_PATH) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS bookings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL, time TEXT NOT NULL, pro TEXT NOT NULL,
            svc TEXT NOT NULL, price INTEGER NOT NULL,
            name TEXT NOT NULL, tel TEXT NOT NULL,
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(date, time, pro))""")
        cols = [r[1] for r in c.execute("PRAGMA table_info(bookings)")]
        if "email" not in cols:
            c.execute("ALTER TABLE bookings ADD COLUMN email TEXT NOT NULL DEFAULT ''")
        if "reminded" not in cols:
            c.execute("ALTER TABLE bookings ADD COLUMN reminded INTEGER NOT NULL DEFAULT 0")


def is_admin():
    sent = request.headers.get("X-Admin-Token", "")
    return bool(ADMIN_TOKEN) and hmac.compare_digest(sent, ADMIN_TOKEN)


def valid_date(s):
    try:
        d = datetime.strptime(s, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    if not (today() < d <= today() + timedelta(days=60)):
        return None
    return d if d.weekday() not in CLOSED else None


@app.get("/")
def index():
    return send_from_directory("static", "index.html")


@app.get("/api/config")
def config():
    return jsonify(name=SALON, tagline=CFG.get("tagline", ""), brand=CFG.get("brand", "#1d7f6e"),
                   brand_dark=CFG.get("brand_dark", "#3fc2a9"), times=TIMES, days_ahead=CFG.get("days_ahead", 10),
                   closed=[(w + 1) % 7 for w in CLOSED],
                   services=[{"id": x["id"], "n": x["name"], "d": x["minutes"], "p": x["price"]} for x in CFG["services"]],
                   pros=[{"id": x["id"], "n": x["name"]} for x in CFG["pros"]])


@app.get("/api/slots")
def slots():
    d, pro = valid_date(request.args.get("date")), request.args.get("pro")
    if not d or pro not in PROS:
        return jsonify(error="Ongeldige dag of kapper."), 400
    rows = db().execute("SELECT time FROM bookings WHERE date=? AND pro=?", (d.isoformat(), pro))
    return jsonify(taken=[r["time"] for r in rows])


@app.post("/api/bookings")
def book():
    j = request.get_json(silent=True) or {}
    d, pro, svc, t = valid_date(j.get("date")), j.get("pro"), j.get("svc"), j.get("time")
    name, tel = str(j.get("name", "")).strip(), str(j.get("tel", "")).strip()
    email = str(j.get("email", "")).strip()
    if not d or pro not in PROS or svc not in SERVICES or t not in TIMES:
        return jsonify(error="Ongeldige afspraak."), 400
    if len(name) < 2 or len(name) > 80 or sum(ch.isdigit() for ch in tel) < 9 or len(tel) > 30:
        return jsonify(error="Vul je naam en een geldig telefoonnummer in."), 400
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or len(email) > 120:
        return jsonify(error="Vul een geldig e-mailadres in."), 400
    try:
        with db() as c:
            c.execute("INSERT INTO bookings (date,time,pro,svc,price,name,tel,email) VALUES (?,?,?,?,?,?,?,?)",
                      (d.isoformat(), t, pro, SERVICES[svc][0], SERVICES[svc][1], name, tel, email))
    except sqlite3.IntegrityError:
        return jsonify(error="Deze tijd is net bezet. Kies een andere tijd."), 409
    threading.Thread(target=confirmation, daemon=True, args=({"email": email, "name": name,
                     "svc": SERVICES[svc][0], "pro": PROS[pro], "date": d.isoformat(), "time": t},)).start()
    return jsonify(ok=True), 201


@app.get("/api/bookings")
def list_bookings():
    if not is_admin():
        return jsonify(error="Geen toegang."), 401
    rows = db().execute("SELECT * FROM bookings WHERE date>=? ORDER BY date,time", (today().isoformat(),))
    return jsonify([dict(r, pro=PROS[r["pro"]]) for r in rows])


@app.delete("/api/bookings/<int:bid>")
def cancel(bid):
    if not is_admin():
        return jsonify(error="Geen toegang."), 401
    with db() as c:
        c.execute("DELETE FROM bookings WHERE id=?", (bid,))
    return jsonify(ok=True)


@app.post("/api/cron/reminders")
def reminders():
    """Stuurt herinneringen voor morgen. Roep dit elke dag aan (zie README)."""
    if not is_admin():
        return jsonify(error="Geen toegang."), 401
    tomorrow = (today() + timedelta(days=1)).isoformat()
    rows = db().execute("SELECT * FROM bookings WHERE date=? AND reminded=0 AND email!=''", (tomorrow,)).fetchall()
    for r in rows:
        send_mail(r["email"], f"Herinnering: morgen bij {SALON}",
                  f"Hoi {r['name']},\n\nTot morgen! {r['svc']} bij {PROS[r['pro']]}, {when(r['date'], r['time'])}.\n"
                  f"{SALON_ADDRESS}\n\nKun je niet? Laat het ons dan vandaag weten.\n\n{SALON}")
        with db() as c:
            c.execute("UPDATE bookings SET reminded=1 WHERE id=?", (r["id"],))
    return jsonify(sent=len(rows))


init_db()
if __name__ == "__main__":
    app.run(debug=True)

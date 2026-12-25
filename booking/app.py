#!/usr/bin/env python3
"""OWL'S NEST table reservation requests and staff confirmation dashboard."""
import hashlib
import hmac
import base64
import json
import os
import re
import secrets
import sqlite3
import time
import calendar
from datetime import date, datetime, timedelta
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
PUBLIC_UI = HERE / "public.html"
ADMIN_UI = HERE / "admin.html"
LINE_SETTINGS_UI = HERE / "line-settings.html"
ADMIN_CONFIG = Path(os.environ.get("OWL_ADMIN_CONFIG", str(HERE.parent / "admin" / "config.json")))
LINE_CONFIG = Path(os.environ.get("OWL_LINE_CONFIG", "/root/.secrets/owlsnest-line-alert.json"))
RESET_CONFIG = Path(os.environ.get("OWL_RESET_CONFIG", "/root/.secrets/owlsnest-admin-reset.json"))
RESET_UI = HERE / "reset-password.html"
DB_PATH = Path(os.environ.get("OWL_BOOKING_DB", "/root/owlsnest-data/bookings.sqlite3"))
BOOKING_SETTINGS = Path(os.environ.get("OWL_BOOKING_SETTINGS", "/root/owlsnest-data/booking-settings.json"))
HOST = os.environ.get("OWL_BOOKING_HOST", "127.0.0.1")
PORT = int(os.environ.get("OWL_BOOKING_PORT", "5607"))
BASE_PATH = "/booking"
TZ = ZoneInfo("Asia/Bangkok")
SESSION_HOURS = 24 * 14
VALID_STATUSES = {"pending", "confirmed", "no_answer", "cancelled", "seated", "completed", "no_show"}
EVENT_BOOKINGS = {
    "wine-tasting-2026-11-24": {
        "date": "2026-11-24",
        "time": "19:00",
        "label": "Wine Tasting · 24 Nov 2026",
    }
}
RATE_LIMIT = {}
MIN_FILL_SECONDS = 3

def default_booking_is_open():
    return os.environ.get("OWL_BOOKING_OPEN", "1").strip().lower() not in {"0", "false", "no", "off"}

def booking_status():
    fallback = {"open": default_booking_is_open(), "updated_at": ""}
    try:
        saved = json.loads(BOOKING_SETTINGS.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return fallback
    if not isinstance(saved, dict) or not isinstance(saved.get("open"), bool):
        return fallback
    return {"open": saved["open"], "updated_at": str(saved.get("updated_at", ""))}

def booking_is_open():
    return booking_status()["open"]

def save_booking_status(is_open):
    if not isinstance(is_open, bool):
        raise ValueError("สถานะเปิดรับจองไม่ถูกต้อง")
    BOOKING_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    BOOKING_SETTINGS.parent.chmod(0o700)
    state = {
        "open": is_open,
        "updated_at": datetime.now(TZ).isoformat(timespec="seconds"),
    }
    temp = BOOKING_SETTINGS.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.chmod(0o600)
    temp.replace(BOOKING_SETTINGS)
    return state

def public_ui():
    state = "true" if booking_is_open() else "false"
    return PUBLIC_UI.read_text(encoding="utf-8").replace("__BOOKING_OPEN__", state)

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    DB_PATH.parent.chmod(0o700)
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                booking_date TEXT NOT NULL,
                booking_time TEXT NOT NULL,
                party_size INTEGER NOT NULL,
                preference TEXT NOT NULL DEFAULT '',
                customer_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                contact_channel TEXT NOT NULL DEFAULT 'phone',
                note TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                assigned_tables TEXT NOT NULL DEFAULT '',
                table_count INTEGER NOT NULL DEFAULT 1,
                staff_note TEXT NOT NULL DEFAULT '',
                line_notify_status TEXT NOT NULL DEFAULT '',
                spam_status TEXT NOT NULL DEFAULT 'ok',
                spam_reasons TEXT NOT NULL DEFAULT '',
                source_ip TEXT NOT NULL DEFAULT '',
                user_agent TEXT NOT NULL DEFAULT ''
            )
        """)
        columns = {row[1] for row in con.execute("PRAGMA table_info(bookings)")}
        if "line_notify_status" not in columns:
            con.execute("ALTER TABLE bookings ADD COLUMN line_notify_status TEXT NOT NULL DEFAULT ''")
        if "table_count" not in columns:
            con.execute("ALTER TABLE bookings ADD COLUMN table_count INTEGER NOT NULL DEFAULT 1")
        if "spam_status" not in columns:
            con.execute("ALTER TABLE bookings ADD COLUMN spam_status TEXT NOT NULL DEFAULT 'ok'")
        if "spam_reasons" not in columns:
            con.execute("ALTER TABLE bookings ADD COLUMN spam_reasons TEXT NOT NULL DEFAULT ''")
        if "source_ip" not in columns:
            con.execute("ALTER TABLE bookings ADD COLUMN source_ip TEXT NOT NULL DEFAULT ''")
        if "user_agent" not in columns:
            con.execute("ALTER TABLE bookings ADD COLUMN user_agent TEXT NOT NULL DEFAULT ''")
        con.execute("CREATE INDEX IF NOT EXISTS idx_bookings_date ON bookings(booking_date, booking_time)")
    DB_PATH.chmod(0o600)

def admin_config():
    return json.loads(ADMIN_CONFIG.read_text(encoding="utf-8"))

def save_admin_config(cfg):
    temp = ADMIN_CONFIG.with_suffix(".tmp")
    temp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.chmod(0o600)
    temp.replace(ADMIN_CONFIG)

def line_config():
    if not LINE_CONFIG.exists():
        return {}
    return json.loads(LINE_CONFIG.read_text(encoding="utf-8"))

def save_line_config(cfg):
    LINE_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    LINE_CONFIG.parent.chmod(0o700)
    temp = LINE_CONFIG.with_suffix(".tmp")
    temp.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    temp.chmod(0o600)
    temp.replace(LINE_CONFIG)

def verify_line_token(token):
    req = Request("https://api.line.me/v2/bot/info",
                  headers={"Authorization": "Bearer " + token, "User-Agent": "OwlBooking/1.0"})
    try:
        with urlopen(req, timeout=10) as response:
            return json.load(response)
    except (HTTPError, URLError, TimeoutError) as exc:
        raise ValueError("LINE ไม่ยอมรับ Token นี้ กรุณาตรวจแล้วลองใหม่") from exc

def send_line_alert(booking):
    cfg = line_config()
    token, target = cfg.get("channel_access_token"), cfg.get("target_id")
    if not token or not target:
        return "not_configured"
    area = booking["preference"] or "ให้ร้านจัดพื้นที่ให้"
    note = booking["note"] or "-"
    text = (
        "🔔 มีคำขอจองโต๊ะใหม่\n"
        f"เลขที่: {booking['code']}\n"
        f"วันที่: {booking['booking_date']}\n"
        f"เวลา: {booking['booking_time']} น.\n"
        f"จำนวน: {booking['party_size']} ท่าน\n"
        f"พื้นที่: {area}\n"
        f"ชื่อ: {booking['customer_name']}\n"
        f"โทร: {booking['phone']}\n"
        f"ช่องทางติดต่อ: {booking['contact_channel']}\n"
        f"หมายเหตุ: {note}\n"
        "จัดการ: https://owlsnestbar.com/booking/admin"
    )
    payload = json.dumps({"to": target, "messages": [{"type": "text", "text": text}],
                          "notificationDisabled": False}, ensure_ascii=False).encode()
    req = Request("https://api.line.me/v2/bot/message/push", data=payload, method="POST",
                  headers={"Authorization": "Bearer " + token,
                           "Content-Type": "application/json", "User-Agent": "OwlBooking/1.0"})
    try:
        with urlopen(req, timeout=10) as response:
            return "sent" if response.status == 200 else "failed"
    except (HTTPError, URLError, TimeoutError):
        return "failed"

def hash_password(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()

def make_token(cfg):
    expires = str(int(time.time()) + SESSION_HOURS * 3600)
    sig = hmac.new(cfg["secret"].encode(), ("booking:" + expires).encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{sig}"

def valid_token(cfg, token):
    try:
        expires, sig = token.split(".", 1)
        expect = hmac.new(cfg["secret"].encode(), ("booking:" + expires).encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expect) and int(expires) > time.time()
    except (ValueError, TypeError):
        return False

def normalize_phone(value):
    return re.sub(r"[^0-9+]", "", str(value or ""))

def validate_booking(body):
    today = datetime.now(TZ).date()
    try:
        booking_date = date.fromisoformat(str(body.get("date", "")))
    except ValueError:
        raise ValueError("กรุณาเลือกวันที่")
    if booking_date < today:
        raise ValueError("ไม่สามารถจองวันที่ผ่านมาแล้ว")
    if booking_date > today + timedelta(days=90):
        raise ValueError("เปิดรับจองล่วงหน้าไม่เกิน 90 วัน")
    booking_time = str(body.get("time", ""))
    if not re.fullmatch(r"(?:1[7-9]|2[0-2]):(?:00|30)|23:00", booking_time):
        raise ValueError("กรุณาเลือกเวลาระหว่าง 17:00–23:00 น.")
    try:
        party_size = int(body.get("party_size", 0))
    except (TypeError, ValueError):
        party_size = 0
    if not 1 <= party_size <= 30:
        raise ValueError("รองรับการจองออนไลน์ 1–30 ท่าน หากมากกว่านี้กรุณาโทรหาร้าน")
    name = str(body.get("name", "")).strip()
    if len(name) < 2 or len(name) > 80:
        raise ValueError("กรุณากรอกชื่อผู้จอง")
    phone = normalize_phone(body.get("phone"))
    digits = re.sub(r"\D", "", phone)
    if not 9 <= len(digits) <= 15:
        raise ValueError("กรุณากรอกเบอร์โทรที่ติดต่อได้")
    preference = str(body.get("preference", "")).strip()[:80]
    channel = str(body.get("contact_channel", "phone"))
    if channel not in {"phone", "line", "messenger"}:
        channel = "phone"
    note = str(body.get("note", "")).strip()[:500]
    return booking_date.isoformat(), booking_time, party_size, preference, name, phone, channel, note

def prepare_booking(body):
    event_key = str(body.get("event", "")).strip()
    if not event_key:
        return validate_booking(body)
    event = EVENT_BOOKINGS.get(event_key)
    if not event:
        raise ValueError("ไม่พบกิจกรรมที่เลือก")
    event_body = dict(body)
    event_body["date"] = event["date"]
    event_body["time"] = event["time"]
    values = list(validate_booking(event_body))
    customer_note = values[-1]
    values[-1] = f"[{event['label']}]" + (f" {customer_note}" if customer_note else "")
    return tuple(values)

def booking_code(booking_date):
    return "OWL-" + booking_date.replace("-", "")[2:] + "-" + secrets.token_hex(2).upper()

def month_bounds(value):
    if not re.fullmatch(r"\d{4}-\d{2}", str(value or "")):
        raise ValueError("รูปแบบเดือนไม่ถูกต้อง")
    try:
        first = date.fromisoformat(f"{value}-01")
    except ValueError as exc:
        raise ValueError("รูปแบบเดือนไม่ถูกต้อง") from exc
    last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    return first, last

def booking_month_summary(value):
    first, last = month_bounds(value)
    sql = """
        SELECT booking_date,
               SUM(CASE WHEN status NOT IN ('cancelled', 'no_show') THEN 1 ELSE 0 END) AS booking_count,
               SUM(CASE WHEN status NOT IN ('cancelled', 'no_show') THEN table_count ELSE 0 END) AS table_count,
               SUM(CASE WHEN status NOT IN ('cancelled', 'no_show') THEN party_size ELSE 0 END) AS people_count,
               SUM(CASE WHEN status IN ('confirmed', 'seated', 'completed') THEN 1 ELSE 0 END) AS confirmed_count,
               SUM(CASE WHEN status IN ('pending', 'no_answer') THEN 1 ELSE 0 END) AS pending_count,
               SUM(CASE WHEN status NOT IN ('cancelled', 'no_show') AND TRIM(assigned_tables) <> '' THEN 1 ELSE 0 END) AS assigned_count,
               SUM(CASE WHEN status IN ('cancelled', 'no_show') THEN 1 ELSE 0 END) AS cancelled_count
          FROM bookings
         WHERE booking_date BETWEEN ? AND ? AND spam_status <> 'review'
         GROUP BY booking_date
         ORDER BY booking_date
    """
    with db() as con:
        rows = [dict(row) for row in con.execute(sql, (first.isoformat(), last.isoformat()))]
    totals = {
        "booking_count": sum(row["booking_count"] for row in rows),
        "table_count": sum(row["table_count"] for row in rows),
        "people_count": sum(row["people_count"] for row in rows),
        "confirmed_count": sum(row["confirmed_count"] for row in rows),
        "pending_count": sum(row["pending_count"] for row in rows),
        "assigned_count": sum(row["assigned_count"] for row in rows),
    }
    return rows, totals

def spam_reasons(body, values, now=None):
    """Return reasons for quarantine; one weak signal alone is not enough."""
    if str(body.get("website", "")).strip():
        return ["honeypot"]

    now = time.time() if now is None else now
    try:
        form_ts = int(body.get("form_ts", 0))
    except (TypeError, ValueError):
        form_ts = 0
    if form_ts > 0 and now - form_ts < MIN_FILL_SECONDS:
        return ["too_fast"]

    reasons = []
    digits = re.sub(r"\D", "", values[5])
    if not re.fullmatch(r"(?:0\d{9}|66\d{9})", digits):
        reasons.append("phone_format")

    text = f"{values[4]} {values[7]}".strip()
    if re.search(r"(?:https?://|www\.|\[url|t\.me/|telegra\.ph)", text, re.I):
        reasons.append("link")
    if not re.search(r"[\u0E00-\u0E7F]", text):
        reasons.append("no_thai")
    return reasons if len(reasons) >= 2 else []

def limited(ip):
    now = time.time()
    recent = [stamp for stamp in RATE_LIMIT.get(ip, []) if now - stamp < 600]
    RATE_LIMIT[ip] = recent
    if len(recent) >= 5:
        return True
    recent.append(now)
    return False

class Handler(BaseHTTPRequestHandler):
    server_version = "OwlBooking"

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args), flush=True)

    def send(self, code, body, ctype="application/json; charset=utf-8", cookie=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(raw)

    def body_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 32_000:
            raise ValueError("ข้อมูลใหญ่เกินไป")
        return json.loads(self.rfile.read(length).decode("utf-8") or "{}")

    def authed(self):
        cookie = SimpleCookie(self.headers.get("Cookie") or "")
        token = cookie["owl_booking_admin"].value if "owl_booking_admin" in cookie else ""
        return valid_token(admin_config(), token)

    def client_ip(self):
        return (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()

    def do_HEAD(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/":
            size = len(public_ui().encode("utf-8"))
        elif path == "/admin":
            size = len(ADMIN_UI.read_bytes())
        elif path == "/line-settings":
            size = len(LINE_SETTINGS_UI.read_bytes())
        elif path == "/reset-password":
            size = len(RESET_UI.read_bytes())
        else:
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path == "/":
            return self.send(HTTPStatus.OK, public_ui(), "text/html; charset=utf-8")
        if path == "/admin":
            return self.send(HTTPStatus.OK, ADMIN_UI.read_text(encoding="utf-8"), "text/html; charset=utf-8")
        if path == "/line-settings":
            return self.send(HTTPStatus.OK, LINE_SETTINGS_UI.read_text(encoding="utf-8"), "text/html; charset=utf-8")
        if path == "/reset-password":
            return self.send(HTTPStatus.OK, RESET_UI.read_text(encoding="utf-8"), "text/html; charset=utf-8")
        if path == "/api/me":
            return self.send(HTTPStatus.OK, {"authed": self.authed()})
        if path == "/api/admin/booking-status":
            if not self.authed():
                return self.send(HTTPStatus.UNAUTHORIZED, {"error": "ยังไม่ได้เข้าสู่ระบบ"})
            return self.send(HTTPStatus.OK, booking_status())
        if path == "/api/admin/line-settings":
            if not self.authed():
                return self.send(HTTPStatus.UNAUTHORIZED, {"error": "ยังไม่ได้เข้าสู่ระบบ"})
            cfg = line_config()
            target = cfg.get("target_id", "")
            return self.send(HTTPStatus.OK, {
                "token_configured": bool(cfg.get("channel_access_token")),
                "secret_configured": bool(cfg.get("channel_secret")),
                "bot_name": cfg.get("bot_name", ""),
                "target_configured": bool(target),
                "target_type": cfg.get("target_type", ""),
                "candidate_detected": bool(cfg.get("candidate_id")),
                "candidate_type": cfg.get("candidate_type", ""),
                "webhook_url": "https://owlsnestbar.com/booking/line-webhook",
            })
        if path == "/api/admin/bookings":
            if not self.authed():
                return self.send(HTTPStatus.UNAUTHORIZED, {"error": "ยังไม่ได้เข้าสู่ระบบ"})
            query = parse_qs(parsed.query)
            target = query.get("date", [datetime.now(TZ).date().isoformat()])[0]
            status = query.get("status", [""])[0]
            view = query.get("view", ["inbox"])[0]
            if view not in {"inbox", "review", "all"}:
                view = "inbox"
            sql = "SELECT * FROM bookings WHERE booking_date = ?"
            args = [target]
            if view == "review":
                sql += " AND spam_status = 'review'"
            elif view == "inbox":
                sql += " AND spam_status <> 'review'"
            if status in VALID_STATUSES:
                sql += " AND status = ?"
                args.append(status)
            sql += " ORDER BY booking_time, created_at"
            with db() as con:
                rows = [dict(row) for row in con.execute(sql, args)]
                review_count = con.execute(
                    "SELECT COUNT(*) FROM bookings WHERE booking_date=? AND spam_status='review'",
                    (target,),
                ).fetchone()[0]
            return self.send(HTTPStatus.OK, {"bookings": rows, "date": target,
                                             "view": view, "review_count": review_count})
        if path == "/api/admin/calendar":
            if not self.authed():
                return self.send(HTTPStatus.UNAUTHORIZED, {"error": "ยังไม่ได้เข้าสู่ระบบ"})
            query = parse_qs(parsed.query)
            month = query.get("month", [datetime.now(TZ).date().strftime("%Y-%m")])[0]
            try:
                rows, totals = booking_month_summary(month)
            except ValueError as exc:
                return self.send(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return self.send(HTTPStatus.OK, {"month": month, "days": rows, "totals": totals})
        return self.send(HTTPStatus.NOT_FOUND, {"error": "ไม่พบหน้านี้"})

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/line-webhook":
            return self.handle_line_webhook()
        try:
            body = self.body_json()
        except Exception:
            return self.send(HTTPStatus.BAD_REQUEST, {"error": "ข้อมูลไม่ถูกต้อง"})
        if path == "/api/reservations":
            if not booking_is_open():
                return self.send(HTTPStatus.SERVICE_UNAVAILABLE, {
                    "error": "ขณะนี้ทางร้านปิดรับจองออนไลน์ชั่วคราว"
                })
            if limited(self.client_ip()):
                return self.send(HTTPStatus.TOO_MANY_REQUESTS, {"error": "ส่งคำขอหลายครั้งเกินไป กรุณารอสักครู่"})
            try:
                values = prepare_booking(body)
            except ValueError as exc:
                return self.send(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            reasons = spam_reasons(body, values)
            spam_status = "review" if reasons else "ok"
            now = datetime.now(TZ).isoformat(timespec="seconds")
            code = booking_code(values[0])
            with db() as con:
                cur = con.execute("""
                    INSERT INTO bookings
                    (code, created_at, updated_at, booking_date, booking_time, party_size,
                     preference, customer_name, phone, contact_channel, note,
                     spam_status, spam_reasons, source_ip, user_agent)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (code, now, now, *values, spam_status, ",".join(reasons),
                      self.client_ip()[:64], self.headers.get("User-Agent", "")[:512]))
                booking_id = cur.lastrowid
                booking = dict(con.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone())
            notify_status = "quarantined" if reasons else send_line_alert(booking)
            with db() as con:
                con.execute("UPDATE bookings SET line_notify_status=? WHERE id=?",
                            (notify_status, booking_id))
            return self.send(HTTPStatus.CREATED, {
                "ok": True, "code": code, "lead": not reasons,
                "message": "ร้านได้รับคำขอจองแล้ว กรุณารอการโทรยืนยันจากทางร้าน"
            })
        if path == "/api/reset-password":
            token = str(body.get("token", ""))
            new_password = str(body.get("new_password", ""))
            if len(new_password) < 8:
                return self.send(HTTPStatus.BAD_REQUEST, {"error": "รหัสผ่านต้องยาวอย่างน้อย 8 ตัว"})
            try:
                reset = json.loads(RESET_CONFIG.read_text(encoding="utf-8"))
                token_ok = hmac.compare_digest(
                    hashlib.sha256(token.encode()).hexdigest(), reset.get("token_hash", "")
                )
                not_expired = int(reset.get("expires", 0)) >= int(time.time())
            except (FileNotFoundError, ValueError, TypeError, json.JSONDecodeError):
                token_ok, not_expired = False, False
            if not token_ok or not not_expired:
                return self.send(HTTPStatus.UNAUTHORIZED, {"error": "ลิงก์หมดอายุหรือถูกใช้ไปแล้ว"})
            cfg = admin_config()
            cfg["salt"] = secrets.token_hex(16)
            cfg["password_hash"] = hash_password(new_password, cfg["salt"])
            cfg["secret"] = secrets.token_hex(32)
            save_admin_config(cfg)
            RESET_CONFIG.unlink(missing_ok=True)
            return self.send(HTTPStatus.OK, {"ok": True})
        if path == "/api/login":
            cfg = admin_config()
            ok = hmac.compare_digest(
                hash_password(str(body.get("password", "")), cfg["salt"]), cfg["password_hash"]
            )
            time.sleep(0.5)
            if not ok:
                return self.send(HTTPStatus.UNAUTHORIZED, {"error": "รหัสผ่านไม่ถูกต้อง"})
            cookie = (f"owl_booking_admin={make_token(cfg)}; Path={BASE_PATH}/; HttpOnly; "
                      f"SameSite=Lax; Secure; Max-Age={SESSION_HOURS * 3600}")
            return self.send(HTTPStatus.OK, {"ok": True}, cookie=cookie)
        if path == "/api/logout":
            cookie = f"owl_booking_admin=; Path={BASE_PATH}/; HttpOnly; SameSite=Lax; Secure; Max-Age=0"
            return self.send(HTTPStatus.OK, {"ok": True}, cookie=cookie)
        if path == "/api/admin/booking-status":
            if not self.authed():
                return self.send(HTTPStatus.UNAUTHORIZED, {"error": "ยังไม่ได้เข้าสู่ระบบ"})
            if not isinstance(body.get("open"), bool):
                return self.send(HTTPStatus.BAD_REQUEST, {"error": "สถานะเปิดรับจองไม่ถูกต้อง"})
            return self.send(HTTPStatus.OK, save_booking_status(body["open"]))
        if path == "/api/admin/line-settings":
            if not self.authed():
                return self.send(HTTPStatus.UNAUTHORIZED, {"error": "ยังไม่ได้เข้าสู่ระบบ"})
            token = str(body.get("channel_access_token", "")).strip()
            secret = str(body.get("channel_secret", "")).strip()
            if len(token) < 50 or not re.fullmatch(r"[A-Za-z0-9+/=_-]+", token):
                return self.send(HTTPStatus.BAD_REQUEST, {"error": "รูปแบบ Channel access token ไม่ถูกต้อง"})
            if len(secret) < 20 or len(secret) > 128 or not re.fullmatch(r"[A-Za-z0-9_-]+", secret):
                return self.send(HTTPStatus.BAD_REQUEST, {"error": "รูปแบบ Channel secret ไม่ถูกต้อง"})
            try:
                bot = verify_line_token(token)
            except ValueError as exc:
                return self.send(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            cfg = line_config()
            cfg.update({"channel_access_token": token, "channel_secret": secret,
                        "bot_name": str(bot.get("displayName", ""))[:100]})
            save_line_config(cfg)
            return self.send(HTTPStatus.OK, {"ok": True, "bot_name": cfg["bot_name"]})
        if path == "/api/admin/line-target":
            if not self.authed():
                return self.send(HTTPStatus.UNAUTHORIZED, {"error": "ยังไม่ได้เข้าสู่ระบบ"})
            cfg = line_config()
            if not cfg.get("candidate_id"):
                return self.send(HTTPStatus.BAD_REQUEST, {"error": "ยังไม่พบกลุ่มหรือผู้รับจาก Webhook"})
            cfg["target_id"] = cfg.pop("candidate_id")
            cfg["target_type"] = cfg.pop("candidate_type", "")
            save_line_config(cfg)
            return self.send(HTTPStatus.OK, {"ok": True, "target_type": cfg["target_type"]})
        if path == "/api/admin/update":
            if not self.authed():
                return self.send(HTTPStatus.UNAUTHORIZED, {"error": "ยังไม่ได้เข้าสู่ระบบ"})
            try:
                booking_id = int(body.get("id"))
            except (TypeError, ValueError):
                return self.send(HTTPStatus.BAD_REQUEST, {"error": "รายการไม่ถูกต้อง"})
            status = str(body.get("status", ""))
            if status not in VALID_STATUSES:
                return self.send(HTTPStatus.BAD_REQUEST, {"error": "สถานะไม่ถูกต้อง"})
            tables = str(body.get("assigned_tables", "")).strip()[:100]
            try:
                table_count = int(body.get("table_count", 1))
            except (TypeError, ValueError):
                table_count = 0
            if not 1 <= table_count <= 20:
                return self.send(HTTPStatus.BAD_REQUEST, {"error": "จำนวนโต๊ะต้องอยู่ระหว่าง 1–20 โต๊ะ"})
            staff_note = str(body.get("staff_note", "")).strip()[:500]
            now = datetime.now(TZ).isoformat(timespec="seconds")
            with db() as con:
                cur = con.execute("""
                    UPDATE bookings SET status=?, assigned_tables=?, table_count=?, staff_note=?, updated_at=? WHERE id=?
                """, (status, tables, table_count, staff_note, now, booking_id))
            if not cur.rowcount:
                return self.send(HTTPStatus.NOT_FOUND, {"error": "ไม่พบรายการจอง"})
            return self.send(HTTPStatus.OK, {"ok": True})
        return self.send(HTTPStatus.NOT_FOUND, {"error": "ไม่พบหน้านี้"})

    def handle_line_webhook(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            return self.send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "ข้อมูลใหญ่เกินไป"})
        raw = self.rfile.read(length)
        cfg = line_config()
        secret = cfg.get("channel_secret", "")
        if not secret:
            return self.send(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "ยังไม่ได้ตั้งค่า LINE"})
        expected = base64.b64encode(hmac.new(secret.encode(), raw, hashlib.sha256).digest()).decode()
        supplied = self.headers.get("X-Line-Signature", "")
        if not hmac.compare_digest(expected, supplied):
            return self.send(HTTPStatus.UNAUTHORIZED, {"error": "ลายเซ็นไม่ถูกต้อง"})
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self.send(HTTPStatus.BAD_REQUEST, {"error": "ข้อมูลไม่ถูกต้อง"})
        for event in payload.get("events", []):
            source = event.get("source") or {}
            candidate_id, candidate_type = "", source.get("type", "")
            if candidate_type == "group":
                candidate_id = source.get("groupId", "")
            elif candidate_type == "room":
                candidate_id = source.get("roomId", "")
            elif candidate_type == "user":
                candidate_id = source.get("userId", "")
            if candidate_id:
                cfg["candidate_id"] = candidate_id
                cfg["candidate_type"] = candidate_type
        save_line_config(cfg)
        return self.send(HTTPStatus.OK, {"ok": True})

def main():
    init_db()
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()

if __name__ == "__main__":
    main()

"""
XIT BNB — web.py
Flask application: API routes, Telegram Mini App (HTML/CSS/JS embedded below),
server-side initData authentication, force-join, BNB Smart Chain (BEP20) wallet addresses, manual withdrawals.

Money: INTEGER nanoBNB everywhere. Never floats.
"""
import os
import re
import json
import time
import hmac
import hashlib
import html
import logging
import urllib.parse
from functools import wraps
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests
from flask import Flask, request, jsonify, Response, g, send_from_directory

import database as db

log = logging.getLogger("xengram.web")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
BOT_USERNAME = os.environ.get("BOT_USERNAME", "")
WEBAPP_URL = os.environ.get("WEBAPP_URL", "").strip()
MINIAPP_TME_URL = (os.environ.get("MINIAPP_TME_URL", "")
                   or (f"https://t.me/{BOT_USERNAME}" if BOT_USERNAME else "")
                   or WEBAPP_URL)
DEV_MODE = os.environ.get("XITBNB_DEV", "0") == "1"   # dev-only, NEVER enable in production
AUTH_MAX_AGE = int(os.environ.get("AUTH_MAX_AGE", str(60 * 60 * 48)))

_admin_env = os.environ.get("ADMIN_IDS", "7260609132,8243824380")
ADMIN_IDS = {int(x) for x in re.split(r"[,\s]+", _admin_env.strip()) if x}
OWNER_CHAT_ID = int(os.environ.get("OWNER_CHAT_ID", "8243824380"))
PAYOUT_CHANNEL = os.environ.get("PAYOUT_CHANNEL", "@NexPlug01").strip()

SETTINGS = {}
NANO = db.NANO

MAX_PROOF_BYTES = 6 * 1024 * 1024
MAX_LOGO_BYTES = 3 * 1024 * 1024
PROOF_MIMES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "application/pdf": ".pdf"}
LOGO_MIMES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}

TIMEZONES = {"Africa/Lagos", "UTC", "Africa/Accra", "Africa/Nairobi", "Europe/London", "Asia/Dubai", "America/New_York"}

# 1x1 emerald PNG (default manifest icon when no custom logo is set)
DEFAULT_ICON_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d4944415478da63fccfe8ff7f000505fb02a7e6d1290000000049454e44ae426082")


def reload_settings():
    global SETTINGS
    SETTINGS = db.get_settings()


app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024


# --------------------------------------------------------------------------- #
#  Helpers
# --------------------------------------------------------------------------- #

def ok(payload=None, **kw):
    out = {"ok": True}
    if payload:
        out.update(payload)
    out.update(kw)
    return jsonify(out)


def err(message, code=400, error=None):
    return jsonify({"ok": False, "error": error or "error", "message": message}), code


def parse_bnb(value):
    """Strict decimal BNB string -> int nanoBNB. Returns None when invalid."""
    if value is None:
        return None
    s = str(value).strip()
    if not re.fullmatch(r"\d+(\.\d{1,9})?", s):
        return None
    whole, _, frac = s.partition(".")
    frac = (frac + "0" * 9)[:9]
    return int(whole) * NANO + (int(frac) if frac else 0)


def public_user(u):
    return {"id": u["telegram_id"], "username": u.get("username"), "first_name": u.get("first_name"),
            "last_name": u.get("last_name"), "balance_nano": u["balance_nano"],
            "total_earned_nano": u.get("total_earned_nano", 0),
            "total_withdrawn_nano": u.get("total_withdrawn_nano", 0),
            "wallet_address": u.get("wallet_address"), "status": u.get("status", "active"),
            "created_at": u.get("created_at")}


# --------------------------------------------------------------------------- #
#  Telegram Bot API (sync, server-side ONLY)
# --------------------------------------------------------------------------- #

def tg_api(method, **params):
    if not BOT_TOKEN:
        return {"ok": False, "error": "bot token not configured"}
    try:
        r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=params, timeout=12)
        return r.json()
    except Exception as e:
        log.warning("telegram api error %s: %s", method, e)
        return {"ok": False, "error": "telegram api unreachable"}


_member_cache = {}


def check_membership(user_id, chat_ref, fresh=False):
    """REAL membership check via Telegram Bot API. Returns (joined|None on API failure, raw)."""
    key = (int(user_id), str(chat_ref))
    if not fresh:
        hit = _member_cache.get(key)
        if hit and time.time() - hit[0] < 25:
            return hit[1], hit[2]
    res = tg_api("getChatMember", chat_id=chat_ref, user_id=int(user_id))
    if not res.get("ok"):
        _member_cache[key] = (time.time(), None, res)
        return None, res
    status = (res.get("result") or {}).get("status", "")
    joined = status in ("member", "administrator", "creator")
    _member_cache[key] = (time.time(), joined, res)
    return joined, res


def force_join_channels():
    """All mandatory channels (ALL must be joined)."""
    raw = SETTINGS.get("force_join_channels",
                       "@TGCRYPTOUPDATEZ,@CROWNOFFICIALS1,@TGCRYPTOUPDATEZZ")
    out, seen = [], set()
    for part in re.split(r"[,\s]+", raw or ""):
        part = part.strip().replace("https://t.me/", "").replace("http://t.me/", "")
        part = part.replace("t.me/", "").split("?")[0].strip().strip("/")
        if not part:
            continue
        if not part.startswith("@") and not part.startswith("-"):
            part = "@" + part
        if part not in seen:
            seen.add(part)
            out.append(part)
    return out


def force_join_state(user_id, fresh=False):
    """Checks EVERY required channel server-side. Never fakes success."""
    if SETTINGS.get("force_join_enabled", "1") != "1":
        return {"required": False, "joined": True, "channels": []}
    refs = force_join_channels()
    if not refs:
        return {"required": False, "joined": True, "channels": []}
    channels, missing, errors = [], [], []
    for ref in refs:
        joined, _raw = check_membership(user_id, ref, fresh=fresh)
        entry = {"ref": ref, "url": "https://t.me/" + ref.lstrip("@"),
                 "joined": joined if joined is not None else None}
        channels.append(entry)
        if joined is None:
            errors.append(ref)
        elif not joined:
            missing.append(ref)
    state = {"required": True,
             "joined": (not missing) and (not errors),
             "channels": channels, "missing": missing, "errors": errors}
    if errors:
        state["verify_error"] = ("Some channels could not be verified with Telegram "
                                 "right now. Please retry in a moment.")
    return state


def require_joined(user_id):
    st = force_join_state(user_id, fresh=False)
    return st.get("joined") is True


# --------------------------------------------------------------------------- #
#  Telegram Mini App initData validation (server-side, HMAC-SHA256)
# --------------------------------------------------------------------------- #

def validate_init_data(init_data):
    if not BOT_TOKEN or not init_data:
        return None
    try:
        pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True)
    except Exception:
        return None
    parsed = dict(pairs)
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        return None
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received_hash):
        return None
    try:
        auth_date = int(parsed.get("auth_date") or 0)
    except Exception:
        auth_date = 0
    if AUTH_MAX_AGE and auth_date and (time.time() - auth_date) > AUTH_MAX_AGE:
        return None
    if "user" in parsed:
        try:
            parsed["user"] = json.loads(parsed["user"])
        except Exception:
            return None
    return parsed


def get_auth():
    if DEV_MODE:
        dev = request.headers.get("X-Dev-User-Id")
        if dev:
            uid = int(dev)
            return {"tg": {"id": uid, "username": "dev" + str(uid)[-3:], "first_name": "Developer"},
                    "start_param": ""}
    parsed = validate_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if not parsed or not isinstance(parsed.get("user"), dict) or "id" not in parsed["user"]:
        return None
    return {"tg": parsed["user"], "start_param": parsed.get("start_param") or ""}


def require_auth(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        auth = get_auth()
        if not auth:
            return err("Session invalid or expired. Please reopen the app from Telegram.", 401, "unauthorized")
        uid = int(auth["tg"]["id"])
        user = db.get_user(uid)
        if not user:
            user, _ = db.upsert_telegram_user(auth["tg"])
        g.tg_user, g.user, g.start_param = auth["tg"], user, auth.get("start_param", "")
        g.is_admin = uid in ADMIN_IDS
        if user["status"] == "banned" and request.endpoint != "api_auth":
            return err("Your account has been banned.", 403, "banned")
        return f(*args, **kwargs)
    return wrapper


def require_admin(f):
    @wraps(f)
    @require_auth
    def wrapper(*args, **kwargs):
        if not g.is_admin:
            return err("Admin access required.", 403, "forbidden")
        return f(*args, **kwargs)
    return wrapper


def ensure_can_act():
    if g.user["status"] != "active":
        raise db.BizError("suspended", "Your account is suspended. Contact support.")
    if not require_joined(g.user["telegram_id"]):
        raise db.BizError("join_required", "You must join our channel to continue.")


# --------------------------------------------------------------------------- #
#  Withdrawal window (server-side Africa/Lagos clock)
# --------------------------------------------------------------------------- #

def _parse_hhmm(s, default):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", (s or "").strip())
    if not m:
        s = default
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    return int(m.group(1)) * 60 + int(m.group(2))


def withdrawal_window():
    tz_name = SETTINGS.get("withdrawal_timezone", "Africa/Lagos")
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("Africa/Lagos")
        tz_name = "Africa/Lagos"
    now_dt = datetime.now(tz)
    start_m = _parse_hhmm(SETTINGS.get("withdrawal_start", "17:00"), "17:00")
    end_m = _parse_hhmm(SETTINGS.get("withdrawal_end", "18:00"), "18:00")
    cur_m = now_dt.hour * 60 + now_dt.minute
    if start_m == end_m:
        within = False
    elif start_m < end_m:
        within = start_m <= cur_m < end_m
    else:
        within = cur_m >= start_m or cur_m < end_m
    enabled = SETTINGS.get("withdrawal_enabled", "1") == "1"
    def sec_till(target_m):
        delta = (target_m * 60) - (cur_m * 60 + now_dt.second)
        return delta % 86400
    secs = sec_till(end_m if (within and enabled) else start_m)
    return {"enabled": enabled, "open": bool(enabled and within), "timezone": tz_name,
            "start": SETTINGS.get("withdrawal_start", "17:00"),
            "end": SETTINGS.get("withdrawal_end", "18:00"),
            "seconds_until_change": secs, "local_time": now_dt.strftime("%H:%M")}


# --------------------------------------------------------------------------- #
#  Random input helpers
# --------------------------------------------------------------------------- #

def norm_tg_target(raw):
    raw = (raw or "").strip()
    raw = raw.replace("https://t.me/", "").replace("http://t.me/", "").replace("t.me/", "")
    raw = raw.split("?")[0].strip().strip("/")
    if raw and not raw.startswith("@") and not raw.startswith("-"):
        raw = "@" + raw
    return raw


def valid_wallet(addr):
    """Validate a public BNB Smart Chain (BEP20) EVM address."""
    addr = (addr or "").strip()
    return bool(re.fullmatch(r"0x[0-9a-fA-F]{40}", addr))


def read_upload(field, allowed, max_bytes):
    f = request.files.get(field)
    if not f:
        return None, "No file received."
    mime = (f.mimetype or "").lower()
    if mime not in allowed:
        return None, "Unsupported file type. Allowed: " + ", ".join(sorted({v.lstrip('.') for v in allowed.values()}))
    data = f.read(max_bytes + 1)
    if len(data) > max_bytes:
        return None, "File too large."
    name = os.path.basename(f.filename or ("proof" + allowed[mime]))[:120]
    return {"mime": mime, "data": data, "filename": name}, None


def mask_wallet(addr):
    if not addr:
        return ""
    a = str(addr)
    return a if len(a) <= 14 else a[:6] + "…" + a[-6:]


def bnb_str(nano):
    nano = int(nano)
    sign = "-" if nano < 0 else ""
    nano = abs(nano)
    whole, frac = nano // NANO, nano % NANO
    s = f"{whole}.{frac:09d}".rstrip("0").rstrip(".")
    return sign + s


# --------------------------------------------------------------------------- #
#  MINI APP (complete UI embedded here — no separate frontend files)
# --------------------------------------------------------------------------- #

MINI_APP_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover"/>
<meta name="theme-color" content="#0b0e11"/>
<title>XIT BNB — Complete tasks. Earn BNB.</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<script src="https://unpkg.com/lucide@0.469.0/dist/umd/lucide.min.js"></script>

<link rel="preconnect" href="https://fonts.googleapis.com"/>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800;900&display=swap" rel="stylesheet"/>
<style>
:root{
  --bg:#0b0e11; --bg2:#0e1216; --panel:#12171c; --panel2:#161d23; --panel3:#1b232b;
  --line:rgba(255,255,255,.07); --line2:rgba(255,255,255,.12);
  --txt:#eef2f5; --mut:#8a95a1; --mut2:#5c6672;
  --grn:#00e47c; --grn2:#00c76b; --grn-soft:rgba(0,228,124,.12); --grn-glow:rgba(0,228,124,.35);
  --red:#ff5f5f; --red-soft:rgba(255,95,95,.12); --amber:#ffb02e; --amber-soft:rgba(255,176,46,.12);
  --r:18px; --nav-h:66px; --sat:env(safe-area-inset-top,0px); --sab:env(safe-area-inset-bottom,0px);
}
*{margin:0;padding:0;box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html{height:100%;-webkit-text-size-adjust:100%}
body{min-height:100dvh;background:var(--bg);color:var(--txt);font-family:'Inter',system-ui,-apple-system,sans-serif;font-size:15px;line-height:1.45;overflow-x:hidden}
button,input,textarea,select{font:inherit;color:inherit}
button{border:0;background:none;cursor:pointer}
img{display:block;max-width:100%}
a{color:var(--grn);text-decoration:none}
::-webkit-scrollbar{width:0;height:0}
.i{width:20px;height:20px;stroke-width:2;flex:none}
.i.sm{width:16px;height:16px}.i.lg{width:24px;height:24px}
.hidden{display:none!important}
[hidden]{display:none!important}

/* ---- boot / gate ---- */
#boot{position:fixed;inset:0;background:var(--bg);display:flex;align-items:center;justify-content:center;z-index:200}
.boot-inner{text-align:center;padding:24px}
.boot-gem{width:84px;height:84px;margin:0 auto 18px;border-radius:26px;background:linear-gradient(145deg,#00e47c,#009960);display:flex;align-items:center;justify-content:center;font-weight:900;font-size:42px;color:#04140c;box-shadow:0 14px 44px var(--grn-glow);overflow:hidden}
.boot-gem img{width:100%;height:100%;object-fit:cover;border-radius:26px}
.boot-name{font-size:24px;font-weight:900;letter-spacing:3px}
.boot-tag{color:var(--mut);font-size:13px;margin:6px 0 22px}
.spinner{width:26px;height:26px;margin:0 auto;border-radius:50%;border:2.5px solid var(--line2);border-top-color:var(--grn);animation:spin .8s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
#gate{min-height:100dvh;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;padding:28px;gap:10px}
.gate-logo{width:78px;height:78px;border-radius:24px;background:linear-gradient(145deg,#00e47c,#009960);display:flex;align-items:center;justify-content:center;font-weight:900;font-size:38px;color:#04140c;box-shadow:0 12px 40px var(--grn-glow);margin-bottom:10px;overflow:hidden}
.gate-logo img{width:100%;height:100%;object-fit:cover}
.gate-brand{font-size:22px;font-weight:900;letter-spacing:2.5px}
.gate-sub{color:var(--mut);font-size:13.5px;max-width:290px}
.gate-actions{width:100%;max-width:300px;display:flex;flex-direction:column;gap:10px;margin-top:16px}
.gate-note{font-size:12px;color:var(--mut2);max-width:280px}

/* ---- layout ---- */
#topbar{position:fixed;top:0;left:0;right:0;z-index:60;padding:calc(var(--sat) + 10px) 16px 10px;display:flex;align-items:center;justify-content:space-between;background:linear-gradient(rgba(11,14,17,.92),rgba(11,14,17,.75));backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:10px}
.brand-logo{width:36px;height:36px;border-radius:12px;background:linear-gradient(145deg,#00e47c,#009960);display:flex;align-items:center;justify-content:center;font-weight:900;font-size:19px;color:#04140c;box-shadow:0 6px 20px var(--grn-glow);overflow:hidden}
.brand-logo img{width:100%;height:100%;object-fit:cover}
.brand-name{font-weight:900;letter-spacing:1.6px;font-size:15px}
.brand-sub{font-size:10px;color:var(--mut);letter-spacing:.4px;margin-top:-2px}
.iconbtn{position:relative;width:40px;height:40px;border-radius:13px;background:var(--panel);border:1px solid var(--line);display:flex;align-items:center;justify-content:center;color:var(--mut)}
.iconbtn:active{transform:scale(.94)}
.badge-dot{position:absolute;top:-4px;right:-4px;min-width:17px;height:17px;padding:0 4px;border-radius:9px;background:var(--red);color:#fff;font-size:10px;font-weight:800;display:flex;align-items:center;justify-content:center;border:2px solid var(--bg)}
#main{padding-top:calc(var(--sat) + 62px);padding-bottom:calc(var(--nav-h) + var(--sab) + 26px);min-height:100dvh}
#page-wrap{max-width:560px;margin:0 auto;width:100%}
.page{animation:fadeUp .32s cubic-bezier(.2,.8,.3,1)}
@keyframes fadeUp{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
.pad{padding:14px 16px 0}
.sec-title{display:flex;align-items:center;justify-content:space-between;margin:22px 16px 10px}
.sec-title h3{font-size:15.5px;font-weight:800;letter-spacing:.3px}
.sec-title span{font-size:12px;color:var(--mut)}
.linkbtn{font-size:12.5px;color:var(--grn);font-weight:700;display:flex;align-items:center;gap:3px}

/* ---- bottom nav ---- */
#bottomnav{position:fixed;bottom:0;left:0;right:0;z-index:70;height:calc(var(--nav-h) + var(--sab));padding:6px 8px calc(var(--sab) + 6px);display:flex;background:rgba(13,17,20,.9);backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);border-top:1px solid var(--line)}
.navit{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;color:var(--mut);font-size:10.5px;font-weight:700;border-radius:14px;position:relative}
.navit .i{width:21px;height:21px}
.navit.on{color:var(--grn)}
.navit.on::before{content:'';position:absolute;top:-7px;width:26px;height:3px;border-radius:2px;background:var(--grn);box-shadow:0 0 12px var(--grn-glow)}
.navit:active{transform:scale(.94)}
.nav-badge{position:absolute;top:4px;right:calc(50% - 20px);min-width:15px;height:15px;padding:0 4px;border-radius:8px;background:var(--red);color:#fff;font-size:9px;font-weight:800;display:flex;align-items:center;justify-content:center}

/* ---- generic cards/buttons ---- */
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r);padding:16px}
.card+.card{margin-top:12px}
.row{display:flex;align-items:center;gap:12px}
.grow{flex:1;min-width:0}
.mut{color:var(--mut)}.small{font-size:12.5px}.tiny{font-size:11px}
.btn{display:flex;align-items:center;justify-content:center;gap:8px;width:100%;padding:14px 16px;border-radius:15px;font-weight:800;font-size:14.5px;transition:transform .12s}
.btn:active{transform:scale(.975)}
.btn-grn{background:linear-gradient(135deg,#00e47c,#00b768);color:#03130b;box-shadow:0 8px 26px rgba(0,228,124,.28)}
.btn-grn:disabled{opacity:.45;box-shadow:none}
.btn-ghost{background:var(--panel2);border:1px solid var(--line2);color:var(--txt)}
.btn-red{background:var(--red-soft);color:var(--red);border:1px solid rgba(255,95,95,.25)}
.btn-amber{background:var(--amber-soft);color:var(--amber);border:1px solid rgba(255,176,46,.25)}
.btn.sm{padding:10px 14px;font-size:13px;width:auto;border-radius:12px}
.chip{display:inline-flex;align-items:center;gap:5px;padding:5px 10px;border-radius:999px;font-size:11.5px;font-weight:800;background:var(--panel2);border:1px solid var(--line);color:var(--mut)}
.chip.grn{background:var(--grn-soft);color:var(--grn);border-color:rgba(0,228,124,.25)}
.chip.red{background:var(--red-soft);color:var(--red);border-color:rgba(255,95,95,.25)}
.chip.amber{background:var(--amber-soft);color:var(--amber);border-color:rgba(255,176,46,.25)}
.input,textarea.input,select.input{width:100%;background:var(--bg2);border:1px solid var(--line2);border-radius:14px;padding:13px 14px;font-size:14.5px;outline:none}
.input:focus{border-color:var(--grn);box-shadow:0 0 0 3px rgba(0,228,124,.12)}
textarea.input{resize:vertical;min-height:80px}
label.lbl{display:block;font-size:12px;font-weight:700;color:var(--mut);margin:14px 0 7px;letter-spacing:.4px;text-transform:uppercase}
.empty{padding:34px 20px;text-align:center;color:var(--mut)}
.empty .eicon{width:58px;height:58px;margin:0 auto 12px;border-radius:19px;background:var(--panel2);border:1px solid var(--line);display:flex;align-items:center;justify-content:center;color:var(--mut2)}
.empty h4{color:var(--txt);font-size:15px;margin-bottom:4px}
.empty p{font-size:12.5px}
.sk{border-radius:var(--r);background:linear-gradient(100deg,var(--panel) 40%,var(--panel2) 50%,var(--panel) 60%);background-size:200% 100%;animation:shimmer 1.3s infinite linear}
@keyframes shimmer{to{background-position:-200% 0}}

/* ---- home ---- */
.hero{position:relative;margin:14px 16px 0;padding:22px 20px;border-radius:24px;overflow:hidden;background:radial-gradient(130% 170% at 85% -30%,rgba(0,228,124,.22),transparent 55%),radial-gradient(120% 160% at -10% 120%,rgba(0,228,124,.1),transparent 50%),linear-gradient(160deg,#131a16,#0e1411 60%,#0d1210);border:1px solid rgba(0,228,124,.18)}
.hero .hello{font-size:13px;color:var(--mut)}
.hero .bal{font-size:42px;font-weight:900;letter-spacing:-1px;margin-top:6px;display:flex;align-items:baseline;gap:8px}
.hero .bal span{font-size:19px;color:var(--grn);font-weight:800}
.hero .earned{display:flex;align-items:center;gap:7px;margin-top:10px;font-size:12.5px;color:var(--mut)}
.hero .earned b{color:var(--grn)}
.hero .flame{position:absolute;top:18px;right:18px;display:flex;align-items:center;gap:5px;padding:7px 11px;border-radius:999px;background:rgba(0,0,0,.3);border:1px solid rgba(255,176,46,.3);color:var(--amber);font-size:12px;font-weight:800}
.greet{padding:16px 16px 0}
.greet h2{font-size:21px;font-weight:900;letter-spacing:-.3px}
.greet p{color:var(--mut);font-size:13px;margin-top:2px}
.statgrid{display:grid;grid-template-columns:1fr 1fr;gap:10px;padding:14px 16px 0}
.stat{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:13px 14px}
.stat .ic{width:32px;height:32px;border-radius:10px;background:var(--grn-soft);color:var(--grn);display:flex;align-items:center;justify-content:center;margin-bottom:9px}
.stat .v{font-size:19px;font-weight:900}
.stat .l{font-size:11px;color:var(--mut);margin-top:1px}
.qgrid{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;padding:14px 16px 0}
.qa{display:flex;flex-direction:column;align-items:center;gap:7px;font-size:10.5px;font-weight:700;color:var(--mut)}
.qa .qic{width:52px;height:52px;border-radius:18px;background:var(--panel);border:1px solid var(--line);display:flex;align-items:center;justify-content:center;color:var(--grn);position:relative}
.qa:active .qic{transform:scale(.93)}
.qa .qic .dot{position:absolute;top:-3px;right:-3px;width:11px;height:11px;border-radius:50%;background:var(--grn);border:2.5px solid var(--bg)}
.ann{border-left:3px solid var(--grn)}
.ann h4{font-size:14.5px;display:flex;gap:8px;align-items:center}
.ann p{color:var(--mut);font-size:13px;margin-top:4px;white-space:pre-wrap}
.act{display:flex;align-items:center;gap:12px;padding:12px 0;border-bottom:1px solid var(--line)}
.act:last-child{border-bottom:0}
.act .aic{width:38px;height:38px;border-radius:13px;display:flex;align-items:center;justify-content:center;flex:none}
.act .amt{font-weight:900;font-size:14.5px}
.pos{color:var(--grn)}.neg{color:var(--red)}

/* ---- tasks ---- */
.filters{display:flex;gap:8px;overflow-x:auto;padding:14px 16px 4px;-webkit-overflow-scrolling:touch}
.fbtn{flex:none;padding:9px 15px;border-radius:999px;background:var(--panel);border:1px solid var(--line);color:var(--mut);font-size:12.5px;font-weight:800;display:flex;align-items:center;gap:6px}
.fbtn.on{background:var(--grn-soft);color:var(--grn);border-color:rgba(0,228,124,.35)}
.task{margin:12px 16px 0;background:var(--panel);border:1px solid var(--line);border-radius:20px;padding:16px}
.task .thead{display:flex;gap:12px;align-items:flex-start}
.task .tic{width:44px;height:44px;border-radius:15px;display:flex;align-items:center;justify-content:center;flex:none;background:var(--panel2);color:var(--mut);border:1px solid var(--line)}
.task .tic.tg{background:var(--grn-soft);color:var(--grn);border-color:rgba(0,228,124,.22)}
.task h4{font-size:15.5px;font-weight:800}
.task .desc{color:var(--mut);font-size:12.5px;margin-top:3px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.reward{margin-left:auto;text-align:right;flex:none}
.reward b{color:var(--grn);font-size:16px;font-weight:900;display:block}
.reward span{font-size:10px;color:var(--mut);font-weight:700;letter-spacing:.5px}
.tmeta{display:flex;flex-wrap:wrap;gap:6px;margin-top:12px}
.progress{height:6px;border-radius:3px;background:var(--panel2);margin-top:12px;overflow:hidden}
.progress i{display:block;height:100%;border-radius:3px;background:linear-gradient(90deg,#00e47c,#00b768)}
.tactions{display:flex;gap:9px;margin-top:14px}

/* ---- wallet ---- */
.wbal{margin:14px 16px 0;padding:20px;border-radius:22px;background:radial-gradient(120% 160% at 90% -20%,rgba(0,228,124,.18),transparent 55%),linear-gradient(160deg,#131a16,#0e1411);border:1px solid rgba(0,228,124,.16)}
.wbal .v{font-size:36px;font-weight:900;letter-spacing:-.5px;display:flex;align-items:baseline;gap:7px}
.wbal .v span{font-size:17px;color:var(--grn)}
.winfo{font-size:12px;padding:9px 12px;border-radius:12px;background:var(--panel2);border:1px solid var(--line);color:var(--mut);display:flex;gap:8px;align-items:center;margin-top:10px}
.winfo.grn{color:var(--grn);background:var(--grn-soft);border-color:rgba(0,228,124,.25)}
.winfo.red{color:var(--red);background:var(--red-soft);border-color:rgba(255,95,95,.25)}
.winfo.amber{color:var(--amber);background:var(--amber-soft);border-color:rgba(255,176,46,.25)}
.addr{display:flex;align-items:center;gap:10px;background:var(--bg2);border:1px solid var(--line2);padding:11px 13px;border-radius:13px;margin-top:10px}
.addr code{font-size:13px;word-break:break-all;flex:1;color:var(--grn)}
.wdrow{display:flex;align-items:center;gap:12px;padding:13px 0;border-bottom:1px solid var(--line)}
.wdrow:last-child{border-bottom:0}

/* ---- receipts ---- */
.receipt{background:linear-gradient(170deg,#12181c,#0e1317);border:1px solid var(--line2);border-radius:20px;padding:20px;position:relative;overflow:hidden}
.receipt::before{content:'';position:absolute;top:0;left:0;right:0;height:3px;background:linear-gradient(90deg,#00e47c,transparent)}
.receipt .rhead{text-align:center;padding-bottom:14px;border-bottom:1px dashed var(--line2);margin-bottom:14px}
.receipt .rlogo{width:48px;height:48px;border-radius:15px;margin:0 auto 9px;background:linear-gradient(145deg,#00e47c,#009960);display:flex;align-items:center;justify-content:center;font-weight:900;font-size:23px;color:#04140c;overflow:hidden}
.receipt .rlogo img{width:100%;height:100%;object-fit:cover}
.receipt h3{font-size:16px;font-weight:900;letter-spacing:1.2px}
.receipt .rsub{font-size:10.5px;color:var(--mut);letter-spacing:2px;margin-top:2px}
.rrow{display:flex;justify-content:space-between;gap:12px;padding:7px 0;font-size:13px}
.rrow span{color:var(--mut)}
.rrow b{font-weight:700;text-align:right;word-break:break-all}
.rtotal{border-top:1px dashed var(--line2);margin-top:8px;padding-top:12px}
.rtotal b{color:var(--grn);font-size:17px;font-weight:900}

/* ---- referrals ---- */
.reflink{display:flex;gap:8px;align-items:center;background:var(--bg2);border:1px dashed rgba(0,228,124,.4);border-radius:14px;padding:12px 13px;margin-top:12px}
.reflink code{font-size:12px;color:var(--grn);flex:1;word-break:break-all}

/* ---- more / lists ---- */
.mrow{display:flex;align-items:center;gap:13px;width:100%;padding:15px 16px;background:none;border-bottom:1px solid var(--line);text-align:left}
.mrow:last-child{border-bottom:0}
.mrow .mic{width:38px;height:38px;border-radius:13px;background:var(--panel2);border:1px solid var(--line);display:flex;align-items:center;justify-content:center;color:var(--grn);flex:none}
.mrow h4{font-size:14.5px;font-weight:700}
.mrow p{font-size:11.5px;color:var(--mut)}
.mgroup{margin:12px 16px 0;background:var(--panel);border:1px solid var(--line);border-radius:18px;overflow:hidden}
.pcard{display:flex;align-items:center;gap:14px;justify-content:center;flex-direction:column;text-align:center;padding:22px 16px}
.avatar{width:66px;height:66px;border-radius:22px;background:var(--grn-soft);color:var(--grn);display:flex;align-items:center;justify-content:center;font-weight:900;font-size:26px;border:1px solid rgba(0,228,124,.3)}

/* ---- chat ---- */
.chat{display:flex;flex-direction:column;gap:10px;padding:14px 16px 90px}
.bubble{max-width:80%;padding:11px 14px;border-radius:17px;font-size:14px;white-space:pre-wrap;word-break:break-word}
.bubble.me{align-self:flex-end;background:linear-gradient(135deg,#00e47c,#00b768);color:#03130b;border-bottom-right-radius:5px}
.bubble.them{align-self:flex-start;background:var(--panel2);border:1px solid var(--line);border-bottom-left-radius:5px}
.bubble .t{display:block;font-size:9.5px;opacity:.65;margin-top:4px}
.composer{position:fixed;left:0;right:0;bottom:calc(var(--nav-h) + var(--sab));z-index:65;display:flex;gap:9px;padding:10px 14px;background:rgba(13,17,20,.94);backdrop-filter:blur(16px);border-top:1px solid var(--line)}
.composer .input{flex:1;border-radius:14px;padding:12px 14px}
.sendbtn{width:46px;height:46px;border-radius:14px;background:linear-gradient(135deg,#00e47c,#00b768);color:#03130b;display:flex;align-items:center;justify-content:center;flex:none}
.sendbtn:active{transform:scale(.93)}

/* ---- modal / toast ---- */
#modal-root{position:fixed;inset:0;z-index:120;display:none}
#modal-root.open{display:block}
.mback{position:absolute;inset:0;background:rgba(0,0,0,.66);backdrop-filter:blur(4px);animation:fadeIn .2s}
.msheet{position:absolute;left:0;right:0;bottom:0;max-width:560px;margin:0 auto;background:var(--bg2);border:1px solid var(--line2);border-bottom:0;border-radius:24px 24px 0 0;max-height:88dvh;overflow-y:auto;padding:20px 18px calc(var(--sab) + 20px);animation:slideUp .3s cubic-bezier(.2,.8,.3,1)}
@keyframes slideUp{from{transform:translateY(40px);opacity:0}to{transform:none;opacity:1}}
@keyframes fadeIn{from{opacity:0}}
.mgrab{width:42px;height:4.5px;border-radius:3px;background:var(--line2);margin:0 auto 16px}
.mtitle{font-size:17px;font-weight:900;margin-bottom:4px}
.msub{color:var(--mut);font-size:13px;margin-bottom:16px}
.mbtns{display:flex;gap:10px;margin-top:18px}
.filepick{display:flex;align-items:center;gap:10px;border:1.5px dashed var(--line2);border-radius:14px;padding:13px;color:var(--mut);width:100%;font-size:13.5px;font-weight:600;justify-content:center}
#toast-root{position:fixed;top:calc(var(--sat) + 12px);left:16px;right:16px;z-index:200;display:flex;flex-direction:column;gap:8px;pointer-events:none}
.toast{display:flex;align-items:center;gap:10px;background:#16201b;border:1px solid rgba(0,228,124,.4);border-radius:15px;padding:12px 14px;font-size:13.5px;font-weight:700;animation:slideUp .3s;box-shadow:0 10px 30px rgba(0,0,0,.5)}
.toast.err{background:#221315;border-color:rgba(255,95,95,.4)}
.toast .i{flex:none}
.toast.grn .i{color:var(--grn)}.toast.err .i{color:var(--red)}

/* ---- admin ---- */
.agrid{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;padding:14px 16px 0}
.acell{display:flex;flex-direction:column;align-items:center;gap:8px;background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:15px 8px;font-size:11px;font-weight:700;color:var(--mut);text-align:center;position:relative}
.acell .i{color:var(--grn)}
.acell:active{transform:scale(.95)}
.acell .cbadge{position:absolute;top:7px;right:9px;min-width:16px;height:16px;padding:0 4px;border-radius:8px;background:var(--red);color:#fff;font-size:9.5px;font-weight:800;display:flex;align-items:center;justify-content:center}
.backrow{display:flex;align-items:center;gap:10px;padding:14px 16px 0}
.backrow h2{font-size:18px;font-weight:900}
.tgl{width:46px;height:27px;border-radius:999px;background:var(--panel3);border:1px solid var(--line2);position:relative;flex:none;transition:.2s}
.tgl::after{content:'';position:absolute;top:2.5px;left:3px;width:20px;height:20px;border-radius:50%;background:var(--mut);transition:.2s}
.tgl.on{background:rgba(0,228,124,.3);border-color:rgba(0,228,124,.5)}
.tgl.on::after{left:21px;background:var(--grn)}
.proofview{width:100%;border-radius:14px;border:1px solid var(--line);margin-top:10px}
@media (min-width:560px){#bottomnav{max-width:560px;left:50%;transform:translateX(-50%);border-radius:20px 20px 0 0}#topbar{max-width:560px;left:50%;transform:translateX(-50%)}}
/* XIT BNB palette v2 (#0F1115 / #171A20 / #F5F5F5 / #A7ADB8 / #B8FF5A / #292D35) */
:root{--bg:#0f1115;--bg2:#13161c;--panel:#171a20;--panel2:#1d2129;--panel3:#292d35;--txt:#f5f5f5;--mut:#a7adb8;--mut2:#6b7280;--grn:#b8ff5a;--grn2:#93e33f;--grn-soft:rgba(184,255,90,.12);--grn-glow:rgba(184,255,90,.30)}
body{background:var(--bg)}
#topbar{background:linear-gradient(rgba(15,17,21,.93),rgba(15,17,21,.78))}
#bottomnav{background:rgba(15,17,21,.93)}
.boot-gem,.gate-logo,.brand-logo,.rlogo{background:linear-gradient(145deg,#b8ff5a,#79c620)}
.btn-grn{background:linear-gradient(135deg,#b8ff5a,#8fdc3b);box-shadow:0 8px 26px rgba(184,255,90,.25);color:#0c1206}
.sendbtn{background:linear-gradient(135deg,#b8ff5a,#8fdc3b);color:#0c1206}
.hero{background:radial-gradient(130% 170% at 85% -30%,rgba(184,255,90,.18),transparent 55%),radial-gradient(120% 160% at -10% 120%,rgba(184,255,90,.09),transparent 50%),linear-gradient(160deg,#181d13,#13170f 60%,#11140d);border-color:rgba(184,255,90,.2)}
.wbal{background:radial-gradient(120% 160% at 90% -20%,rgba(184,255,90,.14),transparent 55%),linear-gradient(160deg,#181d13,#13170f);border-color:rgba(184,255,90,.18)}
.progress i{background:linear-gradient(90deg,#b8ff5a,#8fdc3b)}
.receipt::before{background:linear-gradient(90deg,#b8ff5a,transparent)}
.bubble.me{background:linear-gradient(135deg,#b8ff5a,#8fdc3b);color:#0c1206}
.chip.grn,.tgl.on,.reflink,.avatar,.toast.grn{border-color:rgba(184,255,90,.4)}
.tgl.on{background:rgba(184,255,90,.25)}
.task .tic.tg,.fbtn.on,.task .tic.tg{border-color:rgba(184,255,90,.3)}
.winfo.grn{border-color:rgba(184,255,90,.25)}
.input:focus{box-shadow:0 0 0 3px rgba(184,255,90,.12)}
.toast{background:#1a2214;border-color:rgba(184,255,90,.4)}
.composer{background:rgba(15,17,21,.94)}
.actbtn{background:none;border:0;color:inherit;font:inherit;width:100%;cursor:pointer;text-align:left}
.fjlist{width:100%;max-width:330px;display:flex;flex-direction:column;gap:10px;margin-top:8px}
.fjrow{display:flex;align-items:center;gap:11px;background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:12px 13px;text-align:left}
.fjrow .fic{width:40px;height:40px;border-radius:13px;background:var(--grn-soft);color:var(--grn);display:flex;align-items:center;justify-content:center;flex:none}
.fjrow b{font-size:13px;display:block;word-break:break-all}
.fjrow .fstat{font-size:11px;font-weight:700;display:block;margin-top:2px}
</style>
</head>
<body>
<div id="boot"><div class="boot-inner"><div class="boot-gem">U</div><div class="boot-name">XIT BNB</div><div class="boot-tag">Complete tasks. Earn BNB.</div><div class="spinner"></div></div></div>
<div id="gate" hidden></div>
<header id="topbar" hidden></header>
<main id="main" hidden><div id="page-wrap"></div></main>
<nav id="bottomnav" hidden></nav>
<div id="modal-root"></div>
<div id="toast-root"></div>
<audio id="xen-bg-music" src="/music.mp3" loop preload="auto" playsinline></audio>
<button id="xen-music-toggle" type="button" aria-label="Play background music" title="Play music" style="position:fixed;right:16px;bottom:92px;z-index:9999;width:44px;height:44px;border:1px solid rgba(184,255,90,.45);border-radius:50%;background:#171a20;color:#b8ff5a;font-size:19px;box-shadow:0 4px 18px #0008;cursor:pointer">♫</button>
<script>
(()=>{
  const audio=document.getElementById('xen-bg-music');
  const button=document.getElementById('xen-music-toggle');
  if(!audio||!button)return;
  const paint=()=>{
    const playing=!audio.paused;
    button.textContent=playing?'Ⅱ':'♫';
    button.title=playing?'Pause music':'Play music';
    button.setAttribute('aria-label',button.title);
  };
  const start=()=>audio.play().then(paint).catch(paint);
  button.addEventListener('click',()=>{
    if(audio.paused)start();else{audio.pause();paint();}
  });
  audio.addEventListener('play',paint);
  audio.addEventListener('pause',paint);
  document.addEventListener('DOMContentLoaded',start,{once:true});
  if(document.readyState!=='loading')start();
})();
</script>
<script>
window.__CFG__ = /*__CFG__*/{};
/*__APP_JS_1__*/
(()=>{ "use strict";
const $=s=>document.querySelector(s), $$=s=>[...document.querySelectorAll(s)];
const tg=window.Telegram?window.Telegram.WebApp:null;
const INIT=tg?(tg.initData||""):"";
// Set only by the bot's /admin WebApp button. This is not authorization;
// the server independently verifies Telegram initData and ADMIN_IDS.
const ADMIN_LAUNCH=new URLSearchParams(window.location.search).get("admin")==="1";
const CFG=Object.assign({name:"XIT BNB",tagline:"Complete tasks. Earn BNB.",supportUrl:"",promoteUrl:"",channelUrl:"",logoV:""},window.__CFG__||{});
const NANO=1000000000n;
const S={user:null,admin:false,page:"",tasks:[],filter:"all",started:{},unread:0,badges:{},
  wallet:null,walletData:null,timers:[],supConv:null,supIdFor:0};

/* ---------- utils ---------- */
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const bnb=(n,d)=>{n=BigInt(n??0);const neg=n<0n;if(neg)n=-n;const w=n/NANO;let f=(n%NANO).toString().padStart(9,"0");f=d?f.slice(0,d):f;f=f.replace(/0+$/,"");return(neg?"-":"")+w.toString()+(f?"."+f:"")};
const bnbI=n=>{n=BigInt(n??0);const w=n/NANO,f=n%NANO;return w.toString()+(f?".":"")};
const fmtT=iso=>{if(!iso)return"—";const d=new Date(iso);return d.toLocaleString(undefined,{month:"short",day:"numeric",hour:"2-digit",minute:"2-digit"})};
const fmtD=iso=>{if(!iso)return"—";return new Date(iso).toLocaleDateString(undefined,{year:"numeric",month:"short",day:"numeric"})};
const ic=(n,cls)=>`<i data-lucide="${n}" class="i ${cls||""}"></i>`;
const icons=()=>{if(window.lucide)lucide.createIcons()};
const logoImg=(cls)=>`<img src="/logo${CFG.logoV?"?v="+encodeURIComponent(CFG.logoV):""}" alt="" onerror="this.parentNode.textContent='U'"/>`;
function toast(msg,okn=true){const t=document.createElement("div");t.className="toast "+(okn?"grn":"err");
  t.innerHTML=ic(okn?"circle-check":"circle-alert","sm")+`<span>${esc(msg)}</span>`;$("#toast-root").appendChild(t);icons();
  setTimeout(()=>{t.style.opacity="0";t.style.transition="opacity .3s";setTimeout(()=>t.remove(),320)},3200)}
function openModal(html){const r=$("#modal-root");r.innerHTML=`<div class="mback" data-act="close-modal"></div><div class="msheet"><div class="mgrab"></div>${html}</div>`;r.classList.add("open");document.body.style.overflow="hidden";icons()}
function closeModal(){$("#modal-root").classList.remove("open");$("#modal-root").innerHTML="";document.body.style.overflow=""}
function openLink(url){if(!url)return;try{if(/^https?:\/\/t\.me\//.test(url)&&tg&&tg.openTelegramLink){tg.openTelegramLink(url);return}if(tg&&tg.openLink){tg.openLink(url);return}}catch(e){}window.open(url,"_blank")}
function copyText(t,msg){(navigator.clipboard?navigator.clipboard.writeText(t):Promise.reject()).then(()=>toast(msg||"Copied")).catch(()=>{const ta=document.createElement("textarea");ta.value=t;document.body.appendChild(ta);ta.select();try{document.execCommand("copy");toast(msg||"Copied")}catch(e){toast("Copy failed",false)}ta.remove()})}
const empty=(icon,t,p)=>`<div class="empty"><div class="eicon">${ic(icon,"lg")}</div><h4>${esc(t)}</h4><p>${esc(p)}</p></div>`;
const skel=(n,h)=>Array.from({length:n},()=>`<div class="sk" style="height:${h||86}px;margin:12px 16px 0"></div>`).join("");

/* ---------- api ---------- */
async function api(path,opts={}){
  const headers={"X-Telegram-Init-Data":INIT};
  if(!INIT)headers["X-Dev-User-Id"]=localStorage.utdev||"7544237615"; // ignored by server unless XITBNB_DEV=1
  if(opts.json!==undefined){headers["Content-Type"]="application/json";opts.body=JSON.stringify(opts.json);delete opts.json}
  let res;
  try{res=await fetch(path,{...opts,headers:{...headers,...(opts.headers||{})}})}
  catch(netErr){throw Object.assign(new Error("Network error — the server could not be reached. Check your connection and reopen the app."),{code:"network"})}
  let data=null;try{data=await res.json()}catch(e){}
  if(res.status===401){showGate("session");throw Object.assign(new Error("unauthorized"),{code:"unauthorized"})}
  if(!res.ok||!data||data.ok===false){const m=(data&&data.message)||("Request failed ("+res.status+"). Please retry.");throw Object.assign(new Error(m),{code:data&&data.error,data})}
  return data}

/* ---------- gates ---------- */
function hideBoot(){$("#boot").style.display="none"}
function showGate(kind,data){
  hideBoot();closeModal();
  $("#topbar").hidden=true;$("#main").hidden=true;$("#bottomnav").hidden=true;
  const g=$("#gate");g.hidden=false;
  const brand=`<div class="gate-logo">${logoImg()}</div><div class="gate-brand">XIT BNB</div><div class="gate-sub">${esc(CFG.tagline)}</div>`;
  if(kind==="telegram")g.innerHTML=`${brand}<div class="gate-actions"><button class="btn btn-grn" data-act="gate-tg">${ic("send")} OPEN IN TELEGRAM</button></div><div class="gate-note">This Mini App runs inside Telegram. Open it from the XIT BNB bot to continue.</div>`;
  else if(kind==="session")g.innerHTML=`${brand}<div class="gate-sub">Your session expired or could not be verified.</div><div class="gate-actions"><button class="btn btn-ghost" data-act="gate-reopen">${ic("refresh-cw")} REOPEN / RETRY</button></div><div class="gate-note">Close and reopen the app from Telegram if this keeps happening.</div>`;
  else if(kind==="banned")g.innerHTML=`${brand}<div class="eicon" style="margin:10px auto;color:var(--red)">${ic("ban","lg")}</div><div class="gate-brand" style="font-size:17px">ACCOUNT BANNED</div><div class="gate-sub">Your account has been banned. If you believe this is a mistake, contact support.</div><div class="gate-actions"><button class="btn btn-ghost" data-act="open" data-url="${esc(CFG.supportUrl)}">${ic("headphones")} CONTACT SUPPORT</button></div>`;
  else if(kind==="forcejoin"){const chs=(data&&data.channels)||[];g.innerHTML=`${brand}
    <div class="gate-sub" style="max-width:310px">Join all <b style="color:var(--txt)">${chs.length||3}</b> official channels to unlock the app. Membership is verified securely with Telegram.</div>
    <div class="fjlist">${chs.map(c=>{const st=c.joined===true?["✓ Joined","pos"]:c.joined===false?["✕ Join required",""]:["Verification failed — retry","amber"];
      return `<div class="fjrow"><div class="fic">${ic("send")}</div>
      <div class="grow"><b>${esc(c.ref)}</b><span class="fstat ${st[1]}" ${st[1]==="amber"?"style=\"color:var(--amber)\"":st[1]===""?"style=\"color:var(--red)\"":""}>${st[0]}</span></div>
      <button class="btn ${c.joined===true?"btn-ghost":"btn-grn"} sm" style="flex:none" data-act="open" data-url="${esc(c.url)}">${c.joined===true?"OPEN":"JOIN"}</button></div>`}).join("")}</div>
    ${data&&data.verify_error?`<div class="winfo amber" style="max-width:330px">${ic("triangle-alert","sm")} ${esc(data.verify_error)}</div>`:""}
    <div class="gate-actions" style="max-width:330px"><button class="btn btn-grn" data-act="gate-verify">${ic("shield-check")} VERIFY MEMBERSHIP</button></div>
    <div class="gate-note">All channels are required. VERIFY checks every channel again with Telegram.</div>`}
  icons()}

/* ---------- auth / boot ---------- */
async function boot(){
  setTimeout(()=>{try{const b=$("#boot");if(b&&b.style.display!=="none"){hideBoot();showGate("session")}}catch(x){}},20000);
  try{tg&&tg.ready();tg&&tg.expand();tg&&tg.setHeaderColor("#0f1115");tg&&tg.setBackgroundColor("#0f1115");tg&&tg.setBottomBarColor("#0f1115")}catch(e){}
  let a;
  try{a=await api("/api/auth",{method:"POST",json:{}})}
  catch(e){hideBoot();if(e.code!=="unauthorized")showGate("session");return}
  S.user=a.user;S.admin=!!a.is_admin;S.unread=a.unread_notifications||0;S.badges=a.admin_badges||{};
  S.streak=a.streak;S.bonusActive=!!a.bonus_active;
  hideBoot();
  if(a.user.status==="banned"){showGate("banned");return}
  // Admins opening from /admin go straight to the Admin Dashboard.
  // A normal user cannot gain admin access by adding ?admin=1 to the URL.
  if(ADMIN_LAUNCH&&S.admin){startApp("admin");return}
  const fj=a.force_join||{};
  if(fj.required&&!fj.joined){showGate("forcejoin",fj);return}
  startApp()}
async function verifyJoin(){
  try{await api("/api/force-join/verify",{method:"POST",json:{}});toast("All channels verified — welcome in");boot()}
  catch(e){toast(e.message,false);
    const fj=(e.data&&e.data.force_join)||null;
    if(fj){showGate("forcejoin",fj);return}
    const r=await api("/api/auth",{method:"POST",json:{}}).catch(()=>null);
    if(r&&r.force_join)showGate("forcejoin",r.force_join)}}

/* ---------- chrome ---------- */
const NAVI=[["home","house","Home"],["tasks","list-checks","Tasks"],["wallet","wallet","Wallet"],["refs","users","Referrals"],["more","layout-grid","More"],["admin","crown","Admin"]];
function startApp(initialPage="home"){
  hideBoot();closeModal();
  const tb=$("#topbar");tb.hidden=false;
  tb.innerHTML=`<div class="brand"><div class="brand-logo">${logoImg()}</div><div><div class="brand-name">XIT BNB</div><div class="brand-sub">${esc(CFG.tagline)}</div></div></div>
    <button class="iconbtn" data-act="nav" data-p="notif">${ic("bell")}${S.unread?`<span class="badge-dot">${S.unread>9?"9+":S.unread}</span>`:""}</button>`;
  const nav=$("#bottomnav");nav.hidden=false;
  nav.innerHTML=NAVI.filter(n=>n[0]!=="admin"||S.admin).map(n=>`<button class="navit" data-act="nav" data-p="${n[0]}" id="nav-${n[0]}">${ic(n[1])}<span>${n[2]}</span>${n[0]==="admin"&&totalBadge()?`<span class="nav-badge">${totalBadge()}</span>`:""}</button>`).join("");
  $("#main").hidden=false;
  icons();navTo(initialPage)}
function totalBadge(){return(S.badges.submissions||0)+(S.badges.withdrawals||0)+(S.badges.support||0)}
function refreshNav(){Object.values(NAVI).forEach?.(()=>{});NAVI.forEach(n=>{const b=$("#nav-"+n[0]);if(b)b.classList.toggle("on",S.page===n[0])})}
function clearTimers(){S.timers.forEach(clearInterval);S.timers=[]}
async function navTo(p,arg){
  clearTimers();S.page=p;S.arg=arg;refreshNav();window.scrollTo(0,0);
  const w=$("#page-wrap");const fn=PAGES[p]||PAGES.home;w.innerHTML=skel(3);icons();
  try{w.innerHTML=await fn(arg);icons();const af=PAGES_AFTER[p];af&&af()}catch(e){if(e.code==="unauthorized")return;w.innerHTML=`<div class="pad"><div class="card" style="margin:14px 16px 0">${empty("triangle-alert","Something went wrong",e.message||"The page could not be loaded.")}</div><div style="padding:14px 16px 0"><button class="btn btn-ghost" data-act="reload-page">${ic("refresh-cw")} TRY AGAIN</button></div></div>`;icons()}}

/* ---------- shared bits ---------- */
const TMETA={telegram_channel:{l:"Telegram Channel",i:"send",tg:1},telegram_group:{l:"Telegram Group",i:"users",tg:1},whatsapp:{l:"WhatsApp",i:"message-circle"},website:{l:"Website",i:"globe"},social_media:{l:"Social Media",i:"at-sign"},custom_proof:{l:"Custom Proof",i:"camera"}};
function taskCard(t){
  const m=TMETA[t.type]||TMETA.custom_proof;const pct=t.max_completions?Math.min(100,Math.round(100*t.current_completions/t.max_completions)):0;
  const sub=t.submission;let cta="";
  if(t.completed)cta=`<button class="btn btn-ghost" disabled>${ic("badge-check")} COMPLETED</button>`;
  else if(t.full)cta=`<button class="btn btn-ghost" disabled>${ic("circle-x")} SLOTS FULL</button>`;
  else if(sub&&sub.status==="pending")cta=`<button class="btn btn-amber" disabled>${ic("hourglass")} PROOF IN REVIEW</button>`;
  else if(sub&&sub.status==="rejected")cta=`<button class="btn btn-grn" data-act="proof-sheet" data-id="${t.id}">${ic("upload")} RE-SUBMIT PROOF</button>`;
  else if(t.verification_method==="telegram"){
    cta=S.started[t.id]?`<button class="btn btn-ghost" data-act="task-open" data-id="${t.id}">${ic("external-link")} OPEN AGAIN</button><button class="btn btn-grn" data-act="task-verify" data-id="${t.id}">${ic("shield-check")} VERIFY</button>`
      :`<button class="btn btn-grn" data-act="task-start" data-id="${t.id}">${ic("play")} START TASK</button>`}
  else cta=(t.url?`<button class="btn btn-ghost" data-act="task-open" data-id="${t.id}">${ic("external-link")} OPEN</button>`:"")+`<button class="btn btn-grn" data-act="proof-sheet" data-id="${t.id}">${ic("camera")} SUBMIT PROOF</button>`;
  return `<div class="task">
    <div class="thead" data-act="taskd-open" data-id="${t.id}" style="cursor:pointer"><div class="tic${m.tg?" tg":""}">${ic(m.i)}</div>
      <div class="grow"><h4>${esc(t.title)}</h4>${t.description?`<div class="desc">${esc(t.description)}</div>`:""}</div>
      <div class="reward"><b>+${bnb(t.reward_nano)}</b><span>BNB</span></div></div>
    <div class="tmeta"><span class="chip">${ic(m.i,"sm")} ${m.l}</span>
      ${t.max_completions?`<span class="chip">${ic("users","sm")} ${t.max_completions-t.current_completions} left</span>`:""}
      ${t.expires_at?`<span class="chip amber">${ic("timer","sm")} Ends ${fmtT(t.expires_at)}</span>`:""}
      ${sub&&sub.status==="rejected"?`<span class="chip red">${ic("circle-x","sm")} Rejected</span>`:""}</div>
    ${sub&&sub.status==="rejected"&&sub.reason?`<div class="winfo red">${ic("circle-alert","sm")} ${esc(sub.reason)}</div>`:""}
    ${t.max_completions?`<div class="progress"><i style="width:${pct}%"></i></div>`:""}
    <div class="tactions">${cta}</div></div>`}

const TXMETA={TASK_REWARD:{i:"circle-check",c:"grn"},REFERRAL_REWARD:{i:"users",c:"grn"},BONUS:{i:"gift",c:"grn"},MANUAL_CREDIT:{i:"circle-plus",c:"grn"},MANUAL_DEBIT:{i:"circle-minus",c:"red"},WITHDRAWAL_HOLD:{i:"hourglass",c:"amber"},WITHDRAWAL_PAID:{i:"send",c:"grn"},WITHDRAWAL_REJECTED:{i:"rotate-ccw",c:"amber"},MEMBERSHIP_REVERSAL:{i:"undo-2",c:"red"},OTHER:{i:"activity",c:"grn"}};
const TXNAME={TASK_REWARD:"Task reward",REFERRAL_REWARD:"Referral reward",BONUS:"Daily bonus",MANUAL_CREDIT:"Manual credit",MANUAL_DEBIT:"Manual debit",WITHDRAWAL_HOLD:"Withdrawal hold",WITHDRAWAL_PAID:"Withdrawal paid",WITHDRAWAL_REJECTED:"Withdrawal refunded",MEMBERSHIP_REVERSAL:"Membership reversal",OTHER:"Transaction"};
function txRow(x){const m=TXMETA[x.type]||TXMETA.OTHER;const pos=BigInt(x.amount_nano)>0n;
  let desc="";try{const mt=x.meta?JSON.parse(x.meta):null;
    desc=(mt&&(mt.title||mt.reason||mt.receipt||mt.code||(mt.referred!=null?("referral #"+mt.referred):"")))||""}catch(e){}
  const bg=m.c==="grn"?"background:var(--grn-soft);color:var(--grn)":m.c==="red"?"background:var(--red-soft);color:var(--red)":"background:var(--amber-soft);color:var(--amber)";
  return `<div class="act"><div class="aic" style="${bg}">${ic(m.i)}</div>
    <div class="grow"><b style="font-size:13.5px">${TXNAME[x.type]||x.type}</b>${desc?`<div class="tiny mut">${esc(String(desc))}</div>`:""}<div class="tiny mut">${fmtT(x.created_at)} · confirmed ledger entry</div></div>
    <div class="amt ${pos?"pos":neg0(x.amount_nano)}">${pos?"+":""}${bnb(x.amount_nano)}</div></div>`}
const neg0=a=>BigInt(a)===0n?"mut":"neg";

/* ---------- HOME ---------- */
async function pHome(){
  const d=await api("/api/dashboard");S.dash=d;const u=d.user;
  const hr=new Date().getHours();const greet=hr<12?"Good morning":hr<17?"Good afternoon":"Good evening";
  const featured=d.featured||[],anns=d.announcements||[],acts=d.activity||[];
  return `<div class="page">
  <div class="greet"><h2>${greet}, ${esc(u.first_name||u.username||"there")}</h2><p>Ready to earn some BNB today?</p></div>
  <div class="hero">
    ${d.streak&&d.streak.current_streak>0?`<div class="flame">${ic("flame","sm")} ${d.streak.current_streak} day${d.streak.current_streak>1?"s":""}</div>`:""}
    <div class="hello">TOTAL BALANCE</div>
    <div class="bal">${bnb(u.balance_nano,4)}<span>BNB</span></div>
    <div class="earned">${ic("trending-up","sm")} Total earned <b>+${bnb(u.total_earned_nano)} BNB</b></div>
  </div>
  <div class="qgrid">
    <button class="qa" data-act="nav" data-p="tasks"><span class="qic">${ic("list-checks")}</span>Earn BNB</button>
    <button class="qa" data-act="nav" data-p="withdraw"><span class="qic">${ic("arrow-down-to-line")}</span>Withdraw</button>
    <button class="qa" data-act="nav" data-p="refs"><span class="qic">${ic("users")}</span>Referrals</button>
    <button class="qa" data-act="open-bonus"><span class="qic">${ic("gift")}${S.bonusActive?'<span class="dot"></span>':""}</span>Daily Bonus</button>
  </div>
  <div class="statgrid">
    <div class="stat"><div class="ic">${ic("circle-check","sm")}</div><div class="v">${d.completed_tasks}</div><div class="l">Completed tasks</div></div>
    <div class="stat"><div class="ic" style="background:var(--amber-soft);color:var(--amber)">${ic("hourglass","sm")}</div><div class="v">${d.pending_tasks}</div><div class="l">Pending review</div></div>
    <div class="stat"><div class="ic">${ic("users","sm")}</div><div class="v">${d.referrals.total}</div><div class="l">Referrals</div></div>
    <div class="stat"><div class="ic">${ic("coins","sm")}</div><div class="v">${bnb(d.referrals.earnings_nano)}</div><div class="l">Referral BNB</div></div>
  </div>
  ${S.bonusActive?`<div class="sec-title"><h3>Daily bonus</h3></div>
  <div class="card" style="margin:0 16px;background:linear-gradient(140deg,rgba(184,255,90,.1),var(--panel) 55%);border-color:rgba(184,255,90,.22)">
    <div class="row"><div class="task tic tg" style="margin:0;width:44px;height:44px;border-radius:15px;display:flex;align-items:center;justify-content:center">${ic("gift")}</div>
    <div class="grow"><b>Have a bonus code?</b><div class="small mut">Enter today's 4-digit code to claim free BNB.</div></div></div>
    <div class="row" style="margin-top:13px"><input class="input" id="bonus-code" maxlength="4" inputmode="numeric" placeholder="4-digit code" style="letter-spacing:6px;font-weight:800;text-align:center"/>
    <button class="btn btn-grn sm" data-act="claim-bonus" style="height:47px;padding:0 18px">CLAIM</button></div>
  </div>`:""}
  <div class="sec-title"><h3>Featured tasks</h3><button class="linkbtn" data-act="nav" data-p="tasks">View all ${ic("chevron-right","sm")}</button></div>
  ${featured.length?featured.map(taskCard).join(""):`<div style="margin:0 16px" class="card">${empty("list-checks","No tasks yet","New earning tasks will appear here.")}</div>`}
  <div class="sec-title"><h3>Announcements</h3><button class="linkbtn" data-act="nav" data-p="announce">All ${ic("chevron-right","sm")}</button></div>
  ${anns.length?`<div style="padding:0 16px">${anns.map(a=>`<div class="card ann"><h4>${ic("megaphone","sm")} ${esc(a.title)}</h4><p>${esc(a.message)}</p><div class="tiny mut" style="margin-top:8px">${fmtD(a.created_at)}</div></div>`).join("")}</div>`:`<div style="margin:0 16px" class="card">${empty("megaphone","No announcements","You're all caught up.")}</div>`}
  <div class="sec-title"><h3>Recent activity</h3><button class="linkbtn" data-act="nav" data-p="wallet">Wallet ${ic("chevron-right","sm")}</button></div>
  <div class="card" style="margin:0 16px">${acts.length?acts.map(txRow).join(""):empty("history","No activity yet","Complete a task to see your first reward.")}</div>
  <div style="padding:14px 16px 0;display:flex;flex-direction:column;gap:12px">
    <div class="card"><div class="row"><div class="task tic tg" style="margin:0;width:44px;height:44px;border-radius:15px;display:flex;align-items:center;justify-content:center">${ic("headphones")}</div>
      <div class="grow"><b>Need help?</b><div class="small mut">Chat with our support team inside the app.</div></div>
      <button class="btn btn-ghost sm" data-act="nav" data-p="support">OPEN</button></div></div>
    <div class="card" style="background:linear-gradient(140deg,rgba(184,255,90,.09),var(--panel) 55%)"><div class="row">
      <div class="task tic tg" style="margin:0;width:44px;height:44px;border-radius:15px;display:flex;align-items:center;justify-content:center">${ic("sparkles")}</div>
      <div class="grow"><b>Promote Your Socials</b><div class="small mut">Growth & promotion services — contact ${esc(CFG.promoteUrl.replace("https://t.me/","@"))}</div></div>
      <button class="btn btn-grn sm" data-act="open" data-url="${esc(CFG.promoteUrl)}">CONTACT</button></div></div>
  </div></div>`}

/* ---------- TASKS ---------- */
async function pTasks(){
  const r=await api("/api/tasks");S.tasks=r.tasks;
  const cats=[["all","All"],["telegram","Telegram"],["whatsapp","WhatsApp"],["website","Website"],["social_media","Social"],["custom_proof","Proof"]];
  return `<div class="page"><div class="greet"><h2>Task Marketplace</h2><p>Complete tasks. Earn BNB — instantly after verification or review.</p></div>
    <div class="filters">${cats.map(c=>`<button class="fbtn${S.filter===c[0]?" on":""}" data-act="filter" data-f="${c[0]}">${c[0]!=="all"?ic((c[0]==="telegram"?"send":(TMETA[c[0]]||{}).i||"camera"),"sm"):""}${c[1]}</button>`).join("")}</div>
    <div id="task-list" style="padding-bottom:6px">${taskList()}</div></div>`}
function taskList(){
  const f=S.filter;const map={telegram:["telegram_channel","telegram_group"]};
  const list=S.tasks.filter(t=>f==="all"||(map[f]||[f]).includes(t.type));
  if(!list.length)return`<div style="margin:14px 16px 0" class="card">${empty("list-checks","No tasks available","Check back soon — new tasks drop regularly.")}</div>`;
  return list.map(taskCard).join("")}
async function doVerify(id,btn){
  btn.disabled=true;btn.innerHTML=`<span class="spinner" style="width:17px;height:17px;border-width:2px"></span> CHECKING…`;
  try{const r=await api(`/api/tasks/${id}/verify`,{method:"POST",json:{}});toast(`+${r.reward_ton} BNB earned`);openModal(`
    <div style="text-align:center;padding:8px 0 4px"><div class="eicon" style="margin:6px auto 14px;background:var(--grn-soft);color:var(--grn);border-color:rgba(184,255,90,.3)">${ic("badge-check","lg")}</div>
    <div class="mtitle">Task verified</div><div class="msub">Your Telegram membership was confirmed.</div>
    <div style="font-size:34px;font-weight:900;color:var(--grn)">+${esc(r.reward_ton)} BNB</div>
    <div class="mbtns"><button class="btn btn-grn" data-act="close-modal">CONTINUE</button></div></div>`);
    const t=S.tasks.find(x=>x.id===id);if(t){t.completed=true}$("#task-list")&&($("#task-list").innerHTML=taskList())}
  catch(e){toast(e.message,false);btn.disabled=false;btn.innerHTML=`${ic("shield-check")} VERIFY`}
  icons()}
async function doStart(id){try{const r=await api(`/api/tasks/${id}/start`,{method:"POST",json:{}});S.started[id]=true;if(r.url)openLink(r.url);
  const t=S.tasks.find(x=>x.id===id);if(t){const el=$("#task-list");el&&(el.innerHTML=taskList());icons()}}catch(e){toast(e.message,false)}}
function proofSheet(id){const t=S.tasks.find(x=>x.id===id);if(!t)return;
  openModal(`<div class="mtitle">Submit proof</div><div class="msub">${esc(t.title)} — upload a screenshot showing you completed it.</div>
  ${t.instructions?`<div class="winfo">${ic("info","sm")} ${esc(t.instructions)}</div>`:""}
  <label class="lbl">Screenshot / proof file</label>
  <label class="filepick" for="proof-file">${ic("upload")} <span id="proof-name">Choose PNG, JPG, WEBP or PDF</span></label>
  <input type="file" id="proof-file" accept="image/png,image/jpeg,image/webp,application/pdf" class="hidden"/>
  <label class="lbl">Comment (optional)</label>
  <textarea class="input" id="proof-comment" maxlength="500" placeholder="Anything we should know?"></textarea>
  <div class="mbtns"><button class="btn btn-ghost" data-act="close-modal">CANCEL</button><button class="btn btn-grn" data-act="proof-send" data-id="${id}">${ic("send")} SUBMIT</button></div>`);
  $("#proof-file").addEventListener("change",e=>{const f=e.target.files[0];$("#proof-name").textContent=f?f.name+" ("+Math.round(f.size/1024)+" KB)":"Choose PNG, JPG, WEBP or PDF"})}
async function proofSend(id,btn){
  const f=$("#proof-file").files[0];if(!f){toast("Please choose a proof file first",false);return}
  if(f.size>6*1024*1024){toast("File too large (max 6 MB)",false);return}
  btn.disabled=true;const fd=new FormData();fd.append("proof",f);fd.append("comment",$("#proof-comment").value||"");
  try{await api(`/api/tasks/${id}/submit`,{method:"POST",body:fd});closeModal();toast("Proof submitted for review");
    const t=S.tasks.find(x=>x.id===id);if(t)t.submission={status:"pending"};const el=$("#task-list");el&&(el.innerHTML=taskList());icons()}
  catch(e){toast(e.message,false);btn.disabled=false}}

/* ---------- WALLET ---------- */
async function pWallet(){
  const w=await api("/api/wallet");S.walletData=w;const txs=await api("/api/transactions");
  const win=w.window;const reqOk=w.approved_tasks>=w.min_approved_tasks;
  return `<div class="page"><div class="greet"><h2>Wallet</h2><p>Your BNB balance, withdrawals and full ledger.</p></div>
  <div class="wbal"><div class="tiny mut" style="letter-spacing:1.5px;font-weight:800">AVAILABLE BALANCE</div>
    <div class="v">${bnb(w.balance_nano,4)}<span>BNB</span></div>
    <div class="row" style="margin-top:14px"><div class="grow stat" style="padding:10px 12px"><div class="tiny mut">Total earned</div><b class="pos">+${bnb(w.total_earned_nano)}</b></div>
      <div class="grow stat" style="padding:10px 12px"><div class="tiny mut">Withdrawn</div><b>${bnb(w.total_withdrawn_nano)}</b></div></div>
  </div>
  <div class="sec-title"><h3>BNB wallet</h3><span>BNB Smart Chain · BEP20</span></div>
  <div class="card" style="margin:0 16px" id="ton-card">${bnbCardHtml(w)}</div>
  <div class="sec-title"><h3>Withdraw</h3><span>${esc(win.local_time)} ${esc(win.timezone)}</span></div>
  <div class="card" style="margin:0 16px">
    ${win.enabled?(win.open
      ?`<div class="winfo grn" style="margin-top:0">${ic("circle-check","sm")} Withdrawal window is OPEN — closes ${esc(win.end)} (${esc(win.timezone)})</div>`
      :`<div class="winfo amber" style="margin-top:0">${ic("clock","sm")} Withdrawals open from ${fmtClock(win.start)} to ${fmtClock(win.end)} (${esc(win.timezone)}).</div>`)
      :`<div class="winfo red" style="margin-top:0">${ic("circle-x","sm")} Withdrawals are temporarily disabled by admin.</div>`}
    ${w.active_withdrawal?`<div class="winfo amber" style="margin-top:12px">${ic("hourglass","sm")} Active withdrawal ${esc(w.active_withdrawal.receipt_id)} — ${esc(w.active_withdrawal.status)}. Funds are reserved.</div>`:""}
    <button class="btn btn-grn" style="margin-top:14px" data-act="nav" data-p="withdraw">${ic("arrow-down-to-line")} OPEN WITHDRAWAL</button>
    <div class="tiny mut" style="margin-top:10px;text-align:center">Min ${bnb(w.min_withdrawal_nano)} BNB · ${w.min_approved_tasks} approved tasks required${BigInt(w.withdrawal_fee_nano)>0n?" · fee "+bnb(w.withdrawal_fee_nano)+" BNB":""}</div>
  </div>
  <div class="sec-title"><h3>Withdrawal history</h3></div>
  <div class="card" style="margin:0 16px">${w.withdrawals.length?w.withdrawals.map(wdRow).join(""):empty("receipt","No withdrawals","Your withdrawal requests will appear here.")}</div>
  <div class="sec-title"><h3>Transactions</h3></div>
  <div class="card" style="margin:0 16px">${txs.transactions.length?txs.transactions.map(txRow).join(""):empty("history","No transactions","Your ledger is empty for now.")}</div></div>`}
const chk=(ok,label)=>`<span class="chip${ok?" grn":""}">${ic(ok?"check":"x","sm")} ${esc(label)}</span>`;
function bnbCardHtml(w){
  if(w.wallet_address)return `<div class="row"><div class="task tic tg" style="margin:0;width:44px;height:44px;border-radius:15px;display:flex;align-items:center;justify-content:center">${ic("wallet")}</div>
    <div class="grow"><b>BEP20 wallet saved</b><div class="small mut">Used for manual BNB payouts</div></div>
    <span class="chip grn">${ic("badge-check","sm")} SAVED</span></div>
    <div class="addr"><code>${esc(w.wallet_address)}</code><button class="iconbtn" data-act="copy" data-txt="${esc(w.wallet_address)}">${ic("copy","sm")}</button></div>
    <label class="lbl">Change BEP20 address</label><div class="row"><input class="input" id="wallet-manual" placeholder="0x… (42 characters)" style="flex:1"/><button class="btn btn-ghost sm" data-act="ton-manual">SAVE</button></div><div class="mbtns"><button class="btn btn-red" data-act="ton-disconnect">${ic("x")} DISCONNECT</button></div>`;
  return `<div class="row"><div class="task tic" style="margin:0;width:44px;height:44px;border-radius:15px;display:flex;align-items:center;justify-content:center">${ic("wallet")}</div>
    <div class="grow"><b>No BEP20 wallet saved</b><div class="small mut">Paste your BNB Smart Chain (BEP20) public address to withdraw.</div></div></div>
    <button class="btn btn-grn" style="margin-top:14px" data-act="ton-open">${ic("link")} SAVE BNB WALLET</button>
    <label class="lbl">or paste your address</label>
    <div class="row"><input class="input" id="wallet-manual" placeholder="0x… (42 characters)" style="flex:1"/><button class="btn btn-ghost sm" data-act="ton-manual">SAVE</button></div>
    <div class="tiny mut" style="margin-top:10px">We only store your public address. We will never ask for your seed phrase or private key.</div>`}
function wdRow(x){const st={pending:["amber","hourglass","Pending"],processing:["amber","loader","Processing"],paid:["grn","circle-check","Paid"],rejected:["red","circle-x","Rejected"]}[x.status]||["amber","hourglass",x.status];
  return `<div class="wdrow"><div class="aic" style="width:38px;height:38px;border-radius:13px;background:var(--panel2);color:var(--mut);display:flex;align-items:center;justify-content:center">${ic("receipt")}</div>
  <div class="grow"><b style="font-size:14px">${bnb(x.amount_nano)} BNB</b><div class="tiny mut">${esc(x.receipt_id)} · ${fmtT(x.created_at)}</div>
  ${x.status==="rejected"&&x.reject_reason?`<div class="tiny" style="color:var(--red)">${esc(x.reject_reason)}</div>`:""}</div>
  <div style="text-align:right"><span class="chip ${st[0]}">${ic(st[1],"sm")} ${st[2]}</span>
  ${x.status==="paid"?`<div><button class="linkbtn" style="margin-top:5px;justify-content:flex-end" data-act="receipt" data-id="${x.id}">Receipt ${ic("chevron-right","sm")}</button></div>`:""}</div></div>`}
async function showReceipt(id){
  try{const r=(await api(`/api/withdrawals/${id}/receipt`)).receipt;
    const rr=(k,v)=>`<div class="rrow"><span>${k}</span><b>${v}</b></div>`;
    openModal(`<div class="receipt"><div class="rhead"><div class="rlogo">${logoImg()}</div><h3>XIT BNB</h3><div class="rsub">PAYMENT RECEIPT</div></div>
      ${rr("Receipt ID",`<span style="color:var(--grn)">${esc(r.receipt_id)}</span>`)}
      ${rr("Username",esc(r.username))}
      ${rr("Amount",esc(r.amount_ton)+" BNB")}
      ${rr("Fee",esc(r.fee_ton)+" BNB")}
      ${rr("Wallet",esc(r.wallet))}
      <div class="rtotal">${rr("Net received",`<b style="color:var(--grn)">${esc(r.net_ton)} BNB</b>`)}</div>
      ${rr("Status",`<span class="chip ${r.status==="paid"?"grn":r.status==="rejected"?"red":"amber"}">${esc(r.status.toUpperCase())}</span>`)}
      ${rr("Processed date",r.processed_at?fmtT(r.processed_at):"Pending")}
      ${rr("Processed by",r.processed_by?esc(String(r.processed_by)):"XIT BNB")}
      ${rr("Payment method",r.tx_hash?"Blockchain transfer":"Manual payout (verified)")}
      ${r.tx_hash?`<div class="winfo" style="margin-top:12px">${ic("link","sm")} Tx: ${esc(r.tx_hash.slice(0,28))}${r.tx_hash.length>28?"…":""}</div>`:""}
      ${r.proof_id?`<button class="btn btn-ghost" style="margin-top:12px" data-act="receipt-proof" data-id="${r.proof_id}">${ic("paperclip")} VIEW PAYMENT PROOF</button>`:""}
      </div>
      <div class="mbtns"><button class="btn btn-grn" data-act="close-modal">DONE</button></div>`)}
  catch(e){toast(e.message,false)}}
function initBnb(){ /* Wallet addresses are entered manually for BNB Smart Chain (BEP20). */ }

async function wdCreate(btn){
  const amt=($("#wd-amt")||{}).value;if(!amt){toast("Enter an amount",false);return}
  btn.disabled=true;
  try{const r=await api("/api/withdrawals",{method:"POST",json:{amount:amt}});toast("Withdrawal created — funds reserved");
    openModal(`<div style="text-align:center;padding:8px 0 4px"><div class="eicon" style="margin:6px auto 14px;background:var(--amber-soft);color:var(--amber);border-color:rgba(255,176,46,.3)">${ic("hourglass","lg")}</div>
      <div class="mtitle">Withdrawal queued</div><div class="msub">Receipt <b style="color:var(--grn)">${esc(r.withdrawal.receipt_id)}</b></div>
      <div style="font-size:30px;font-weight:900">${bnb(r.withdrawal.amount_nano)} BNB</div>
      <div class="small mut" style="margin-top:6px">Your funds are reserved and will be processed by our team.</div>
      <div class="mbtns"><button class="btn btn-grn" data-act="close-reload" data-p="wallet">DONE</button></div></div>`)}
  catch(e){toast(e.message,false)}btn.disabled=false}

/* ---------- REFERRALS ---------- */
async function pRefs(){
  const r=await api("/api/referrals");S.referrals=r;
  return `<div class="page"><div class="greet"><h2>Referrals</h2><p>Invite friends and earn ${bnb(r.reward_nano)} BNB for each qualified referral.</p></div>
  <div class="hero" style="margin-top:14px"><div class="hello">YOUR REFERRAL EARNINGS</div>
    <div class="bal" style="font-size:36px">${bnb(r.stats.earnings_nano)}<span>BNB</span></div>
    <div class="reflink"><code id="ref-code">${esc(r.link)}</code><button class="iconbtn" data-act="copy" data-txt="${esc(r.link)}">${ic("copy","sm")}</button></div>
    <div class="mbtns"><button class="btn btn-grn" data-act="share-ref">${ic("share-2")} INVITE FRIENDS</button><button class="btn btn-ghost" data-act="copy" data-txt="${esc(r.link)}">${ic("copy")} COPY</button></div>
  </div>
  <div class="statgrid" style="grid-template-columns:1fr 1fr 1fr">
    <div class="stat"><div class="v">${r.stats.total}</div><div class="l">Total</div></div>
    <div class="stat"><div class="v pos">${r.stats.qualified}</div><div class="l">Qualified</div></div>
    <div class="stat"><div class="v" style="color:var(--amber)">${r.stats.pending}</div><div class="l">Pending</div></div>
  </div>
  <div class="card" style="margin:14px 16px 0"><div class="winfo">${ic("info","sm")} A referral qualifies after they complete ${r.min_tasks} approved task${r.min_tasks>1?"s":""}. Self-referrals and duplicates are blocked.</div></div>
  <div class="sec-title"><h3>Your referrals</h3></div>
  <div class="card" style="margin:0 16px">${r.referrals.length?r.referrals.map(x=>`<div class="act">
      <div class="aic" style="background:var(--grn-soft);color:var(--grn)">${ic("user")}</div>
      <div class="grow"><b style="font-size:13.5px">${esc(x.first_name||x.username||"User")}</b><div class="tiny mut">${x.username?"@"+esc(x.username)+" · ":""}${fmtD(x.created_at)}</div></div>
      ${x.status==="qualified"?`<span class="chip grn">${ic("badge-check","sm")} +${bnb(x.reward_nano)}</span>`:`<span class="chip amber">${ic("hourglass","sm")} pending</span>`}</div>`).join("")
    :empty("users","No referrals yet","Share your link and start earning.")}</div></div>`}

/* ---------- MORE / NOTIFS / ANNOUNCEMENTS ---------- */
async function pMore(){
  const u=S.user;const st={active:["grn","badge-check","Active"],suspended:["amber","circle-pause","Suspended"],banned:["red","ban","Banned"]}[u.status]||["grn","badge-check","Active"];
  return `<div class="page"><div class="greet"><h2>More</h2><p>Profile, support and legal.</p></div>
  <div class="mgroup"><div class="pcard"><div class="avatar">${esc((u.first_name||"U")[0].toUpperCase())}</div>
    <div><b style="font-size:18px">${esc([u.first_name,u.last_name].filter(Boolean).join(" ")||"User")}</b>
    <div class="mut small">${u.username?"@"+esc(u.username):"No username"}</div></div>
    <div class="row" style="justify-content:center;flex-wrap:wrap;gap:6px">
      <span class="chip">${ic("hash","sm")} ${u.id}</span><span class="chip">${ic("calendar","sm")} Joined ${fmtD(u.created_at)}</span>
      <span class="chip ${st[0]}">${ic(st[1],"sm")} ${st[2]}</span></div></div></div>
  <div class="mgroup">
    ${mRow("bell","Notifications",S.unread?S.unread+" unread":"All caught up","notif",S.unread)}
    ${mRow("headphones","Support chat","Talk to our team","support")}
    ${mRow("megaphone","Announcements","Latest platform news","announce")}
  </div>
  <div class="mgroup">
    <button class="mrow" data-act="open" data-url="${esc(CFG.promoteUrl)}"><span class="mic">${ic("sparkles")}</span><span class="grow"><h4>Promote Your Socials</h4><p>Contact ${esc(CFG.promoteUrl.replace("https://t.me/","@"))} for promotion</p></span>${ic("chevron-right")}</button>
    <button class="mrow" data-act="open" data-url="${esc(CFG.channelUrl)}"><span class="mic">${ic("send")}</span><span class="grow"><h4>Our Channel</h4><p>Updates, drops and payout alerts</p></span>${ic("chevron-right")}</button>
    <button class="mrow" data-act="open" data-url="${esc(CFG.supportUrl)}"><span class="mic">${ic("message-circle")}</span><span class="grow"><h4>External Support</h4><p>${esc(CFG.supportUrl.replace("https://t.me/","@"))}</p></span>${ic("chevron-right")}</button>
  </div>
  <div class="mgroup">
    <button class="mrow" data-act="legal" data-k="terms"><span class="mic">${ic("file-text")}</span><span class="grow"><h4>Terms of Use</h4></span>${ic("chevron-right")}</button>
    <button class="mrow" data-act="legal" data-k="privacy"><span class="mic">${ic("lock")}</span><span class="grow"><h4>Privacy Policy</h4></span>${ic("chevron-right")}</button>
  </div>
  <div class="tiny mut" style="text-align:center;margin-top:18px">XIT BNB · Complete tasks. Earn BNB.</div></div>`}
const mRow=(i,t,s,p,b)=>`<button class="mrow" data-act="nav" data-p="${p}"><span class="mic">${ic(i)}</span><span class="grow"><h4>${t}</h4><p>${s}</p></span>${b?`<span class="cbadge" style="position:static">${b}</span>`:""}${ic("chevron-right")}</button>`;
async function pNotif(){
  const r=await api("/api/notifications");S.unread=0;
  api("/api/notifications/read",{method:"POST",json:{}}).catch(()=>{});
  const tb=$("#topbar");tb.querySelector(".badge-dot")?.remove();
  const NICON={reward:"coins",task_rejected:"circle-x",referral:"users",withdrawal:"receipt",violation:"triangle-alert",balance:"wallet",bonus:"gift",announcement:"megaphone",support:"headphones",account:"shield",admin:"crown"};
  return `<div class="page"><div class="backrow"><button class="iconbtn" data-act="nav" data-p="more">${ic("chevron-left")}</button><h2>Notifications</h2></div>
  <div class="card" style="margin:14px 16px 0">${r.notifications.length?r.notifications.map(n=>`<button class="act actbtn" data-act="nav" data-p="${NOTIF_NAV[n.type]||"notif"}">
    <div class="aic" style="background:var(--grn-soft);color:var(--grn)">${ic(NICON[n.type]||"bell")}</div>
    <div class="grow"><b style="font-size:13.5px">${esc(n.title)}</b><div class="small mut">${esc(n.message)}</div><div class="tiny mut">${fmtT(n.created_at)}</div></div>
    ${n.read?"":'<span style="width:9px;height:9px;border-radius:50%;background:var(--grn);flex:none"></span>'}${ic("chevron-right","sm")}</button>`).join("")
    :empty("bell","No notifications","Rewards, payouts and updates will appear here.")}</div></div>`}
async function pAnnounce(){
  const r=await api("/api/announcements");
  return `<div class="page"><div class="backrow"><button class="iconbtn" data-act="nav" data-p="more">${ic("chevron-left")}</button><h2>Announcements</h2></div>
  <div style="padding:14px 16px 0">${r.announcements.length?r.announcements.map(a=>`<div class="card ann"><h4>${ic("megaphone","sm")} ${esc(a.title)}</h4><p>${esc(a.message)}</p><div class="tiny mut" style="margin-top:8px">${fmtD(a.created_at)}</div></div>`).join(""):`<div class="card">${empty("megaphone","No announcements","You're all caught up.")}</div>`}</div></div>`}

/* ---------- SUPPORT CHAT ---------- */
async function pSupport(){
  const r=await api("/api/support");S.supConv=r.conversation;
  return `<div class="page"><div class="backrow"><button class="iconbtn" data-act="nav" data-p="more">${ic("chevron-left")}</button><h2>Support</h2>
    <span class="grow"></span><button class="iconbtn" data-act="open" data-url="${esc(CFG.supportUrl)}">${ic("message-circle")}</button></div>
  <div class="pad" style="padding-left:16px;padding-right:16px"><div class="winfo${r.conversation.status==="open"?" grn":" amber"}">${ic(r.conversation.status==="open"?"circle-check":"lock","sm")} ${r.conversation.status==="open"?"Conversation open — we reply here.":"Conversation closed by support. External support: "+esc(CFG.supportUrl.replace("https://t.me/","@"))}</div></div>
  <div class="chat" id="chat">${chatBubbles(r.messages)}</div>
  ${r.conversation.status==="open"?`<div class="composer"><input class="input" id="chat-in" maxlength="1500" placeholder="Write a message…"/><button class="sendbtn" data-act="send-chat">${ic("send")}</button></div>`:""}</div>`}
const chatBubbles=ms=>ms.length?ms.map(m=>`<div class="bubble ${m.sender_role==="user"?"me":"them"}">${esc(m.message)}<span class="t">${m.sender_role==="admin"?"Support · ":""}${fmtT(m.created_at)}</span></div>`).join("")
  :empty("message-circle","No messages yet","Say hello — our team replies here.");
async function sendChat(){
  const inp=$("#chat-in");const v=(inp.value||"").trim();if(!v)return;inp.value="";
  try{await api("/api/support/messages",{method:"POST",json:{message:v}});const r=await api("/api/support");const c=$("#chat");c&&(c.innerHTML=chatBubbles(r.messages));icons();scrollChat()}
  catch(e){toast(e.message,false)}}
function scrollChat(){setTimeout(()=>window.scrollTo({top:document.body.scrollHeight,behavior:"smooth"}),60)}
const PAGES_AFTER={support:()=>{scrollChat();S.timers.push(setInterval(async()=>{try{const r=await api("/api/support");const c=$("#chat");if(c)c.innerHTML=chatBubbles(r.messages)}catch(e){}},7000))}};

/* ---------- actions dispatcher ---------- */
const ACT={
 "nav":d=>navTo(d.p,d.arg),"reload-page":()=>navTo(S.page,S.arg),"close-modal":()=>closeModal(),
 "close-reload":d=>{closeModal();navTo(d.p||S.page)},
 "gate-verify":()=>verifyJoin(),"gate-reopen":()=>location.reload(),
 "gate-tg":()=>openLink(CFG.channelUrl),"open":d=>openLink(d.url),
 "copy":d=>copyText(d.txt),
 "filter":d=>{S.filter=d.f;$$(".fbtn").forEach(b=>b.classList.toggle("on",b.dataset.f===d.f));const el=$("#task-list");el&&(el.innerHTML=taskList());icons()},
 "task-start":async(d,el)=>{el.disabled=true;await doStart(+d.id);el.disabled=false},
 "task-open":async d=>{try{const r=await api(`/api/tasks/${d.id}/start`,{method:"POST",json:{}});if(r.url)openLink(r.url)}catch(e){toast(e.message,false)}},
 "task-verify":(d,el)=>doVerify(+d.id,el),
 "proof-sheet":d=>proofSheet(+d.id),"proof-send":(d,el)=>proofSend(+d.id,el),
 "claim-bonus":async()=>{const code=($("#bonus-code")||{}).value||"";try{const r=await api("/api/bonus/claim",{method:"POST",json:{code}});toast(`+${r.reward_ton} BNB bonus claimed`);$("#bonus-code").value="";}catch(e){toast(e.message,false)}},
 "open-bonus":()=>openModal(`<div class="mtitle">Daily bonus</div><div class="msub">${S.bonusActive?"Enter your 4-digit code to claim free BNB.":"No active bonus codes right now — watch our channel for the next drop."}</div>
   <input class="input" id="bonus-code" maxlength="4" inputmode="numeric" placeholder="4-digit code" style="letter-spacing:8px;font-weight:800;text-align:center;font-size:20px"/>
   <div class="mbtns"><button class="btn btn-ghost" data-act="close-modal">CLOSE</button><button class="btn btn-grn" data-act="claim-bonus" ${S.bonusActive?"":"disabled"}>CLAIM</button></div>`),
 "ton-open":()=>{toast("Enter your BNB Smart Chain (BEP20) address in the field below.")},
 "ton-manual":async d=>{const v=($("#wallet-manual")||{}).value||"";try{const r=await api("/api/wallet/connect",{method:"POST",json:{address:v}});toast("Wallet saved");S.walletData&&(S.walletData.wallet_address=r.wallet_address);const c=$("#ton-card");c&&(c.innerHTML=bnbCardHtml(S.walletData),icons())}catch(e){toast(e.message,false)}},
 "ton-disconnect":async()=>{try{}catch(e){}try{await api("/api/wallet/disconnect",{method:"POST",json:{}});toast("Wallet disconnected");S.walletData&&(S.walletData.wallet_address=null);const c=$("#ton-card");c&&(c.innerHTML=bnbCardHtml(S.walletData),icons())}catch(e){toast(e.message,false)}},
 "wd-max":()=>{const i=$("#wd-amt");i&&S.walletData&&(i.value=bnb(S.walletData.balance_nano))},
 "wd-create":(d,el)=>wdCreate(el),
 "receipt":d=>showReceipt(+d.id),
 "share-ref":()=>{const r=S.referrals;openLink("https://t.me/share/url?url="+encodeURIComponent(r?r.link:"")+"&text="+encodeURIComponent("Complete tasks. Earn real BNB on XIT BNB."))},
 "send-chat":()=>sendChat(),
 "legal":d=>{const t=d.k==="terms"?["Terms of Use","Complete real tasks, earn real BNB. Rewards are credited once per task. Telegram membership tasks are re-verified after a monitoring period; leaving early reverses the reward. Withdrawals are processed during the published daily window; minimums and rules are shown in the Wallet. Abuse, fake proofs or multi-accounting leads to suspension and forfeiture.","file-text"]:["Privacy Policy","We store your Telegram ID, username, task activity, ledger and connected public wallet address to operate XIT BNB. We never ask for or store seed phrases or private keys. Support messages are kept to serve you. We never sell your data.","lock"];
   openModal(`<div class="mtitle">${t[0]}</div><div class="msub">${t[1]}</div><div class="mbtns"><button class="btn btn-grn" data-act="close-modal">GOT IT</button></div>`)}
};

/* ================= ADMIN ================= */
const aback=t=>`<div class="backrow"><button class="iconbtn" data-act="nav" data-p="admin">${ic("chevron-left")}</button><h2>${t}</h2></div>`;
const adminStat=(v,l,c)=>`<div class="stat"><div class="v" ${c?`style="color:${c}"`:""}>${v}</div><div class="l">${l}</div></div>`;
async function fetchBlob(path){const h={"X-Telegram-Init-Data":INIT};if(!INIT)h["X-Dev-User-Id"]=localStorage.utdev||"7544237615";
  const r=await fetch(path,{headers:h});if(!r.ok)throw new Error("Cannot load file");return r.blob()}

async function pAdmin(){
  const r=await api("/api/admin/overview");const s=r.stats;
  const cells=[["activity","Overview","a_overview"],["users","Users","a_users"],["list-checks","Tasks","a_tasks"],
   ["camera","Submissions","a_subs",s.submissions_pending],["receipt","Withdrawals","a_wds",s.withdrawals_pending+s.withdrawals_processing],
   ["users","Referrals","a_refs"],["shield-half","Membership","a_member"],["gift","Bonus","a_bonus"],
   ["megaphone","Announce","a_ann"],["bell","Notify","a_notify"],["headphones","Support","a_support",s.support_admin_unread],
   ["palette","Branding","a_brand"],["settings","Settings","a_settings"],["scroll-text","Audit","a_audit"]];
  return `<div class="page"><div class="greet"><h2>Admin Panel</h2><p>Full control — every number below is live from the database.</p></div>
  <div class="statgrid">
    ${adminStat(s.users_total,"Users")}${adminStat(s.users_active_24h,"Active 24h")}
    ${adminStat(s.submissions_pending,"Pending proofs","var(--amber)")}${adminStat(s.withdrawals_pending+s.withdrawals_processing,"Open withdrawals","var(--amber)")}
    ${adminStat(bnb(s.rewards_paid_nano)+" BNB","Rewards paid","var(--grn)")}${adminStat(bnb(s.withdrawals_paid_nano)+" BNB","BNB paid out")}
  </div>
  <div class="agrid">${cells.map(c=>`<button class="acell" data-act="nav" data-p="${c[2]}">${ic(c[0])}${c[1]}${c[3]?`<span class="cbadge">${c[3]}</span>`:""}</button>`).join("")}</div></div>`}

async function aOverview(){const s=(await api("/api/admin/overview")).stats;
  const rows=[["Registered users",s.users_total],["Active (24h)",s.users_active_24h],["Banned",s.users_banned],
  ["Tasks (total / active)",s.tasks_total+" / "+s.tasks_active],["Task completions",s.completions_total],
  ["Submissions pending",s.submissions_pending],["Submissions approved",s.submissions_approved],["Submissions rejected",s.submissions_rejected],
  ["Rewards paid","+"+bnb(s.rewards_paid_nano)+" BNB"],["Withdrawals pending",s.withdrawals_pending],["Withdrawals processing",s.withdrawals_processing],
  ["Withdrawals paid",s.withdrawals_paid+" ("+bnb(s.withdrawals_paid_nano)+" BNB)"],["Referrals (total / qualified)",s.referrals_total+" / "+s.referrals_qualified],
  ["Memberships monitoring",s.memberships_monitoring],["Membership violations",s.violations_total],
  ["Support conversations open",s.support_open],["Support unread (admin)",s.support_admin_unread]];
  return `<div class="page">${aback("Overview")}<div class="card" style="margin:14px 16px 0">${rows.map(r=>`<div class="rrow"><span>${r[0]}</span><b>${r[1]}</b></div>`).join("")}</div></div>`}

async function aUsers(){return `<div class="page">${aback("Users")}
  <div class="pad"><div class="row"><input class="input" id="a-user-q" placeholder="Search by ID, username or name" value="${esc(S.aq||"")}" style="flex:1"/>
  <button class="btn btn-grn sm" style="height:47px" data-act="a-user-search">${ic("search")}</button></div></div>
  <div id="a-users-list">${await aUsersList(S.aq||"")}</div></div>`}
async function aUsersList(q){try{const r=await api("/api/admin/users"+(q?"?q="+encodeURIComponent(q):""));
  if(!r.users.length)return`<div class="card" style="margin:14px 16px 0">${empty("users","No users found","Try a different search.")}</div>`;
  return `<div class="card" style="margin:14px 16px 0">${r.users.map(u=>`<button class="mrow" style="padding:13px 0" data-act="a-user" data-id="${u.id}">
    <span class="mic">${ic("user")}</span><span class="grow"><h4>${esc([u.first_name,u.last_name].filter(Boolean).join(" ")||u.username||("User "+u.id))}</h4>
    <p>${u.username?"@"+esc(u.username)+" · ":""}${u.id} · ${bnb(u.balance_nano)} BNB · ${u.completed_tasks} tasks</p></span>
    <span class="chip ${u.status==="active"?"grn":u.status==="banned"?"red":"amber"}">${u.status}</span></button>`).join("")}</div>`}catch(e){return`<div class="card" style="margin:14px 16px 0">${empty("triangle-alert","Error",e.message)}</div>`}}

async function aUser(uid){
  const r=await api("/api/admin/users/"+uid);const u=r.user;
  return `<div class="page">${aback("User profile")}
  <div class="mgroup"><div class="pcard"><div class="avatar">${esc((u.first_name||"U")[0].toUpperCase())}</div>
    <div><b style="font-size:18px">${esc([u.first_name,u.last_name].filter(Boolean).join(" ")||"User")}</b>
    <div class="mut small">${u.username?"@"+esc(u.username):"no username"} · ${u.id}</div></div>
    <div class="row" style="justify-content:center;flex-wrap:wrap;gap:6px">
      <span class="chip grn">${ic("wallet","sm")} ${bnb(u.balance_nano)} BNB</span>
      <span class="chip">${ic("circle-check","sm")} ${r.completed_tasks} tasks</span>
      <span class="chip">${ic("hourglass","sm")} ${r.pending_submissions} in review</span>
      <span class="chip">${ic("users","sm")} ${r.referrals.total} refs</span>
      <span class="chip ${u.status==="active"?"grn":u.status==="banned"?"red":"amber"}">${u.status}</span></div></div></div>
  <div class="pad" style="display:flex;gap:9px;flex-wrap:wrap">
    <button class="btn btn-grn sm" data-act="a-adjust" data-id="${u.id}" data-dir="credit">${ic("circle-plus","sm")} ADD BNB</button>
    <button class="btn btn-amber sm" data-act="a-adjust" data-id="${u.id}" data-dir="debit">${ic("circle-minus","sm")} SUBTRACT</button>
    ${u.status!=="banned"?`<button class="btn btn-red sm" data-act="a-status" data-id="${u.id}" data-a="ban">${ic("ban","sm")} BAN</button>`:`<button class="btn btn-ghost sm" data-act="a-status" data-id="${u.id}" data-a="unban">${ic("shield-check","sm")} UNBAN</button>`}
    ${u.status!=="suspended"?`<button class="btn btn-ghost sm" data-act="a-status" data-id="${u.id}" data-a="suspend">${ic("circle-pause","sm")} SUSPEND</button>`:`<button class="btn btn-ghost sm" data-act="a-status" data-id="${u.id}" data-a="unsuspend">${ic("play","sm")} ACTIVATE</button>`}
  </div>
  <div class="sec-title"><h3>Recent transactions</h3></div>
  <div class="card" style="margin:0 16px">${r.transactions.length?r.transactions.map(txRow).join(""):empty("history","No transactions","—")}</div>
  <div class="sec-title"><h3>Withdrawals</h3></div>
  <div class="card" style="margin:0 16px">${r.withdrawals.length?r.withdrawals.map(wdRow).join(""):empty("receipt","None","—")}</div></div>`}
function adjustSheet(uid,dir){openModal(`<div class="mtitle">${dir==="credit"?"Add":"Subtract"} BNB</div>
  <div class="msub">User ${uid} · every adjustment is audit-logged with before/after balances.</div>
  <label class="lbl">Amount (BNB)</label><input class="input" id="adj-amt" inputmode="decimal" placeholder="0.05"/>
  <label class="lbl">Reason (required)</label><input class="input" id="adj-why" maxlength="300" placeholder="e.g. Promo compensation"/>
  <div class="mbtns"><button class="btn btn-ghost" data-act="close-modal">CANCEL</button>
  <button class="btn ${dir==="credit"?"btn-grn":"btn-amber"}" data-act="a-adjust-go" data-id="${uid}" data-dir="${dir}">CONFIRM</button></div>`)}

const TTYPES=[["telegram_channel","Telegram Channel"],["telegram_group","Telegram Group"],["whatsapp","WhatsApp"],["website","Website"],["social_media","Social Media"],["custom_proof","Custom Proof"]];
async function aTasks(){const r=await api("/api/admin/tasks");S.atasks=r.tasks;
  return `<div class="page">${aback("Tasks")}
  <div class="pad"><button class="btn btn-grn" data-act="a-task-form">${ic("circle-plus")} CREATE TASK</button></div>
  ${r.tasks.length?r.tasks.map(t=>{const m=TMETA[t.type]||TMETA.custom_proof;return `<div class="task">
    <div class="thead"><div class="tic${m.tg?" tg":""}">${ic(m.i)}</div>
    <div class="grow"><h4>${esc(t.title)}</h4><div class="desc">${esc(t.description||m.l)}</div></div>
    <div class="reward"><b>+${bnb(t.reward_nano)}</b><span>BNB</span></div></div>
    <div class="tmeta"><span class="chip">${m.l}</span><span class="chip">${t.current_completions}${t.max_completions?"/"+t.max_completions:""} done</span>
      ${t.expires_at?`<span class="chip amber">ends ${fmtT(t.expires_at)}</span>`:""}${t.featured?`<span class="chip grn">featured</span>`:""}
      <span class="chip ${t.active?"grn":"red"}">${t.active?"active":"inactive"}</span></div>
    <div class="tactions"><button class="btn btn-ghost sm" data-act="a-task-form" data-id="${t.id}">${ic("pencil","sm")} EDIT</button>
      <button class="btn ${t.active?"btn-amber":"btn-grn"} sm" data-act="a-task-toggle" data-id="${t.id}">${t.active?"DEACTIVATE":"ACTIVATE"}</button>
      <button class="btn btn-red sm" data-act="a-task-del" data-id="${t.id}">${ic("trash-2","sm")}</button></div></div>`}).join("")
   :`<div class="card" style="margin:14px 16px 0">${empty("list-checks","No tasks yet","Create your first task to start paying users.")}</div>`}</div>`}
function taskFormSheet(t){const isEdit=!!t;t=t||{type:"telegram_channel",active:true};
  const sel=(id,opts,val)=>`<select class="input" id="${id}">${opts.map(o=>`<option value="${o[0]}" ${String(val)===o[0]?"selected":""}>${o[1]}</option>`).join("")}</select>`;
  openModal(`<div class="mtitle">${isEdit?"Edit task":"Create task"}</div><div class="msub">Rewards use integer nanoBNB — shown here in BNB.</div>
  <label class="lbl">Title</label><input class="input" id="tf-title" maxlength="160" value="${esc(t.title||"")}" placeholder="Join our Telegram channel"/>
  <label class="lbl">Description</label><input class="input" id="tf-desc" maxlength="600" value="${esc(t.description||"")}"/>
  <label class="lbl">Instructions (shown before proof upload)</label><textarea class="input" id="tf-inst" maxlength="1200">${esc(t.instructions||"")}</textarea>
  <label class="lbl">Type</label>${sel("tf-type",TTYPES,t.type)}
  <label class="lbl">Reward (BNB)</label><input class="input" id="tf-reward" inputmode="decimal" value="${t.reward_nano!=null?bnb(t.reward_nano):(S.defReward||"0.03")}"/>
  <label class="lbl">Telegram target (@channel / @group / chat id) — telegram types</label><input class="input" id="tf-target" value="${esc(t.telegram_target||"")}" placeholder="@channelname"/>
  <label class="lbl">URL (website / whatsapp / social)</label><input class="input" id="tf-url" value="${esc(t.url||"")}" placeholder="https://"/>
  <div class="row" style="gap:10px"><div class="grow"><label class="lbl">Max completions (0 = unlimited)</label><input class="input" id="tf-max" inputmode="numeric" value="${t.max_completions||0}"/></div>
  <div class="grow"><label class="lbl">Expiry (optional)</label><input class="input" id="tf-exp" type="datetime-local" value="${t.expires_at?t.expires_at.slice(0,16):""}"/></div></div>
  <div class="row" style="margin-top:14px"><button class="chip ${t.featured?"grn":""}" data-act="tf-flip" data-k="featured">FEATURED</button><button class="chip ${t.active?"grn":""}" data-act="tf-flip" data-k="active">ACTIVE</button></div>
  <div class="mbtns"><button class="btn btn-ghost" data-act="close-modal">CANCEL</button><button class="btn btn-grn" data-act="a-task-save" data-id="${isEdit?t.id:""}">SAVE TASK</button></div>`);
  S.tfFlags={featured:!!t.featured,active:t.active!==false}}
async function taskSave(id){
  const g=id2=>($("#"+id2)||{}).value||"";let exp=g("tf-exp");if(exp)exp=new Date(exp).toISOString();
  const payload={title:g("tf-title"),description:g("tf-desc"),instructions:g("tf-inst"),type:g("tf-type"),
    reward:g("tf-reward"),telegram_target:g("tf-target"),url:g("tf-url"),max_completions:parseInt(g("tf-max")||"0",10)||0,
    expires_at:exp||"",featured:S.tfFlags.featured,active:S.tfFlags.active};
  try{if(id)await api("/api/admin/tasks/"+id,{method:"POST",json:payload});else await api("/api/admin/tasks",{method:"POST",json:payload});
    closeModal();toast("Task saved");navTo("a_tasks")}catch(e){toast(e.message,false)}}

async function aSubs(){const st=S.subFilter||"pending";const r=await api("/api/admin/submissions?status="+st);
  return `<div class="page">${aback("Submissions")}
  <div class="filters">${["pending","approved","rejected","cancelled"].concat().slice(0,3).map(f=>`<button class="fbtn${st===f?" on":""}" data-act="a-sub-filter" data-f="${f}">${f}</button>`).join("")}</div>
  ${r.submissions.length?`<div class="card" style="margin:12px 16px 0">${r.submissions.map(s=>`<button class="mrow" style="padding:13px 0" data-act="a-sub-view" data-id="${s.id}">
    <span class="mic">${ic("camera")}</span><span class="grow"><h4>${esc(s.task_title)}</h4>
    <p>@${esc(s.username||s.user_id)} · ${fmtT(s.created_at)} · +${bnb(s.reward_nano)} BNB</p></span>
    <span class="chip ${s.status==="pending"?"amber":s.status==="approved"?"grn":"red"}">${s.status}</span></button>`).join("")}</div>`
   :`<div class="card" style="margin:12px 16px 0">${empty("camera","Nothing here","No "+st+" submissions.")}</div>`}</div>`}
async function subView(id){
  try{const r=await api("/api/admin/submissions/"+id);const s=r.submission,u=r.user,t=r.task;
    openModal(`<div class="mtitle">Submission #${s.id}</div>
    <div class="msub">@${esc((u&&u.username)||s.user_id)} · ${esc(t?t.title:"task")} · +${t?bnb(t.reward_nano):"?"} BNB</div>
    ${s.comment?`<div class="winfo" style="margin-bottom:10px">${ic("message-circle","sm")} ${esc(s.comment)}</div>`:""}
    <div id="proof-box"><div class="sk" style="height:180px;border-radius:14px"></div></div>
    ${s.status==="pending"?`<label class="lbl">Reject reason</label><input class="input" id="rej-why" placeholder="Only needed for rejection"/>
    <div class="mbtns"><button class="btn btn-red" data-act="a-sub-reject" data-id="${s.id}">${ic("circle-x")} REJECT</button>
    <button class="btn btn-grn" data-act="a-sub-approve" data-id="${s.id}">${ic("circle-check")} APPROVE & PAY</button></div>`
    :`<div class="mbtns"><button class="btn btn-ghost" data-act="close-modal">CLOSE</button></div>`}`);
    const blob=await fetchBlob("/api/admin/proof/"+id);const url=URL.createObjectURL(blob);
    $("#proof-box").innerHTML=blob.type.startsWith("image/")?`<img class="proofview" src="${url}"/>`:`<button class="btn btn-ghost" data-act="open-blob" data-url="${url}">${ic("file-text")} OPEN PROOF FILE (${esc(blob.type||"file")})</button>`;icons()}
  catch(e){toast(e.message,false)}}

const WDST={pending:["amber","hourglass","PENDING"],processing:["amber","loader","PROCESSING"],paid:["grn","circle-check","PAID"],rejected:["red","circle-x","REJECTED"]};
async function aWds(){const st=S.wdFilter||"pending";const r=await api("/api/admin/withdrawals?status="+st);
  return `<div class="page">${aback("Withdrawals")}
  <div class="pad" style="padding-bottom:0"><div class="winfo">${ic("info","sm")} Payouts are processed manually by admins after real payment. No automatic blockchain signing is configured.</div></div>
  <div class="filters">${["pending","processing","paid","rejected"].map(f=>`<button class="fbtn${st===f?" on":""}" data-act="a-wd-filter" data-f="${f}">${f}</button>`).join("")}</div>
  ${r.withdrawals.length?`<div class="card" style="margin:12px 16px 0">${r.withdrawals.map(w=>{const s=WDST[w.status];
    return `<button class="mrow" style="padding:13px 0" data-act="a-wd-view" data-id="${w.id}">
    <span class="mic">${ic("receipt")}</span><span class="grow"><h4>${bnb(w.amount_nano)} BNB → ${esc(w.wallet_masked)}</h4>
    <p>@${esc(w.username||w.user_id)} · ${esc(w.receipt_id)} · ${fmtT(w.created_at)}</p></span>
    <span class="chip ${s[0]}">${s[2]}</span></button>`}).join("")}</div>`
   :`<div class="card" style="margin:12px 16px 0">${empty("receipt","Nothing here","No "+st+" withdrawals.")}</div>`}</div>`}
async function wdView(id){
  try{const r=await api(`/api/withdrawals/${id}/receipt`);const w=r.receipt;const all=(await api("/api/admin/withdrawals")).withdrawals.find(x=>x.id===id);
    const rr=(k,v)=>`<div class="rrow"><span>${k}</span><b>${v}</b></div>`;
    let act="";
    if(w.status==="pending")act=`<div class="mbtns"><button class="btn btn-red" data-act="a-wd-reject" data-id="${id}">${ic("circle-x")} REJECT + REFUND</button><button class="btn btn-amber" data-act="a-wd-process" data-id="${id}">${ic("loader")} PROCESS</button><button class="btn btn-grn" data-act="a-wd-paidform" data-id="${id}">${ic("circle-check")} PAID</button></div>`;
    else if(w.status==="processing")act=`<div class="mbtns"><button class="btn btn-red" data-act="a-wd-reject" data-id="${id}">${ic("circle-x")} REJECT + REFUND</button><button class="btn btn-grn" data-act="a-wd-paidform" data-id="${id}">${ic("circle-check")} MARK PAID</button></div>`;
    else act=`<div class="mbtns"><button class="btn btn-ghost" data-act="close-modal">CLOSE</button></div>`;
    openModal(`<div class="receipt"><div class="rhead"><div class="rlogo">${logoImg()}</div><h3>XIT BNB</h3><div class="rsub">PAYMENT RECEIPT</div></div>
      ${rr("Receipt",`<span style="color:var(--grn)">${esc(w.receipt_id)}</span>`)}${rr("User",esc(w.username)+" · "+w.user_id)}
      ${rr("Requested",fmtT(w.created_at))}${rr("Amount",w.amount_ton+" BNB")}${rr("Fee",w.fee_ton+" BNB")}
      ${rr("Net to send",`<span style="color:var(--grn);font-size:16px">${w.net_ton} BNB</span>`)}
      ${rr("Wallet",`<code style="font-size:11px">${esc(w.wallet_full||w.wallet)}</code>`)}
      ${w.tx_hash?rr("Tx ref",`<code style="font-size:11px">${esc(w.tx_hash)}</code>`):""}
      ${rr("Status",w.status.toUpperCase())}
      ${all&&all.proof?`<div style="margin-top:10px"><button class="btn btn-ghost sm" data-act="a-wd-proof" data-id="${all.proof.id}">${ic("paperclip","sm")} VIEW PAYMENT PROOF</button></div>`:""}</div>
      <div id="wd-proof-box"></div>${act}`)
  }catch(e){toast(e.message,false)}}
function wdPaidForm(id){openModal(`<div class="mtitle">Mark as paid</div>
  <div class="msub">Only use AFTER the real BNB payment was sent. XIT BNB never fakes transactions.</div>
  <label class="lbl">Real tx reference (optional — leave empty for manual proof)</label><input class="input" id="wp-tx" placeholder="Blockchain tx hash if one exists"/>
  <label class="lbl">Payment proof (PNG/JPG/WEBP/PDF, optional)</label>
  <label class="filepick" for="wp-file">${ic("upload")} <span id="wp-name">Attach proof file</span></label>
  <input type="file" id="wp-file" accept="image/png,image/jpeg,image/webp,application/pdf" class="hidden"/>
  <div class="mbtns"><button class="btn btn-ghost" data-act="close-modal">CANCEL</button><button class="btn btn-grn" data-act="a-wd-paid" data-id="${id}">${ic("circle-check")} CONFIRM PAID</button></div>`);
  $("#wp-file").addEventListener("change",e=>{const f=e.target.files[0];$("#wp-name").textContent=f?f.name:"Attach proof file"})}

async function aRefs(){const r=await api("/api/admin/referrals");
  return `<div class="page">${aback("Referrals")}
  <div class="statgrid"><div class="stat"><div class="v">${r.totals.total}</div><div class="l">Total referrals</div></div>
  <div class="stat"><div class="v pos">${r.totals.qualified}</div><div class="l">Qualified</div></div></div>
  <div class="sec-title"><h3>Top referrers</h3></div>
  <div class="card" style="margin:0 16px">${r.top.length?r.top.map(t=>`<div class="act"><div class="aic" style="background:var(--grn-soft);color:var(--grn)">${ic("users")}</div>
    <div class="grow"><b style="font-size:13.5px">@${esc(t.username||t.referrer_id)}</b><div class="tiny mut">${t.total} invited · ${t.qualified} qualified</div></div>
    <b class="pos">+${bnb(t.paid||0)}</b></div>`).join(""):empty("users","No referrals","—")}</div></div>`}

async function aMember(){const r=await api("/api/admin/membership");
  const stChip=s=>({monitoring:"amber",passed:"grn",left:"red"}[s]||"amber");
  return `<div class="page">${aback("Membership monitoring")}
  <div class="pad" style="padding-bottom:0"><div class="winfo ${r.enabled?"grn":"amber"}">${ic("shield-half","sm")} ${r.enabled?"Monitoring active":"Monitoring disabled"} — re-check ${r.delay_hours}h after reward. Leaving reverses the original reward only.</div></div>
  <div class="sec-title"><h3>Active checks</h3></div>
  <div class="card" style="margin:0 16px">${r.monitors.length?r.monitors.slice(0,30).map(m=>`<div class="act">
    <div class="aic" style="background:var(--grn-soft);color:var(--grn)">${ic("send")}</div>
    <div class="grow"><b style="font-size:13px">${esc(m.chat_ref)}</b><div class="tiny mut">@${esc(m.username||m.user_id)} · ${bnb(m.reward_nano)} BNB · due ${fmtT(m.monitor_after)}</div></div>
    <span class="chip ${stChip(m.status)}">${m.status}</span></div>`).join(""):empty("shield-check","No monitors","—")}</div>
  <div class="sec-title"><h3>Violations</h3></div>
  <div class="card" style="margin:0 16px">${r.violations.length?r.violations.map(v=>`<div class="act">
    <div class="aic" style="background:var(--red-soft);color:var(--red)">${ic("triangle-alert")}</div>
    <div class="grow"><b style="font-size:13px">@${esc(v.username||v.user_id)} left after reward</b><div class="tiny mut">reversed ${bnb(v.reversed_nano)} BNB${v.outstanding_nano?` · outstanding ${bnb(v.outstanding_nano)}`:""}</div></div>
    <span class="tiny mut">${fmtD(v.created_at)}</span></div>`).join(""):empty("badge-check","No violations","Nobody has violated membership rules.")}</div></div>`}

async function aBonus(){const r=await api("/api/admin/bonus");
  return `<div class="page">${aback("Daily bonus")}
  <div class="pad"><button class="btn btn-grn" data-act="a-bonus-form">${ic("circle-plus")} CREATE CODE</button></div>
  ${r.codes.length?`<div class="card" style="margin:12px 16px 0">${r.codes.map(c=>`<div class="act">
    <div class="aic" style="background:var(--grn-soft);color:var(--grn)">${ic("gift")}</div>
    <div class="grow"><b style="font-size:15px;letter-spacing:2px">${c.code}</b>
    <div class="tiny mut">+${bnb(c.reward_nano)} BNB · ${c.current_winners}${c.max_winners?"/"+c.max_winners:""} winners${c.expires_at?" · ends "+fmtT(c.expires_at):""}</div></div>
    <button class="tgl ${c.active?"on":""}" data-act="a-bonus-toggle" data-id="${c.id}"></button></div>`).join("")}</div>`
  :`<div class="card" style="margin:12px 16px 0">${empty("gift","No codes yet","Create a 4-digit bonus code.")}</div>`}</div>`}
function bonusFormSheet(){openModal(`<div class="mtitle">Create bonus code</div><div class="msub">Users claim with the 4-digit code. One claim per user.</div>
  <label class="lbl">4-digit code</label><div class="row"><input class="input" id="bc-code" maxlength="4" inputmode="numeric" placeholder="0000" style="flex:1;letter-spacing:6px;text-align:center;font-weight:800"/><button class="btn btn-ghost sm" data-act="a-bonus-rand">RANDOM</button></div>
  <label class="lbl">Reward (BNB)</label><input class="input" id="bc-reward" inputmode="decimal" placeholder="0.01"/>
  <div class="row" style="gap:10px"><div class="grow"><label class="lbl">Max winners (0 = unlimited)</label><input class="input" id="bc-max" inputmode="numeric" value="0"/></div>
  <div class="grow"><label class="lbl">Expiry (optional)</label><input class="input" id="bc-exp" type="datetime-local"/></div></div>
  <div class="mbtns"><button class="btn btn-ghost" data-act="close-modal">CANCEL</button><button class="btn btn-grn" data-act="a-bonus-save">CREATE</button></div>`)}

async function aAnn(){const r=await api("/api/admin/announcements");
  return `<div class="page">${aback("Announcements")}
  <div class="pad"><button class="btn btn-grn" data-act="a-ann-form">${ic("circle-plus")} NEW ANNOUNCEMENT</button></div>
  <div style="padding:12px 16px 0">${r.announcements.length?r.announcements.map(a=>`<div class="card ann"><div class="row"><div class="grow"><h4>${ic("megaphone","sm")} ${esc(a.title)}</h4></div>
    <button class="tgl ${a.active?"on":""}" data-act="a-ann-toggle" data-id="${a.id}"></button></div>
    <p>${esc(a.message)}</p><div class="row" style="margin-top:10px"><span class="tiny mut grow">${fmtD(a.created_at)}</span>
    <button class="btn btn-red sm" data-act="a-ann-del" data-id="${a.id}">${ic("trash-2","sm")}</button></div></div>`).join("")
  :`<div class="card">${empty("megaphone","No announcements","—")}</div>`}</div></div>`}
function annFormSheet(){openModal(`<div class="mtitle">New announcement</div>
  <label class="lbl">Title</label><input class="input" id="an-title" maxlength="160"/>
  <label class="lbl">Message</label><textarea class="input" id="an-msg" maxlength="1500"></textarea>
  <div class="row" style="margin-top:12px"><span class="chip" id="an-notify-chip" data-act="tf-flip2">NOTIFY ALL USERS VIA BOT</span></div>
  <div class="mbtns"><button class="btn btn-ghost" data-act="close-modal">CANCEL</button><button class="btn btn-grn" data-act="a-ann-save">PUBLISH</button></div>`);S.annNotify=false}

async function aNotify(){return `<div class="page">${aback("Send notification")}
  <div class="card" style="margin:14px 16px 0">
  <label class="lbl">Target (@username, Telegram ID, or "all")</label><input class="input" id="nt-target" placeholder="all"/>
  <label class="lbl">Title</label><input class="input" id="nt-title" maxlength="120"/>
  <label class="lbl">Message</label><textarea class="input" id="nt-msg" maxlength="1500"></textarea>
  <button class="btn btn-grn" style="margin-top:16px" data-act="a-notify-send">${ic("send")} SEND</button>
  <div class="tiny mut" style="margin-top:10px">Delivered in-app instantly and via the Telegram bot shortly after.</div></div></div>`}

async function aSupport(){const r=await api("/api/admin/support");
  return `<div class="page">${aback("Support inbox")}
  ${r.conversations.length?`<div class="card" style="margin:14px 16px 0">${r.conversations.map(c=>`<button class="mrow" style="padding:13px 0" data-act="a-sup-open" data-id="${c.id}">
    <span class="mic">${ic("headphones")}</span><span class="grow"><h4>@${esc(c.username||c.user_id)} · ${esc(c.first_name||"")}</h4>
    <p>${c.last_message?esc(String(c.last_message).slice(0,46))+(String(c.last_message).length>46?"…":""):(c.status+" · "+fmtT(c.updated_at))}</p></span>
    ${c.admin_unread?`<span class="cbadge" style="position:static">${c.admin_unread}</span>`:""}<span class="chip ${c.status==="open"?"grn":""}">${c.status}</span></button>`).join("")}</div>`
  :`<div class="card" style="margin:14px 16px 0">${empty("headphones","No conversations","Support messages will land here.")}</div>`}</div>`}
async function aSupportChat(cid){
  const r=await api("/api/admin/support/"+cid);S.supConv=r.conversation;S.supIdFor=cid;
  return `<div class="page"><div class="backrow"><button class="iconbtn" data-act="nav" data-p="a_support">${ic("chevron-left")}</button><h2>@${esc(r.conversation.username||r.conversation.user_id)}</h2><span class="grow"></span>
  <button class="btn ${r.conversation.status==="open"?"btn-red":"btn-grn"} sm" data-act="a-sup-status" data-id="${cid}" data-st="${r.conversation.status==="open"?"closed":"open"}">${r.conversation.status==="open"?"CLOSE":"REOPEN"}</button></div>
  <div class="pad" style="padding-left:16px;padding-right:16px"><div class="winfo ${r.conversation.status==="open"?"grn":"amber"}">${ic("info","sm")} Conversation is ${r.conversation.status}. ${r.conversation.status==="closed"?"User cannot reply until reopened.":""}</div></div>
  <div class="chat" id="chat">${r.messages.length?r.messages.map(m=>`<div class="bubble ${m.sender_role==="admin"?"me":"them"}">${esc(m.message)}<span class="t">${m.sender_role==="admin"?"Support · ":""}${fmtT(m.created_at)}</span></div>`).join(""):empty("message-circle","No messages","—")}</div>
  <div class="composer"><input class="input" id="chat-in" maxlength="1500" placeholder="Reply as support…"/><button class="sendbtn" data-act="a-sup-send" data-id="${cid}">${ic("send")}</button></div></div>`}
PAGES_AFTER.a_support_chat=()=>{scrollChat();S.timers.push(setInterval(async()=>{try{const r=await api("/api/admin/support/"+S.supIdFor);const c=$("#chat");if(c)c.innerHTML=r.messages.map(m=>`<div class="bubble ${m.sender_role==="admin"?"me":"them"}">${esc(m.message)}<span class="t">${m.sender_role==="admin"?"Support · ":""}${fmtT(m.created_at)}</span></div>`).join("")}catch(e){}},7000))};

async function aBrand(){const r=await api("/api/admin/branding");
  return `<div class="page">${aback("Branding")}
  <div class="card" style="margin:14px 16px 0;text-align:center">
    <div class="boot-gem" style="margin-bottom:14px">${r.has_logo?`<img src="/logo?v=${encodeURIComponent(r.logo_version||"")}"/>`:"U"}</div>
    <b>XIT BNB logo</b><div class="small mut" style="margin:6px 0 14px">${r.has_logo?"Active — shown in app, receipts and the bot.":"Default monogram in use."}</div>
    <label class="filepick" for="brand-file">${ic("upload")} <span id="brand-name">Upload PNG / JPG / WEBP (max 3 MB)</span></label>
    <input type="file" id="brand-file" accept="image/png,image/jpeg,image/webp" class="hidden"/>
    <div class="mbtns">${r.has_logo?`<button class="btn btn-red" data-act="a-brand-remove">${ic("trash-2")} REMOVE</button>`:""}<button class="btn btn-grn" data-act="a-brand-save">SAVE LOGO</button></div></div></div>`}
PAGES_AFTER.a_brand=()=>{const f=$("#brand-file");f&&f.addEventListener("change",e=>{const x=e.target.files[0];$("#brand-name").textContent=x?x.name+" ("+Math.round(x.size/1024)+" KB)":"Upload PNG / JPG / WEBP"})}

async function aSettings(){const r=await api("/api/admin/settings");const s=r.settings;
  const tonField=(k,l)=>`<div class="grow"><label class="lbl">${l}</label><input class="input stv" data-k="${k}" inputmode="decimal" value="${bnb(s[k])}"/></div>`;
  const numField=(k,l)=>`<div class="grow"><label class="lbl">${l}</label><input class="input stv" data-k="${k}" inputmode="numeric" value="${esc(s[k])}"/></div>`;
  const tgField=(k,l)=>`<div class="grow"><label class="lbl">${l}</label><input class="input stv" data-k="${k}" value="${esc(s[k])}"/></div>`;
  const tgl=(k,l)=>`<div class="rrow"><span>${l}</span><button class="tgl stg ${s[k]==="1"?"on":""}" data-k="${k}"></button></div>`;
  const sel=(k,l,opts)=>`<label class="lbl">${l}</label><select class="input stv" data-k="${k}">${opts.map(o=>`<option ${s[k]===o?"selected":""}>${o}</option>`).join("")}</select>`;
  return `<div class="page">${aback("Settings")}
  <div class="card" style="margin:14px 16px 0"><b>Rewards</b>
    <div class="row" style="gap:10px">${tonField("task_default_reward_nano","Default task reward (BNB)")}${tonField("referral_reward_nano","Referral reward (BNB)")}</div>
    <div class="row" style="gap:10px">${numField("referral_min_tasks","Tasks to qualify referral")}</div></div>
  <div class="card" style="margin-top:12px"><b>Withdrawals</b>
    ${tgl("withdrawal_enabled","Withdrawal system enabled")}
    <div class="row" style="gap:10px">${tonField("min_withdrawal_nano","Minimum withdrawal (BNB)")}${tonField("withdrawal_fee_nano","Fee (BNB)")}</div>
    <div class="row" style="gap:10px">${numField("min_approved_tasks","Min approved tasks")}</div>
    <div class="row" style="gap:10px"><div class="grow"><label class="lbl">Window start</label><input class="input stv" data-k="withdrawal_start" value="${esc(s.withdrawal_start)}"/></div>
    <div class="grow"><label class="lbl">Window end</label><input class="input stv" data-k="withdrawal_end" value="${esc(s.withdrawal_end)}"/></div></div>
    ${sel("withdrawal_timezone","Timezone",r.timezones)}</div>
  <div class="card" style="margin-top:12px"><b>Membership monitoring</b>
    ${tgl("membership_monitor_enabled","Monitor rewarded membership tasks")}
    ${sel("membership_monitor_delay_hours","Re-check delay (hours)",["1","2","3","6","12","24"])}</div>
  <div class="card" style="margin-top:12px"><b>Platform</b>
    ${tgl("force_join_enabled","Force-join required")}${tgl("streak_enabled","Daily streaks")}
    ${tgField("force_join_channel","Force-join channel")}${tgField("app_name","App name")}</div>
  <div class="pad"><div class="winfo" style="margin:0 0 12px">${ic("info","sm")} ${esc(r.auto_payout.reason)}</div>
  <button class="btn btn-grn" data-act="a-settings-save">${ic("check")} SAVE SETTINGS</button></div></div>`}
function settingsSave(){
  $$(".stg").forEach(b=>{S._st=S._st||{};S._st[b.dataset.k]=b.classList.contains("on")?"1":"0"});
  const payload={...(S._st||{})};
  $$(".stv").forEach(i=>{let v=i.value.trim();if(/_nano$/.test(i.dataset.k)&&v&&!v.includes("."))v=v+".0";payload[i.dataset.k]=v});
  return api("/api/admin/settings",{method:"POST",json:payload}).then(r=>{toast("Settings saved ("+r.changed.length+" changed)");S._st={}})
    .catch(e=>toast(e.message,false))}

async function aAudit(){const r=await api("/api/admin/audit");
  return `<div class="page">${aback("Audit log")}
  <div class="card" style="margin:14px 16px 0">${r.logs.length?r.logs.map(l=>`<div class="act">
    <div class="aic" style="background:var(--panel2);color:var(--mut)">${ic("scroll-text")}</div>
    <div class="grow"><b style="font-size:12.5px">${esc(l.action)}</b><div class="tiny mut">${esc(l.target||"")} ${l.details?"· "+esc(l.details):""}</div></div>
    <div style="text-align:right"><div class="tiny mut">@${esc(l.admin_username||l.admin_id)}</div><div class="tiny mut">${fmtT(l.created_at)}</div></div></div>`).join("")
  :empty("scroll-text","No audit entries","—")}</div></div>`}

PAGES_AFTER.wallet=()=>{const w=S.walletData;if(!w||!w.window)return;let s=w.window.seconds_until_change||0;
  const fmt=x=>{x=Math.max(0,x);const h=Math.floor(x/3600),m=Math.floor(x%3600/60),ss=x%60;return(h?h+"h ":"")+String(m).padStart(2,"0")+"m "+String(ss).padStart(2,"0")+"s"};
  const set=()=>{const e=$("#wd-count");if(e)e.textContent="next change in "+fmt(s)};set();
  S.timers.push(setInterval(()=>{s=Math.max(0,s-1);set()},1000))};

/* ---------- admin actions ---------- */
Object.assign(ACT,{
 "a-user-search":()=>{S.aq=$("#a-user-q").value.trim();$("#a-users-list").innerHTML=skel(2,70);
   aUsersList(S.aq).then(h=>{$("#a-users-list").innerHTML=h;icons()})},
 "a-user":d=>navTo("a_user",+d.id),
 "a-status":async d=>{try{await api(`/api/admin/users/${d.id}/status`,{method:"POST",json:{action:d.a}});toast("Status updated");navTo("a_user",+d.id)}catch(e){toast(e.message,false)}},
 "a-adjust":d=>adjustSheet(+d.id,d.dir),
 "a-adjust-go":async(d,el)=>{el.disabled=true;try{await api(`/api/admin/users/${d.id}/adjust`,{method:"POST",json:{amount:$("#adj-amt").value,direction:d.dir,reason:$("#adj-why").value}});closeModal();toast("Balance updated");navTo("a_user",+d.id)}catch(e){toast(e.message,false);el.disabled=false}},
 "a-task-form":d=>{const t=d.id?S.atasks.find(x=>x.id===+d.id):null;if(d.id&&!S.defReward)S.defReward="0.03";taskFormSheet(t)},
 "tf-flip":(d,el)=>{S.tfFlags[d.k]=!S.tfFlags[d.k];el.classList.toggle("grn",S.tfFlags[d.k])},
 "tf-flip2":(d,el)=>{S.annNotify=!S.annNotify;el.classList.toggle("grn",S.annNotify)},
 "a-task-save":d=>taskSave(d.id||null),
 "a-task-toggle":async d=>{try{await api(`/api/admin/tasks/${d.id}/toggle`,{method:"POST",json:{}});navTo("a_tasks")}catch(e){toast(e.message,false)}},
 "a-task-del":d=>openModal(`<div class="mtitle">Delete task?</div><div class="msub">This cannot be undone. Tasks with completions cannot be deleted — deactivate them instead.</div>
   <div class="mbtns"><button class="btn btn-ghost" data-act="close-modal">CANCEL</button><button class="btn btn-red" data-act="a-task-delgo" data-id="${d.id}">DELETE</button></div>`),
 "a-task-delgo":async d=>{try{await api(`/api/admin/tasks/${d.id}/delete`,{method:"POST",json:{}});closeModal();toast("Task deleted");navTo("a_tasks")}catch(e){toast(e.message,false)}},
 "a-sub-filter":d=>{S.subFilter=d.f;navTo("a_subs")},
 "a-sub-view":d=>subView(+d.id),
 "open-blob":d=>window.open(d.url,"_blank"),
 "a-sub-approve":async(d,el)=>{el.disabled=true;try{await api(`/api/admin/submissions/${d.id}/approve`,{method:"POST",json:{}});closeModal();toast("Approved — reward credited");navTo("a_subs")}catch(e){toast(e.message,false);el.disabled=false}},
 "a-sub-reject":async(d,el)=>{el.disabled=true;try{await api(`/api/admin/submissions/${d.id}/reject`,{method:"POST",json:{reason:($("#rej-why")||{}).value||""}});closeModal();toast("Rejected");navTo("a_subs")}catch(e){toast(e.message,false);el.disabled=false}},
 "a-wd-filter":d=>{S.wdFilter=d.f;navTo("a_wds")},
 "a-wd-view":d=>wdView(+d.id),
 "a-wd-process":async(d,el)=>{el.disabled=true;try{await api(`/api/admin/withdrawals/${d.id}/process`,{method:"POST",json:{}});closeModal();toast("Marked processing");navTo("a_wds")}catch(e){toast(e.message,false);el.disabled=false}},
 "a-wd-reject":d=>openModal(`<div class="mtitle">Reject withdrawal</div><div class="msub">Reserved funds return to the user automatically.</div>
   <label class="lbl">Reason (required)</label><input class="input" id="wd-rej-why" maxlength="300"/>
   <div class="mbtns"><button class="btn btn-ghost" data-act="close-modal">CANCEL</button><button class="btn btn-red" data-act="a-wd-rejectgo" data-id="${d.id}">REJECT + REFUND</button></div>`),
 "a-wd-rejectgo":async(d,el)=>{el.disabled=true;try{await api(`/api/admin/withdrawals/${d.id}/reject`,{method:"POST",json:{reason:$("#wd-rej-why").value}});closeModal();toast("Rejected & refunded");navTo("a_wds")}catch(e){toast(e.message,false);el.disabled=false}},
 "a-wd-paidform":d=>wdPaidForm(+d.id),
 "a-wd-paid":async(d,el)=>{el.disabled=true;const fd=new FormData();fd.append("tx_hash",($("#wp-tx")||{}).value||"");
   const f=$("#wp-file")&&$("#wp-file").files[0];if(f)fd.append("proof",f);
   try{await api(`/api/admin/withdrawals/${d.id}/mark-paid`,{method:"POST",body:fd});closeModal();toast("Marked paid — receipt posted");navTo("a_wds")}catch(e){toast(e.message,false);el.disabled=false}},
 "a-wd-proof":async(d,el)=>{try{const b=await fetchBlob("/api/admin/wproof/"+d.id);const url=URL.createObjectURL(b);
   $("#wd-proof-box").innerHTML=b.type.startsWith("image/")?`<img class="proofview" src="${url}"/>`:`<button class="btn btn-ghost sm" data-act="open-blob" data-url="${url}">OPEN PROOF (${esc(b.type)})</button>`;icons()}catch(e){toast(e.message,false)}},
 "a-bonus-form":()=>bonusFormSheet(),
 "a-bonus-rand":()=>{$("#bc-code").value=String(Math.floor(1000+Math.random()*9000))},
 "a-bonus-save":async(d,el)=>{el.disabled=true;let exp=$("#bc-exp").value;if(exp)exp=new Date(exp).toISOString();
   try{await api("/api/admin/bonus",{method:"POST",json:{code:$("#bc-code").value,reward:$("#bc-reward").value,max_winners:parseInt($("#bc-max").value||"0",10),expires_at:exp}});closeModal();toast("Code created");navTo("a_bonus")}catch(e){toast(e.message,false);el.disabled=false}},
 "a-bonus-toggle":async d=>{try{await api(`/api/admin/bonus/${d.id}/toggle`,{method:"POST",json:{}});navTo("a_bonus")}catch(e){toast(e.message,false)}},
 "a-ann-form":()=>annFormSheet(),
 "a-ann-save":async(d,el)=>{el.disabled=true;try{const r=await api("/api/admin/announcements",{method:"POST",json:{title:$("#an-title").value,message:$("#an-msg").value,notify:S.annNotify}});closeModal();toast("Published"+(r.broadcasted?" — sent to "+r.broadcasted+" users":""));navTo("a_ann")}catch(e){toast(e.message,false);el.disabled=false}},
 "a-ann-toggle":async d=>{try{await api(`/api/admin/announcements/${d.id}/toggle`,{method:"POST",json:{}});navTo("a_ann")}catch(e){toast(e.message,false)}},
 "a-ann-del":async d=>{try{await api(`/api/admin/announcements/${d.id}/delete`,{method:"POST",json:{}});navTo("a_ann")}catch(e){toast(e.message,false)}},
 "a-notify-send":async(d,el)=>{el.disabled=true;try{const r=await api("/api/admin/notify",{method:"POST",json:{target:$("#nt-target").value,title:$("#nt-title").value,message:$("#nt-msg").value}});toast(r.broadcast?"Broadcast to "+r.count+" users":"Sent to user")}catch(e){toast(e.message,false)}el.disabled=false},
 "a-sup-open":d=>navTo("a_support_chat",+d.id),
 "a-sup-send":async d=>{const inp=$("#chat-in");const v=(inp.value||"").trim();if(!v)return;inp.value="";
   try{await api(`/api/admin/support/${d.id}/messages`,{method:"POST",json:{message:v}});navTo("a_support_chat",+d.id)}catch(e){toast(e.message,false)}},
 "a-sup-status":async d=>{try{await api(`/api/admin/support/${d.id}/status`,{method:"POST",json:{status:d.st}});toast("Conversation "+d.st);navTo("a_support_chat",+d.id)}catch(e){toast(e.message,false)}},
 "a-brand-save":async(d,el)=>{const f=$("#brand-file")&&$("#brand-file").files[0];if(!f){toast("Choose a logo file first",false);return}
   if(f.size>3*1024*1024){toast("Max 3 MB",false);return}el.disabled=true;const fd=new FormData();fd.append("logo",f);
   try{await api("/api/admin/branding",{method:"POST",body:fd});toast("Logo updated — app will refresh");setTimeout(()=>location.reload(),700)}catch(e){toast(e.message,false);el.disabled=false}},
 "a-brand-remove":async()=>{try{await api("/api/admin/branding",{method:"DELETE"});toast("Logo removed");setTimeout(()=>location.reload(),700)}catch(e){toast(e.message,false)}},
 "a-settings-save":()=>settingsSave(),
});

/* ---------- TASK DETAIL / WITHDRAW PAGES ---------- */
async function pTaskD(id){
  let t=(S.tasks||[]).find(x=>x.id===+id);
  if(!t){try{const r=await api("/api/tasks");S.tasks=r.tasks;t=r.tasks.find(x=>x.id===+id)}catch(e){}}
  if(!t)return `<div class="page"><div class="backrow"><button class="iconbtn" data-act="nav" data-p="tasks">${ic("chevron-left")}</button><h2>Task</h2></div>
    <div class="card" style="margin:14px 16px 0">${empty("list-checks","Task not found","It may have expired or been removed.")}</div></div>`;
  const m=TMETA[t.type]||TMETA.custom_proof;const sub=t.submission;let cta="";
  if(t.completed)cta=`<button class="btn btn-ghost" disabled>${ic("badge-check")} COMPLETED — REWARD PAID</button>`;
  else if(t.full)cta=`<button class="btn btn-ghost" disabled>${ic("circle-x")} SLOTS FULL</button>`;
  else if(sub&&sub.status==="pending")cta=`<button class="btn btn-amber" disabled>${ic("hourglass")} PROOF IN REVIEW</button>`;
  else if(sub&&sub.status==="rejected")cta=`<button class="btn btn-grn" data-act="proof-sheet" data-id="${t.id}">${ic("upload")} RE-SUBMIT PROOF</button>`;
  else if(t.verification_method==="telegram")cta=S.started[t.id]
    ?`<button class="btn btn-ghost" data-act="task-open" data-id="${t.id}">${ic("external-link")} OPEN AGAIN</button><button class="btn btn-grn" data-act="task-verify" data-id="${t.id}">${ic("shield-check")} VERIFY</button>`
    :`<button class="btn btn-grn" data-act="task-start" data-id="${t.id}">${ic("play")} START TASK</button>`;
  else cta=(t.url?`<button class="btn btn-ghost" data-act="task-open" data-id="${t.id}">${ic("external-link")} OPEN TASK</button>`:"")+`<button class="btn btn-grn" data-act="proof-sheet" data-id="${t.id}">${ic("camera")} SUBMIT PROOF</button>`;
  const rr=(k,v)=>`<div class="rrow"><span>${k}</span><b>${v}</b></div>`;
  return `<div class="page"><div class="backrow"><button class="iconbtn" data-act="nav" data-p="tasks">${ic("chevron-left")}</button><h2>Task details</h2></div>
  <div class="hero"><div class="row"><div class="task tic${m.tg?" tg":""}" style="margin:0;width:52px;height:52px;border-radius:17px;display:flex;align-items:center;justify-content:center">${ic(m.i,"lg")}</div>
    <div class="grow"><b style="font-size:17px">${esc(t.title)}</b><div class="small mut">${m.l}</div></div></div>
    <div style="margin-top:14px;font-size:32px;font-weight:900;color:var(--grn)">+${bnb(t.reward_nano)} <span style="font-size:15px">BNB</span></div></div>
  ${t.description?`<div class="card" style="margin:14px 16px 0"><b>About this task</b><div class="small mut" style="margin-top:6px;white-space:pre-wrap">${esc(t.description)}</div></div>`:""}
  ${t.instructions?`<div class="card" style="margin:12px 16px 0"><b>Instructions</b><div class="small mut" style="margin-top:6px;white-space:pre-wrap">${esc(t.instructions)}</div></div>`:""}
  <div class="card" style="margin:12px 16px 0">
    ${rr("Type",m.l)}
    ${t.telegram_target?rr("Target",`<code style="font-size:12px">${esc(t.telegram_target)}</code>`):""}
    ${t.url?rr("Link",`<span style="color:var(--grn);word-break:break-all;font-size:12px">${esc(t.url)}</span>`):""}
    ${rr("Verification",t.verification_method==="telegram"?"Automatic · Telegram API":"Manual proof review")}
    ${t.max_completions?rr("Completion limit",`${t.current_completions} of ${t.max_completions}`):rr("Completion limit","Unlimited")}
    ${t.max_completions?rr("Slots remaining",String(Math.max(0,t.max_completions-t.current_completions))):""}
    ${t.expires_at?rr("Expires",fmtT(t.expires_at)):""}
    ${rr("Proof",t.proof_required?"Screenshot required":"Not required")}
  </div>
  ${sub&&sub.status==="rejected"&&sub.reason?`<div class="card" style="margin:12px 16px 0"><div class="winfo red" style="margin:0">${ic("circle-alert","sm")} Rejected: ${esc(sub.reason)}</div></div>`:""}
  <div class="pad"><div class="tactions" style="margin-top:0">${cta}</div></div></div>`}

const parseBnbStr=s=>{s=String(s||"").trim();if(!/^\d+(\.\d{1,9})?$/.test(s))return null;const w=s.split(".");
  return BigInt(w[0])*NANO+BigInt((((w[1]||"")+"000000000").slice(0,9))||0)};
function fmtClock(hhmm){const p=(hhmm||"17:00").split(":");const a=+p[0],b=+(p[1]||0);const h12=((a+11)%12)+1;
  return `${h12}:${String(b).padStart(2,"0")} ${a<12?"AM":"PM"}`}

async function pWithdraw(){
  const w=await api("/api/wallet");S.walletData=w;const win=w.window;
  const bal=BigInt(w.balance_nano),fee=BigInt(w.withdrawal_fee_nano),min=BigInt(w.min_withdrawal_nano);
  const reqs=[{ok:w.approved_tasks>=w.min_approved_tasks,label:`${w.approved_tasks}/${w.min_approved_tasks} approved tasks`},
    {ok:bal>=min,label:`Min ${bnb(min)} BNB balance`},{ok:!!w.wallet_address,label:"BEP20 wallet saved"}];
  const canBase=reqs.every(r=>r.ok)&&win.enabled&&!w.active_withdrawal;
  return `<div class="page"><div class="backrow"><button class="iconbtn" data-act="nav" data-p="wallet">${ic("chevron-left")}</button><h2>Withdraw BNB</h2></div>
  <div class="wbal"><div class="tiny mut" style="letter-spacing:1.5px;font-weight:800">AVAILABLE BALANCE</div>
    <div class="v">${bnb(bal,4)}<span>BNB</span></div>
    <div class="tiny mut" style="margin-top:8px">Withdrawn so far: ${bnb(w.total_withdrawn_nano)} BNB</div></div>
  <div class="card" style="margin:14px 16px 0">
    ${win.enabled?(win.open
      ?`<div class="winfo grn" style="margin-top:0">${ic("circle-check","sm")} Withdrawals are OPEN now — closes ${esc(win.end)} (${esc(win.timezone)})</div>`
      :`<div class="winfo amber" style="margin-top:0">${ic("clock","sm")} Withdrawals open from ${fmtClock(win.start)} to ${fmtClock(win.end)} (${esc(win.timezone)}). <b id="wd-count"></b></div>`)
      :`<div class="winfo red" style="margin-top:0">${ic("circle-x","sm")} Withdrawals are temporarily disabled by the administrator.</div>`}
    <div class="row" style="margin-top:12px;gap:8px;flex-wrap:wrap">${reqs.map(r=>chk(r.ok,r.label)).join("")}</div>
    ${w.active_withdrawal?`<div class="winfo amber" style="margin-top:12px">${ic("hourglass","sm")} Active withdrawal ${esc(w.active_withdrawal.receipt_id)} — ${esc(w.active_withdrawal.status)}. Funds are reserved.</div>`:""}
  </div>
  <div class="card" style="margin:12px 16px 0"><b>Payout wallet (BNB Smart Chain · BEP20)</b>
    ${w.wallet_address?`<div class="addr"><code>${esc(w.wallet_address)}</code><button class="iconbtn" data-act="copy" data-txt="${esc(w.wallet_address)}">${ic("copy","sm")}</button></div>`
      :`<div class="winfo amber" style="margin-top:10px">${ic("wallet","sm")} Connect your BNB wallet on the Wallet page first.</div>
      <button class="btn btn-ghost" style="margin-top:12px" data-act="nav" data-p="wallet">${ic("link")} CONNECT WALLET</button>`}
  </div>
  <div class="card" style="margin:12px 16px 0">
    <label class="lbl" style="margin-top:0">Amount — minimum ${bnb(min)} BNB</label>
    <div class="row"><input class="input" id="wd-amt" inputmode="decimal" placeholder="0.0" style="flex:1" ${canBase?"":"disabled"}/>
      <button class="btn btn-ghost sm" data-act="wd-max" ${canBase?"":"disabled"}>MAX</button></div>
    <div class="rrow" style="margin-top:8px"><span>Network/platform fee</span><b>${bnb(fee)} BNB</b></div>
    <div class="rrow"><span>You receive</span><b id="wd-net" style="color:var(--grn)">—</b></div>
    <button class="btn btn-grn" style="margin-top:12px" data-act="wd-create" ${canBase?"":"disabled"}>${ic("arrow-down-to-line")} CONFIRM WITHDRAWAL</button>
    <div class="tiny mut" style="margin-top:10px;text-align:center">Network: BNB Smart Chain (BEP20). Payouts are manual and require admin approval. The server re-validates balance, limits, tasks, schedule and duplicates.</div>
  </div></div>`}
PAGES_AFTER.withdraw=()=>{if(typeof PAGES_AFTER.wallet==="function")PAGES_AFTER.wallet();
  const w=S.walletData;if(!w)return;const fee=BigInt(w.withdrawal_fee_nano);const inp=$("#wd-amt");
  const calc=()=>{const el=$("#wd-net");if(!el)return;const n=parseBnbStr(inp&&inp.value);
    if(n===null||n<=0n){el.textContent="—";return}const net=n-fee;el.textContent=(net>0n?bnb(net):"0")+" BNB"};
  inp&&inp.addEventListener("input",calc);calc()};
const NOTIF_NAV={reward:"wallet",task_rejected:"tasks",referral:"refs",withdrawal:"wallet",violation:"wallet",balance:"wallet",bonus:"home",announcement:"announce",support:"support",account:"more",admin:"notif"};
Object.assign(ACT,{
 "taskd-open":d=>navTo("taskd",+d.id),
 "receipt-proof":async d=>{try{const b=await fetchBlob("/api/admin/wproof/"+d.id);const url=URL.createObjectURL(b);
   openModal(`<div class="mtitle">Payment proof</div>${b.type.startsWith("image/")?`<img class="proofview" src="${url}"/>`
     :`<button class="btn btn-ghost" data-act="open-blob" data-url="${url}">${ic("file-text")} OPEN PROOF FILE (${esc(b.type||"file")})</button>`}
     <div class="mbtns"><button class="btn btn-grn" data-act="close-modal">CLOSE</button></div>`)}catch(e){toast(e.message,false)}},
});

/* ---------- registry / listeners / boot ---------- */
const PAGES={home:pHome,tasks:pTasks,wallet:pWallet,refs:pRefs,more:pMore,notif:pNotif,support:pSupport,announce:pAnnounce,taskd:pTaskD,withdraw:pWithdraw,
 admin:pAdmin,a_overview:aOverview,a_users:aUsers,a_user:aUser,a_tasks:aTasks,a_subs:aSubs,a_wds:aWds,a_refs:aRefs,
 a_member:aMember,a_bonus:aBonus,a_ann:aAnn,a_notify:aNotify,a_support:aSupport,a_support_chat:aSupportChat,
 a_brand:aBrand,a_settings:aSettings,a_audit:aAudit};
document.addEventListener("click",e=>{const el=e.target.closest("[data-act]");if(!el)return;const fn=ACT[el.dataset.act];
  if(!fn)return;e.preventDefault();Promise.resolve(fn(el.dataset,el)).catch(err=>toast((err&&err.message)||"Failed",false))});
document.addEventListener("click",e=>{const t=e.target.closest(".tgl.stg");if(t)t.classList.toggle("on")});
window.addEventListener("unhandledrejection",e=>{e.preventDefault();const r=e&&e.reason;if(r&&r.code==="unauthorized")return;toast((r&&r.message)||"Unexpected error — please retry",false)});
document.addEventListener("keydown",e=>{if(e.key==="Enter"&&e.target&&e.target.id==="chat-in"){e.preventDefault();
  const admin=S.page==="a_support_chat";if(admin){const b=document.querySelector('[data-act="a-sup-send"]');b&&b.click()}else sendChat()}});
window.addEventListener("DOMContentLoaded",()=>{boot().catch(()=>showGate("session"))});
})();
/*__APP_JS_2__*/
</script>
</body>
</html>"""


def render_mini_app():
    logo = db.get_logo()
    cfg = {
        "name": SETTINGS.get("app_name", "XIT BNB"),
        "tagline": SETTINGS.get("tagline", "Complete tasks. Earn BNB."),
        "supportUrl": "https://t.me/" + SETTINGS.get("support_username", "@TGCRYPTOUPDATEZZ").lstrip("@"),
        "promoteUrl": "https://t.me/" + SETTINGS.get("promote_contact", "@flashdevi").lstrip("@"),
        "channelUrl": "https://t.me/" + SETTINGS.get("force_join_channel", "@TGCRYPTOUPDATEZ").lstrip("@"),
        "logoV": (logo["updated_at"] if logo else ""),
    }
    return MINI_APP_HTML.replace("/*__CFG__*/{}", json.dumps(cfg))


# --------------------------------------------------------------------------- #
#  Web pages / assets
# --------------------------------------------------------------------------- #

@app.get("/")
def index():
    return Response(render_mini_app(), mimetype="text/html")


@app.get("/music.mp3")
def music_route():
    """Serve the optional background music file from the repository root."""
    return send_from_directory(os.path.dirname(os.path.abspath(__file__)), "music.mp3",
                               mimetype="audio/mpeg", conditional=True)


@app.get("/health")
def health():
    return jsonify({"ok": True, "service": "XIT BNB"})


@app.get("/logo")
def logo_route():
    logo = db.get_logo()
    if not logo:
        return Response(DEFAULT_ICON_PNG, mimetype="image/png",
                        headers={"Cache-Control": "public, max-age=300"})
    return Response(logo["data"], mimetype=logo["mime"],
                    headers={"Cache-Control": "no-cache"})


# --------------------------------------------------------------------------- #
#  Auth / core user API
# --------------------------------------------------------------------------- #

@app.post("/api/auth")
@require_auth
def api_auth():
    user = g.user
    created = bool(g.start_param) or False
    # referral deep link (only counts for brand-new users — handled in db layer)
    m = re.fullmatch(r"ref_(\d{1,20})", g.start_param or "")
    if m:
        # user exists now; treat as new only if it has no referrals row & no completions
        ref_id = int(m.group(1))
        is_new = db.completed_tasks_count(user["telegram_id"]) == 0 and \
            not db.q("SELECT 1 FROM referrals WHERE referred_id=?", (user["telegram_id"],), one=True) and \
            not user.get("referred_by")
        db.handle_referral(ref_id, user["telegram_id"], is_new)
        user = db.get_user(user["telegram_id"])
    streak = db.touch_streak(user["telegram_id"], SETTINGS.get("withdrawal_timezone", "Africa/Lagos")) \
        if SETTINGS.get("streak_enabled", "1") == "1" else db.get_streak(user["telegram_id"])
    fj = force_join_state(user["telegram_id"], fresh=False)
    payload = {
        "user": public_user(user),
        "is_admin": g.is_admin,
        "force_join": fj,
        "streak": streak,
        "unread_notifications": db.unread_notification_count(user["telegram_id"]),
        "support_unread": (db.get_or_create_conversation(user["telegram_id"]).get("user_unread") or 0),
        "bonus_active": db.active_bonus_exists(),
    }
    if g.is_admin:
        payload["admin_badges"] = {
            "submissions": db.q("SELECT COUNT(*) c FROM task_submissions WHERE status='pending'", one=True)["c"],
            "withdrawals": db.q("SELECT COUNT(*) c FROM withdrawals WHERE status='pending'", one=True)["c"],
            "support": db.q("SELECT COALESCE(SUM(admin_unread),0) s FROM support_conversations", one=True)["s"],
        }
    return ok(**payload)


@app.post("/api/force-join/verify")
@require_auth
def api_force_join_verify():
    """Re-check ALL required channels live. Unlocks only when every channel passes."""
    st = force_join_state(g.user["telegram_id"], fresh=True)
    if st.get("joined"):
        return ok(force_join=st)
    if st.get("missing"):
        return jsonify({"ok": False, "error": "not_joined",
                        "message": "You still need to join: " + ", ".join(st["missing"]),
                        "force_join": st}), 400
    return jsonify({"ok": False, "error": "verify_unavailable",
                    "message": st.get("verify_error", "Verification failed. Please retry."),
                    "force_join": st}), 502


@app.get("/api/dashboard")
@require_auth
def api_dashboard():
    uid = g.user["telegram_id"]
    ref = db.referral_stats(uid)
    return ok(
        user=public_user(g.user),
        completed_tasks=db.completed_tasks_count(uid),
        pending_tasks=db.pending_submissions_count(uid),
        referrals=ref,
        featured=db.featured_tasks_for_user(uid, 3),
        announcements=db.list_announcements(active_only=True, limit=3),
        activity=db.list_transactions(uid, 8),
        streak=db.get_streak(uid),
        bonus_active=db.active_bonus_exists(),
        active_withdrawal=db.active_withdrawal(uid))


# --------------------------------------------------------------------------- #
#  Tasks
# --------------------------------------------------------------------------- #

def task_out(t):
    reward = int(t["reward_nano"])
    return {"id": t["id"], "title": t["title"], "description": t.get("description") or "",
            "instructions": t.get("instructions") or "", "type": t["type"], "reward_nano": reward,
            "reward_ton": bnb_str(reward), "url": t.get("url") or "",
            "telegram_target": t.get("telegram_target") or "",
            "proof_required": bool(t.get("proof_required")), "verification_method": t.get("verification_method"),
            "max_completions": t.get("max_completions") or 0, "current_completions": t.get("current_completions") or 0,
            "expires_at": t.get("expires_at"), "active": bool(t.get("active")), "featured": bool(t.get("featured")),
            "completed": bool(t.get("completed", False)), "full": bool(t.get("full", False)),
            "submission": t.get("submission")}


@app.get("/api/tasks")
@require_auth
def api_tasks():
    return ok(tasks=[task_out(t) for t in db.list_tasks_for_user(g.user["telegram_id"])])


@app.post("/api/tasks/<int:task_id>/start")
@require_auth
def api_task_start(task_id):
    try:
        ensure_can_act()
    except db.BizError as e:
        return err(e.message, 403, e.code)
    t = db.get_task(task_id)
    if not t or not t["active"]:
        return err("Task is not available.", 404, "not_found")
    if t["expires_at"] and t["expires_at"] <= db.now():
        return err("Task has expired.", 400, "expired")
    if t["max_completions"] and t["current_completions"] >= t["max_completions"]:
        return err("This task has no remaining slots.", 400, "task_full")
    if db.q("SELECT 1 FROM task_completions WHERE task_id=? AND user_id=?", (task_id, g.user["telegram_id"]), one=True):
        return err("You already completed this task.", 400, "already_completed")
    url = t["url"] or ""
    if t["type"] in ("telegram_channel", "telegram_group") and t.get("telegram_target"):
        url = "https://t.me/" + norm_tg_target(t["telegram_target"]).lstrip("@")
    return ok(url=url, task=task_out({**t}))


@app.post("/api/tasks/<int:task_id>/verify")
@require_auth
def api_task_verify(task_id):
    try:
        ensure_can_act()
    except db.BizError as e:
        return err(e.message, 403, e.code)
    t = db.get_task(task_id)
    if not t or not t["active"]:
        return err("Task is not available.", 404, "not_found")
    if t["type"] not in ("telegram_channel", "telegram_group") or t.get("verification_method") != "telegram":
        return err("This task requires proof submission.", 400, "wrong_method")
    target = norm_tg_target(t.get("telegram_target"))
    if not target:
        return err("Task target is not configured.", 500, "misconfigured")
    joined, raw = check_membership(g.user["telegram_id"], target, fresh=True)
    if joined is None:
        return err("Could not verify with Telegram right now. Please try again.", 502, "verify_unavailable")
    if not joined:
        return err("Join the channel/group first, then try again.", 400, "not_joined")
    uid = g.user["telegram_id"]
    try:
        with db.tx() as conn:
            completion_id, reward = db.complete_task(conn, t, uid)
            sub_cur = conn.execute(
                "INSERT OR IGNORE INTO task_submissions (task_id, user_id, status, created_at, updated_at) "
                "VALUES (?,?, 'approved', ?, ?)", (task_id, uid, db.now(), db.now()))
        if SETTINGS.get("membership_monitor_enabled", "1") == "1":
            db.queue_membership_monitor(uid, target, task_id, completion_id, reward,
                                        SETTINGS.get("membership_monitor_delay_hours", "6"))
    except db.BizError as e:
        code = 409 if e.code in ("already_completed", "task_full") else 400
        return err(e.message, code, e.code)
    return ok(reward_nano=int(reward), reward_ton=bnb_str(reward))


@app.post("/api/tasks/<int:task_id>/submit")
@require_auth
def api_task_submit(task_id):
    try:
        ensure_can_act()
    except db.BizError as e:
        return err(e.message, 403, e.code)
    t = db.get_task(task_id)
    if not t or not t["active"]:
        return err("Task is not available.", 404, "not_found")
    if t.get("verification_method") != "proof":
        return err("This task is verified automatically.", 400, "wrong_method")
    if t["max_completions"] and t["current_completions"] >= t["max_completions"]:
        return err("This task has no remaining slots.", 400, "task_full")
    up, msg = read_upload("proof", PROOF_MIMES, MAX_PROOF_BYTES)
    if msg:
        return err(msg, 400, "bad_file")
    comment = (request.form.get("comment") or "")[:500]
    uid = g.user["telegram_id"]
    try:
        db.submit_proof(t, uid, up["mime"], up["data"], up["filename"], comment)
    except db.BizError as e:
        return err(e.message, 409 if e.code in ("already_completed", "already_pending") else 400, e.code)
    for admin_id in ADMIN_IDS:
        db.add_notification(admin_id, "admin", "New proof submission",
                            f'{g.user.get("username") or uid} submitted proof for “{t["title"]}”.')
    return ok()


# --------------------------------------------------------------------------- #
#  Wallet / BEP20 wallet / withdrawals
# --------------------------------------------------------------------------- #

@app.get("/api/wallet")
@require_auth
def api_wallet():
    uid = g.user["telegram_id"]
    u = g.user
    window = withdrawal_window()
    min_tasks = int(SETTINGS.get("min_approved_tasks", "2"))
    done = db.completed_tasks_count(uid)
    return ok(
        balance_nano=u["balance_nano"], total_earned_nano=u["total_earned_nano"],
        total_withdrawn_nano=u["total_withdrawn_nano"], wallet_address=u.get("wallet_address"),
        min_withdrawal_nano=int(SETTINGS.get("min_withdrawal_nano", "100000000")),
        withdrawal_fee_nano=int(SETTINGS.get("withdrawal_fee_nano", "0")),
        min_approved_tasks=min_tasks, approved_tasks=done,
        window=window, active_withdrawal=db.active_withdrawal(uid),
        bep20=True, auto_payout=False,
        withdrawals=[withdrawal_out(w, mine=True) for w in db.user_withdrawals(uid, 20)])


def withdrawal_out(w, mine=False):
    return {"id": w["id"], "receipt_id": w["receipt_id"], "amount_nano": w["amount_nano"],
            "fee_nano": w["fee_nano"], "net_nano": w["net_nano"],
            "wallet_masked": mask_wallet(w["wallet_address"]), "status": w["status"],
            "reject_reason": w.get("reject_reason"), "tx_hash": w.get("tx_hash"),
            "manual": bool(w.get("manual")), "created_at": w["created_at"],
            "processed_at": w.get("processed_at"),
            "username": w.get("username") if not mine else g.user.get("username"),
            "user_id": w["user_id"]}


@app.post("/api/wallet/connect")
@require_auth
def api_wallet_connect():
    body = request.get_json(silent=True) or {}
    addr = (body.get("address") or "").strip()
    if not valid_wallet(addr):
        return err("Invalid BEP20 address. Enter a 0x address with 40 hexadecimal characters.", 400, "bad_address")
    with db.tx() as conn:
        conn.execute("UPDATE users SET wallet_address=? WHERE telegram_id=?", (addr, g.user["telegram_id"]))
    return ok(wallet_address=addr)


@app.post("/api/wallet/disconnect")
@require_auth
def api_wallet_disconnect():
    with db.tx() as conn:
        conn.execute("UPDATE users SET wallet_address=NULL WHERE telegram_id=?", (g.user["telegram_id"],))
    return ok()


@app.get("/api/transactions")
@require_auth
def api_transactions():
    return ok(transactions=db.list_transactions(g.user["telegram_id"], 60))


@app.post("/api/withdrawals")
@require_auth
def api_withdrawal_create():
    try:
        ensure_can_act()
    except db.BizError as e:
        return err(e.message, 403, e.code)
    body = request.get_json(silent=True) or {}
    amount = parse_bnb(body.get("amount")) if body.get("amount") is not None else None
    if amount is None:
        return err("Enter a valid BNB amount.", 400, "bad_amount")
    uid = g.user["telegram_id"]
    u = db.get_user(uid)
    wallet = (body.get("wallet") or u.get("wallet_address") or "").strip()
    if not wallet or not valid_wallet(wallet):
        return err("Save a valid BEP20 wallet address first.", 400, "no_wallet")
    window = withdrawal_window()
    if not window["enabled"]:
        return err("Withdrawals are currently disabled by the administrator.", 400, "wd_disabled")
    if not window["open"]:
        return err(f"Withdrawals open daily {window['start']}–{window['end']} ({window['timezone']}).", 400, "wd_closed")
    min_wd = int(SETTINGS.get("min_withdrawal_nano", "100000000"))
    if amount < min_wd:
        return err(f"Minimum withdrawal is {bnb_str(min_wd)} BNB.", 400, "below_min")
    min_tasks = int(SETTINGS.get("min_approved_tasks", "2"))
    if db.completed_tasks_count(uid) < min_tasks:
        return err(f"You need at least {min_tasks} approved tasks to withdraw.", 400, "tasks_required")
    fee = int(SETTINGS.get("withdrawal_fee_nano", "0"))
    try:
        wd = db.create_withdrawal(uid, amount, fee, wallet)
    except db.BizError as e:
        return err(e.message, 409 if e.code == "active_exists" else 400, e.code)
    for admin_id in ADMIN_IDS:
        db.add_notification(admin_id, "admin", "New withdrawal request",
                            f"@{u.get('username') or uid} requested {bnb_str(amount)} BNB.")

    # Send the same manual payout request to the owner and the payout channel.
    # The withdrawal remains recorded even if Telegram delivery temporarily fails.
    try:
        safe_username = html.escape(("@" + u.get("username")) if u.get("username") else f"User ID: {uid}")
        payout_text = (
            "💎 <b>XIT BNB — PAYOUT REQUEST</b>\n\n"
            f"👤 <b>User:</b> {safe_username}\n"
            f"🆔 <b>Telegram ID:</b> <code>{uid}</code>\n"
            f"💰 <b>Amount:</b> {bnb_str(amount)} BNB\n"
            f"💳 <b>BNB Wallet:</b>\n<code>{html.escape(wallet)}</code>\n"
            f"🧾 <b>Request:</b> <code>{html.escape(str(wd['receipt_id']))}</code>\n\n"
            "⏳ <b>Status:</b> Pending manual payment"
        )

        # Owner's private Telegram chat. The owner must have started the bot.
        owner_result = tg_api(
            "sendMessage", chat_id=OWNER_CHAT_ID, text=payout_text,
            parse_mode="HTML", disable_web_page_preview=True
        )
        if not owner_result.get("ok"):
            log.warning("Could not DM owner about withdrawal %s: %s", wd.get("id"), owner_result)

        # Public payout channel. The bot must be an administrator allowed to post.
        channel_result = tg_api(
            "sendMessage", chat_id=PAYOUT_CHANNEL, text=payout_text,
            parse_mode="HTML", disable_web_page_preview=True
        )
        if not channel_result.get("ok"):
            log.warning("Could not post withdrawal %s to payout channel: %s", wd.get("id"), channel_result)
    except Exception:
        log.exception("Payout request notification failed")

    return ok(withdrawal=withdrawal_out(db.get_withdrawal(wd["id"]), mine=True))


@app.get("/api/withdrawals/<int:wid>/receipt")
@require_auth
def api_receipt(wid):
    w = db.get_withdrawal(wid)
    if not w:
        return err("Not found.", 404, "not_found")
    if w["user_id"] != g.user["telegram_id"] and not g.is_admin:
        return err("Forbidden.", 403, "forbidden")
    processed_by = None
    if w.get("processed_by"):
        pu = db.get_user(w["processed_by"])
        processed_by = ("@" + pu["username"]) if pu and pu.get("username") else w["processed_by"]
    proof = db.latest_withdrawal_proof(wid)
    return ok(receipt={
        "receipt_id": w["receipt_id"], "username": ("@" + w["username"]) if w.get("username") else str(w["user_id"]),
        "user_id": w["user_id"], "amount_ton": bnb_str(w["amount_nano"]), "fee_ton": bnb_str(w["fee_nano"]),
        "net_ton": bnb_str(w["net_nano"]), "wallet": mask_wallet(w["wallet_address"]),
        "wallet_full": w["wallet_address"] if (w["user_id"] == g.user["telegram_id"] or g.is_admin) else None,
        "status": w["status"], "created_at": w["created_at"], "processed_at": w.get("processed_at"),
        "processed_by": processed_by, "tx_hash": w.get("tx_hash"), "manual": bool(w.get("manual")),
        "proof_id": proof["id"] if proof else None, "app": SETTINGS.get("app_name", "XIT BNB")})


# --------------------------------------------------------------------------- #
#  Referrals / bonus / notifications / announcements / support
# --------------------------------------------------------------------------- #

@app.get("/api/referrals")
@require_auth
def api_referrals():
    uid = g.user["telegram_id"]
    stats = db.referral_stats(uid)
    rows = db.list_referrals(uid)
    app_link = MINIAPP_TME_URL
    if MINIAPP_TME_URL and "startapp=" not in MINIAPP_TME_URL:
        sep = "&" if "?" in MINIAPP_TME_URL else "?"
        app_link = f"{MINIAPP_TME_URL}{sep}startapp=ref_{uid}"
    bot_link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}" if BOT_USERNAME else app_link
    return ok(stats=stats,
              referrals=[{"username": r.get("username"), "first_name": r.get("first_name"),
                          "status": r["status"], "reward_nano": r["reward_nano"],
                          "created_at": r["created_at"]} for r in rows],
              link=app_link or bot_link,
              reward_nano=int(SETTINGS.get("referral_reward_nano", "30000000")),
              min_tasks=int(SETTINGS.get("referral_min_tasks", "1")))


@app.post("/api/bonus/claim")
@require_auth
def api_bonus_claim():
    try:
        ensure_can_act()
    except db.BizError as e:
        return err(e.message, 403, e.code)
    body = request.get_json(silent=True) or {}
    code = (body.get("code") or "").strip()
    if not re.fullmatch(r"\d{4}", code):
        return err("Bonus codes are 4 digits.", 400, "bad_code")
    try:
        reward = db.claim_bonus_code(g.user["telegram_id"], code)
    except db.BizError as e:
        return err(e.message, 400, e.code)
    return ok(reward_nano=int(reward), reward_ton=bnb_str(reward))


@app.get("/api/notifications")
@require_auth
def api_notifications():
    return ok(notifications=db.list_notifications(g.user["telegram_id"]),
              unread=db.unread_notification_count(g.user["telegram_id"]))


@app.post("/api/notifications/read")
@require_auth
def api_notifications_read():
    db.mark_notifications_read(g.user["telegram_id"])
    return ok()


@app.get("/api/announcements")
@require_auth
def api_announcements():
    return ok(announcements=db.list_announcements(active_only=True, limit=50))


@app.get("/api/support")
@require_auth
def api_support_get():
    conv = db.get_or_create_conversation(g.user["telegram_id"])
    db.support_mark_read(conv["id"], "user")
    return ok(conversation=conv, messages=db.list_conv_messages(conv["id"]),
              external=SETTINGS.get("support_username", "@TGCRYPTOUPDATEZZ"))


@app.post("/api/support/messages")
@require_auth
def api_support_send():
    if g.user["status"] == "banned":
        return err("Banned.", 403, "banned")
    body = request.get_json(silent=True) or {}
    conv = db.get_or_create_conversation(g.user["telegram_id"])
    try:
        msg = db.add_support_message(conv["id"], g.user["telegram_id"], "user", body.get("message") or "")
    except db.BizError as e:
        return err(e.message, 400, e.code)
    return ok(message=msg)


# --------------------------------------------------------------------------- #
#  ADMIN API
# --------------------------------------------------------------------------- #

@app.get("/api/admin/overview")
@require_admin
def api_admin_overview():
    return ok(stats=db.overview_stats())


@app.get("/api/admin/users")
@require_admin
def api_admin_users():
    qstr = request.args.get("q", "")
    users = db.search_users(qstr, 30)
    return ok(users=[{**public_user(u),
                      "completed_tasks": db.completed_tasks_count(u["telegram_id"])} for u in users])


@app.get("/api/admin/users/<int:uid>")
@require_admin
def api_admin_user(uid):
    u = db.get_user(uid)
    if not u:
        return err("User not found.", 404, "not_found")
    ref = db.referral_stats(uid)
    return ok(user=public_user(u), completed_tasks=db.completed_tasks_count(uid),
              pending_submissions=db.pending_submissions_count(uid),
              referrals=ref, transactions=db.list_transactions(uid, 15),
              withdrawals=[withdrawal_out(w) for w in db.user_withdrawals(uid, 10)])


@app.post("/api/admin/users/<int:uid>/status")
@require_admin
def api_admin_user_status(uid):
    body = request.get_json(silent=True) or {}
    action = body.get("action")
    mapping = {"ban": "banned", "unban": "active", "suspend": "suspended", "unsuspend": "active"}
    if action not in mapping:
        return err("Invalid action.", 400, "bad_action")
    if uid in ADMIN_IDS:
        return err("Cannot change an administrator's status.", 400, "protected")
    if not db.get_user(uid):
        return err("User not found.", 404, "not_found")
    db.set_user_status(uid, mapping[action])
    db.audit(g.user["telegram_id"], "USER_" + action.upper(), f"user:{uid}",
             (body.get("reason") or "")[:200])
    db.add_notification(uid, "account", "Account status updated",
                        f"Your account status is now: {mapping[action]}.")
    return ok()


@app.post("/api/admin/users/<int:uid>/adjust")
@require_admin
def api_admin_user_adjust(uid):
    body = request.get_json(silent=True) or {}
    amount = parse_bnb(body.get("amount"))
    direction = body.get("direction")
    reason = (body.get("reason") or "").strip()[:300]
    if amount is None or amount <= 0:
        return err("Enter a valid positive BNB amount.", 400, "bad_amount")
    if direction not in ("credit", "debit"):
        return err("Invalid direction.", 400, "bad_direction")
    if not reason:
        return err("A reason is required for balance changes.", 400, "reason_required")
    if not db.get_user(uid):
        return err("User not found.", 404, "not_found")
    delta = amount if direction == "credit" else -amount
    try:
        before, after = db.adjust_balance_manual(g.user["telegram_id"], uid, delta, reason)
    except db.BizError as e:
        return err(e.message, 400, e.code)
    return ok(before_nano=before, after_nano=after)


def task_payload(body):
    ttype = body.get("type")
    if ttype not in db.TASK_TYPES:
        raise db.BizError("bad_type", "Invalid task type.")
    title = (body.get("title") or "").strip()[:160]
    if not title:
        raise db.BizError("bad_title", "Title is required.")
    reward = parse_bnb(body.get("reward")) if not str(body.get("reward", "")).isdigit() else int(body.get("reward"))
    if reward is None or reward <= 0:
        raise db.BizError("bad_reward", "Reward must be a valid BNB amount.")
    vmethod = "telegram" if ttype in ("telegram_channel", "telegram_group") else "proof"
    proof_required = vmethod == "proof"
    expires_at = (body.get("expires_at") or "").strip()
    if expires_at:
        try:
            expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat(timespec="seconds")
        except Exception:
            raise db.BizError("bad_expiry", "Invalid expiry date.")
    target = norm_tg_target(body.get("telegram_target")) if ttype in ("telegram_channel", "telegram_group") else ""
    if ttype in ("telegram_channel", "telegram_group") and not target:
        raise db.BizError("bad_target", "Telegram target (@channel or chat id) is required.")
    url = (body.get("url") or "").strip()[:500]
    if vmethod == "proof" and ttype != "custom_proof" and not url:
        raise db.BizError("bad_url", "A task URL is required for this type.")
    return {"title": title, "description": (body.get("description") or "")[:600],
            "instructions": (body.get("instructions") or "")[:1200], "type": ttype,
            "reward_nano": reward, "url": url, "telegram_target": target,
            "proof_required": proof_required, "verification_method": vmethod,
            "max_completions": max(0, int(body.get("max_completions") or 0)),
            "expires_at": expires_at or None,
            "active": bool(body.get("active", True)), "featured": bool(body.get("featured", False))}


@app.get("/api/admin/tasks")
@require_admin
def api_admin_tasks():
    return ok(tasks=[task_out(t) for t in db.list_tasks_admin()],
              default_reward_ton=bnb_str(int(SETTINGS.get("task_default_reward_nano", "30000000"))))


@app.post("/api/admin/tasks")
@require_admin
def api_admin_task_create():
    try:
        data = task_payload(request.get_json(silent=True) or {})
        tid = db.create_task(data, g.user["telegram_id"])
    except db.BizError as e:
        return err(e.message, 400, e.code)
    return ok(id=tid)


@app.post("/api/admin/tasks/<int:task_id>")
@require_admin
def api_admin_task_update(task_id):
    if not db.get_task(task_id):
        return err("Task not found.", 404, "not_found")
    try:
        data = task_payload(request.get_json(silent=True) or {})
        db.update_task(task_id, data, g.user["telegram_id"])
    except db.BizError as e:
        return err(e.message, 400, e.code)
    return ok()


@app.post("/api/admin/tasks/<int:task_id>/toggle")
@require_admin
def api_admin_task_toggle(task_id):
    t = db.get_task(task_id)
    if not t:
        return err("Task not found.", 404, "not_found")
    db.set_task_active(task_id, not t["active"], g.user["telegram_id"])
    return ok(active=not t["active"])


@app.post("/api/admin/tasks/<int:task_id>/delete")
@require_admin
def api_admin_task_delete(task_id):
    try:
        db.delete_task(task_id, g.user["telegram_id"])
    except db.BizError as e:
        return err(e.message, 400, e.code)
    return ok()


@app.get("/api/admin/submissions")
@require_admin
def api_admin_submissions():
    return ok(submissions=db.list_submissions(request.args.get("status") or None))


@app.get("/api/admin/submissions/<int:sid>")
@require_admin
def api_admin_submission(sid):
    s = db.get_submission(sid)
    if not s:
        return err("Not found.", 404, "not_found")
    t = db.get_task(s["task_id"])
    u = db.get_user(s["user_id"])
    return ok(submission=s, task=task_out(t) if t else None,
              user=public_user(u) if u else None)


@app.get("/api/admin/proof/<int:sid>")
@require_admin
def api_admin_proof(sid):
    p = db.get_submission_proof(sid)
    if not p or not p.get("proof_data"):
        return err("No proof file.", 404, "not_found")
    return Response(p["proof_data"], mimetype=p["proof_mime"],
                    headers={"Content-Disposition": f'inline; filename="{p["proof_filename"]}"'})


@app.post("/api/admin/submissions/<int:sid>/approve")
@require_admin
def api_admin_approve(sid):
    try:
        res = db.decide_submission(sid, True, g.user["telegram_id"])
    except db.BizError as e:
        return err(e.message, 409 if e.code == "already_reviewed" else 400, e.code)
    return ok(**res)


@app.post("/api/admin/submissions/<int:sid>/reject")
@require_admin
def api_admin_reject(sid):
    reason = ((request.get_json(silent=True) or {}).get("reason") or "").strip()[:300]
    try:
        res = db.decide_submission(sid, False, g.user["telegram_id"], reason)
    except db.BizError as e:
        return err(e.message, 400, e.code)
    return ok(**res)


@app.get("/api/admin/withdrawals")
@require_admin
def api_admin_withdrawals():
    status = request.args.get("status") or None
    wds = db.list_withdrawals(status)
    out = []
    for w in wds:
        o = withdrawal_out(w)
        o["proof"] = db.latest_withdrawal_proof(w["id"])
        pb = db.get_user(w["processed_by"]) if w.get("processed_by") else None
        o["processed_by"] = ("@" + pb["username"]) if pb and pb.get("username") else w.get("processed_by")
        out.append(o)
    return ok(withdrawals=out, auto_payout=False)


@app.post("/api/admin/withdrawals/<int:wid>/process")
@require_admin
def api_admin_wd_process(wid):
    try:
        db.set_withdrawal_processing(wid, g.user["telegram_id"])
    except db.BizError as e:
        return err(e.message, 409, e.code)
    return ok()


@app.post("/api/admin/withdrawals/<int:wid>/reject")
@require_admin
def api_admin_wd_reject(wid):
    reason = ((request.get_json(silent=True) or {}).get("reason") or "").strip()[:300]
    if not reason:
        return err("A rejection reason is required.", 400, "reason_required")
    try:
        db.reject_withdrawal(wid, g.user["telegram_id"], reason)
    except db.BizError as e:
        return err(e.message, 409 if e.code == "bad_state" else 400, e.code)
    return ok()


@app.post("/api/admin/withdrawals/<int:wid>/mark-paid")
@require_admin
def api_admin_wd_paid(wid):
    """Manual payment only — never invents blockchain data. Optional REAL tx ref + proof."""
    tx_hash = (request.form.get("tx_hash") or "").strip()[:128]
    if tx_hash and not re.fullmatch(r"[A-Za-z0-9+/=_\-]{20,128}", tx_hash):
        return err("Invalid transaction reference format.", 400, "bad_tx")
    proof_id = None
    if "proof" in request.files and request.files["proof"].filename:
        up, msg = read_upload("proof", PROOF_MIMES, MAX_PROOF_BYTES)
        if msg:
            return err(msg, 400, "bad_file")
        try:
            wd = db.mark_withdrawal_paid(wid, g.user["telegram_id"], tx_hash=tx_hash or None, manual=True)
            proof_id = db.attach_withdrawal_proof(wid, up["mime"], up["data"], up["filename"], g.user["telegram_id"])
        except db.BizError as e:
            return err(e.message, 409 if e.code == "bad_state" else 400, e.code)
        _announce_payout(wd, up)
    else:
        try:
            wd = db.mark_withdrawal_paid(wid, g.user["telegram_id"], tx_hash=tx_hash or None, manual=True)
        except db.BizError as e:
            return err(e.message, 409 if e.code == "bad_state" else 400, e.code)
        _announce_payout(wd, None)
    return ok(withdrawal=withdrawal_out(db.get_withdrawal(wid)), proof_id=proof_id)


def _payout_wallet_mask(addr):
    a = str(addr or "")
    if len(a) <= 8:
        return a
    return a[:2] + "•" * 10 + a[-4:]


def _announce_payout(wd, proof_upload):
    """Premium branded payout receipt for the payout channel. Real data only — never fakes a hash."""
    try:
        channel = os.environ.get("PAYOUT_CHANNEL", SETTINGS.get("payout_channel", "@TGCRYPTOUPDATEZ"))
        username = ("@" + wd["username"]) if wd.get("username") else "user " + str(wd["user_id"])
        date_str = datetime.now(timezone.utc).strftime("%d %b %Y")
        sep = "━━━━━━━━━━━━━━━━━━"
        lines = [
            sep,
            "⚡ <b>XIT BNB</b>",
            "<b>PAYMENT CONFIRMED</b>",
            sep,
            "✅ <b>PAYMENT SUCCESSFUL</b>",
            "",
            f"🧾 <b>RECEIPT ID</b>\n<code>{wd['receipt_id']}</code>",
            "",
            f"👤 <b>USER</b>\n{username}",
            "",
            f"💎 <b>AMOUNT</b>\n{bnb_str(wd['amount_nano'])} BNB",
            "",
            f"💳 <b>FEE</b>\n{bnb_str(wd['fee_nano'])} BNB",
            "",
            f"💰 <b>NET PAID</b>\n<b>{bnb_str(wd['net_nano'])} BNB</b>",
            "",
            f"🔐 <b>WALLET</b>\n<code>{_payout_wallet_mask(wd['wallet_address'])}</code>",
            "",
            f"📅 <b>DATE</b>\n{date_str}",
            "",
            "🧾 <b>STATUS</b>\nPAID",
        ]
        if wd.get("tx_hash"):
            lines += ["", f"🔗 <b>TX REFERENCE</b>\n<code>{wd['tx_hash']}</code>"]
        lines += ["", sep, "🚀 <b>WANT TO EARN BNB TOO?</b>", sep]
        kb = {"inline_keyboard": [[{"text": "💎 OPEN XIT BNB", "url": MINIAPP_TME_URL}]]} \
            if MINIAPP_TME_URL else None
        if proof_upload and proof_upload["mime"].startswith("image/"):
            files = {"photo": (proof_upload["filename"], proof_upload["data"], proof_upload["mime"])}
            data = {"chat_id": channel, "caption": "\n".join(lines), "parse_mode": "HTML"}
            if kb:
                data["reply_markup"] = json.dumps(kb)
            requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
                          data=data, files=files, timeout=25)
        else:
            tg_api("sendMessage", chat_id=channel, text="\n".join(lines),
                   parse_mode="HTML", disable_web_page_preview=True, reply_markup=kb or {})
    except Exception as e:
        log.warning("payout announce failed: %s", e)


@app.get("/api/admin/wproof/<int:proof_id>")
@require_auth
def api_admin_wproof(proof_id):
    """Withdrawal proof file: only admins and the withdrawal owner may view it."""
    p = db.get_withdrawal_proof(proof_id)
    if not p:
        return err("Not found.", 404, "not_found")
    w = db.get_withdrawal(p["withdrawal_id"])
    if not g.is_admin and (not w or w["user_id"] != g.user["telegram_id"]):
        return err("Forbidden.", 403, "forbidden")
    return Response(p["data"], mimetype=p["mime"],
                    headers={"Content-Disposition": f'inline; filename="{p["filename"]}"'})


@app.get("/api/admin/referrals")
@require_admin
def api_admin_referrals():
    stats = db.overview_stats()
    return ok(top=db.admin_referral_overview(),
              totals={"total": stats["referrals_total"], "qualified": stats["referrals_qualified"]},
              reward_nano=int(SETTINGS.get("referral_reward_nano", "30000000")))


@app.get("/api/admin/membership")
@require_admin
def api_admin_membership():
    return ok(monitors=db.list_monitors(), violations=db.list_violations(),
              delay_hours=SETTINGS.get("membership_monitor_delay_hours", "6"),
              enabled=SETTINGS.get("membership_monitor_enabled", "1") == "1")


@app.get("/api/admin/bonus")
@require_admin
def api_admin_bonus():
    return ok(codes=db.list_bonus_codes())


@app.post("/api/admin/bonus")
@require_admin
def api_admin_bonus_create():
    body = request.get_json(silent=True) or {}
    code = (body.get("code") or "").strip()
    if not re.fullmatch(r"\d{4}", code):
        return err("Code must be exactly 4 digits.", 400, "bad_code")
    reward = parse_bnb(body.get("reward"))
    if reward is None or reward <= 0:
        return err("Reward must be a valid BNB amount.", 400, "bad_reward")
    max_winners = max(0, int(body.get("max_winners") or 0))
    expires_at = (body.get("expires_at") or "").strip()
    if expires_at:
        try:
            expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat(timespec="seconds")
        except Exception:
            return err("Invalid expiry.", 400, "bad_expiry")
    if db.q("SELECT 1 FROM daily_bonus_codes WHERE code=?", (code,), one=True):
        return err("This code already exists.", 400, "duplicate")
    cid = db.create_bonus_code(code, reward, max_winners, expires_at or None, g.user["telegram_id"])
    return ok(id=cid)


@app.post("/api/admin/bonus/<int:cid>/toggle")
@require_admin
def api_admin_bonus_toggle(cid):
    row = db.q("SELECT active FROM daily_bonus_codes WHERE id=?", (cid,), one=True)
    if not row:
        return err("Not found.", 404, "not_found")
    db.toggle_bonus_code(cid, not row["active"], g.user["telegram_id"])
    return ok(active=not row["active"])


@app.get("/api/admin/announcements")
@require_admin
def api_admin_announcements():
    return ok(announcements=db.list_announcements(limit=50))


@app.post("/api/admin/announcements")
@require_admin
def api_admin_announcement_create():
    body = request.get_json(silent=True) or {}
    title = (body.get("title") or "").strip()[:160]
    message = (body.get("message") or "").strip()[:1500]
    if not title or not message:
        return err("Title and message are required.", 400, "bad_input")
    aid = db.create_announcement(title, message, g.user["telegram_id"])
    broadcasted = 0
    if body.get("notify"):
        broadcasted = db.broadcast_notification("announcement", title, message)
        db.audit(g.user["telegram_id"], "ANNOUNCEMENT_BROADCAST", f"announcement:{aid}", f"{broadcasted} users")
    return ok(id=aid, broadcasted=broadcasted)


@app.post("/api/admin/announcements/<int:aid>/toggle")
@require_admin
def api_admin_announcement_toggle(aid):
    row = db.q("SELECT active FROM announcements WHERE id=?", (aid,), one=True)
    if not row:
        return err("Not found.", 404, "not_found")
    db.toggle_announcement(aid, not row["active"], g.user["telegram_id"])
    return ok(active=not row["active"])


@app.post("/api/admin/announcements/<int:aid>/delete")
@require_admin
def api_admin_announcement_delete(aid):
    db.delete_announcement(aid, g.user["telegram_id"])
    return ok()


@app.post("/api/admin/notify")
@require_admin
def api_admin_notify():
    body = request.get_json(silent=True) or {}
    title = (body.get("title") or "").strip()[:120]
    message = (body.get("message") or "").strip()[:1500]
    target = (body.get("target") or "").strip().lstrip("@")
    if not title or not message:
        return err("Title and message are required.", 400, "bad_input")
    if target.lower() == "all":
        n = db.broadcast_notification("announcement", title, message)
        db.audit(g.user["telegram_id"], "NOTIFY_BROADCAST", "all", f"{n} users")
        return ok(count=n, broadcast=True)
    u = db.q("SELECT * FROM users WHERE username=? OR CAST(telegram_id AS TEXT)=?",
             (target, target), one=True)
    if not u:
        return err("User not found.", 404, "not_found")
    db.add_notification(u["telegram_id"], "announcement", title, message)
    db.audit(g.user["telegram_id"], "NOTIFY_USER", f"user:{u['telegram_id']}", title)
    return ok(count=1, broadcast=False)


@app.get("/api/admin/support")
@require_admin
def api_admin_support():
    return ok(conversations=db.list_conversations())


@app.get("/api/admin/support/<int:cid>")
@require_admin
def api_admin_support_conv(cid):
    conv = db.get_conversation(cid)
    if not conv:
        return err("Not found.", 404, "not_found")
    db.support_mark_read(cid, "admin")
    return ok(conversation=conv, messages=db.list_conv_messages(cid))


@app.post("/api/admin/support/<int:cid>/messages")
@require_admin
def api_admin_support_send(cid):
    body = request.get_json(silent=True) or {}
    try:
        msg = db.add_support_message(cid, g.user["telegram_id"], "admin", body.get("message") or "")
    except db.BizError as e:
        return err(e.message, 400, e.code)
    db.support_mark_read(cid, "admin")
    return ok(message=msg)


@app.post("/api/admin/support/<int:cid>/status")
@require_admin
def api_admin_support_status(cid):
    status = (request.get_json(silent=True) or {}).get("status")
    if status not in ("open", "closed"):
        return err("Invalid status.", 400, "bad_status")
    db.support_set_status(cid, status, g.user["telegram_id"])
    return ok()


@app.get("/api/admin/branding")
@require_admin
def api_admin_branding():
    logo = db.get_logo()
    return ok(has_logo=bool(logo), logo_version=logo["updated_at"] if logo else None,
              app_name=SETTINGS.get("app_name", "XIT BNB"))


@app.post("/api/admin/branding")
@require_admin
def api_admin_branding_upload():
    up, msg = read_upload("logo", LOGO_MIMES, MAX_LOGO_BYTES)
    if msg:
        return err(msg, 400, "bad_file")
    db.set_logo(up["mime"], up["data"])
    db.audit(g.user["telegram_id"], "BRANDING_CHANGED", "logo", up["filename"])
    return ok()


@app.delete("/api/admin/branding")
@require_admin
def api_admin_branding_remove():
    db.delete_logo()
    db.audit(g.user["telegram_id"], "BRANDING_CHANGED", "logo", "removed")
    return ok()


SETTING_KEYS = {
    "app_name", "tagline",
    "task_default_reward_nano", "referral_reward_nano", "referral_min_tasks",
    "min_withdrawal_nano", "withdrawal_fee_nano", "min_approved_tasks",
    "withdrawal_enabled", "withdrawal_start", "withdrawal_end", "withdrawal_timezone",
    "membership_monitor_enabled", "membership_monitor_delay_hours",
    "streak_enabled", "force_join_enabled", "force_join_channel", "force_join_channels",
}


def _coerce_setting(key, value):
    v = str(value).strip()
    if key in ("task_default_reward_nano", "referral_reward_nano", "min_withdrawal_nano", "withdrawal_fee_nano"):
        n = parse_bnb(v) if not v.isdigit() else int(v)
        if n is None or n < 0:
            raise db.BizError("bad_value", f"Invalid BNB value for {key}.")
        return str(n)
    if key in ("referral_min_tasks", "min_approved_tasks"):
        if not v.isdigit() or int(v) > 1000:
            raise db.BizError("bad_value", f"Invalid number for {key}.")
        return str(int(v))
    if key in ("withdrawal_enabled", "membership_monitor_enabled", "streak_enabled", "force_join_enabled"):
        return "1" if v in ("1", "true", "on", True) else "0"
    if key in ("withdrawal_start", "withdrawal_end"):
        if not re.fullmatch(r"\d{1,2}:\d{2}", v):
            raise db.BizError("bad_value", "Time must be HH:MM.")
        return v
    if key == "withdrawal_timezone":
        if v not in TIMEZONES:
            raise db.BizError("bad_value", "Unsupported timezone.")
        return v
    if key == "membership_monitor_delay_hours":
        if v not in ("1", "2", "3", "6", "12", "24"):
            raise db.BizError("bad_value", "Delay must be one of 1,2,3,6,12,24 hours.")
        return v
    if key == "force_join_channel":
        if not re.fullmatch(r"@?[A-Za-z0-9_]{4,64}", v):
            raise db.BizError("bad_value", "Invalid channel username.")
        return v if v.startswith("@") else "@" + v
    if key in ("app_name", "tagline"):
        return v[:60] or db.DEFAULTS[key]
    return v[:200]


@app.get("/api/admin/settings")
@require_admin
def api_admin_settings():
    logo = db.get_logo()
    return ok(settings=db.get_settings(), has_logo=bool(logo),
              timezones=sorted(TIMEZONES),
              auto_payout={"enabled": False,
                           "reason": "On-chain automatic payouts require a configured signer wallet "
                                     "and BNB provider credentials. They are disabled in this build, "
                                     "so all payouts use the verified manual workflow."})


@app.post("/api/admin/settings")
@require_admin
def api_admin_settings_update():
    body = request.get_json(silent=True) or {}
    changed = []
    try:
        for key, value in body.items():
            if key not in SETTING_KEYS:
                continue
            coerced = _coerce_setting(key, value)
            if db.get_setting(key) != coerced:
                db.set_setting(key, coerced)
                changed.append(key)
    except db.BizError as e:
        return err(e.message, 400, e.code)
    if changed:
        reload_settings()
        db.audit(g.user["telegram_id"], "SETTINGS_CHANGED", ",".join(changed), "")
    return ok(changed=changed)


@app.get("/api/admin/audit")
@require_admin
def api_admin_audit():
    return ok(logs=db.list_audit())


@app.errorhandler(404)
def nf(e):
    if request.path.startswith("/api/"):
        return err("Not found.", 404, "not_found")
    return Response(render_mini_app(), mimetype="text/html")


@app.errorhandler(413)
def too_big(e):
    return err("File too large.", 413, "too_large")


@app.errorhandler(500)
def ise(e):
    log.exception("internal error: %s", e)
    return err("Something went wrong. Please try again.", 500, "internal")


# settings cache on import
if os.environ.get("SKIP_DB_INIT") != "1":
    db.init_db()
reload_settings()


if __name__ == "__main__":
    # Optional standalone Flask mode. For the complete Telegram bot + web app,
    # use `python bot.py` as the Render Web Service start command.
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "10000"))
    app.run(host=host, port=port, debug=False, use_reloader=False, threaded=True)

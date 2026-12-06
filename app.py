"""Telegram Public Channel Reader — Flask app for Liara
صفحه عمومی برای نمایش محتوا + صفحه ادمین محافظت‌شده با رمز برای تنظیم متغیرها."""
import os
import json
import socket
import threading
import time

try:  # fcntl فقط روی لینوکس است؛ روی ویندوز قفل ساده کافی است
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

import requests
from flask import (Flask, render_template, request, session,
                   redirect, url_for, jsonify, flash, send_from_directory, abort)

from store import Store
import scraper
import tg_client
import publisher
import products

# ---------- متغیرهای محیطی (در پنل Railway/لیارا تنظیم می‌شوند) ----------
# روی Railway یک Volume بچسبانید (مثلاً /data) و DATA_DIR را همان قرار دهید؛
# پیش‌فرض پوشه data کنار پروژه است تا اجرای محلی هم بدون تنظیم کار کند.
DATA_DIR        = os.environ.get("DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
ADMIN_PASSWORD  = os.environ.get("ADMIN_PASSWORD", "admin123")   # حتماً تغییر دهید
SECRET_KEY      = os.environ.get("SECRET_KEY", "change-me-please")
API_ID_ENV      = os.environ.get("API_ID", "")
API_HASH_ENV    = os.environ.get("API_HASH", "")
TG_SESSION_ENV  = os.environ.get("TG_SESSION", "")  # اختیاری: سشن آماده از محلی

app = Flask(__name__)
app.secret_key = SECRET_KEY
store = Store(DATA_DIR)

# ---------- متغیرهای هوش مصنوعی (پیش‌فرض از محیط، قابل بازنویسی از پنل) ----------
AI_API_BASE_URL = (os.environ.get("AI_API_BASE_URL") or "").strip().rstrip("/")
AI_API_KEY = (os.environ.get("AI_API_KEY") or "").strip()
AI_MODEL = (os.environ.get("AI_MODEL") or "").strip()


def ai_cfg() -> dict:
    """تنظیمات هوش مصنوعی: اول از store (پنل)، بعد از متغیر محیطی.
    خروجی: {base_url, api_key, model, vision}"""
    s = store.get_settings()
    return {
        "base_url": (s.get("ai_base_url") or AI_API_BASE_URL or "").strip().rstrip("/"),
        "api_key": (s.get("ai_api_key") or AI_API_KEY or "").strip(),
        "model": (s.get("ai_model") or AI_MODEL or "").strip(),
        "vision": bool(s.get("ai_vision", True)) and os.environ.get("VISION_ENABLED", "1") == "1",
    }


def ai_ready() -> bool:
    c = ai_cfg()
    return bool(c["base_url"] and c["api_key"] and c["model"])


# ---------- مسیر اتصال به تلگرام (رله اختیاری) ----------
_orig_getaddrinfo = socket.getaddrinfo


def apply_network_settings():
    """اعمال تنظیمات رله و IPv4 از تنظیمات ذخیره‌شده، در ماژول tg_client و شبکه سیستم.
    اگر پنل حالت none باشد ولی متغیر محیطی TG_PROXY ست شده باشد، از آن استفاده می‌شود."""
    s = store.get_settings()
    mode = s.get("relay_mode", "none")
    proxy = s.get("relay_proxy", "")
    base_url = s.get("relay_base_url", "")
    if mode == "none":
        env_proxy = (os.environ.get("TG_PROXY") or "").strip()
        if env_proxy:
            mode, proxy = "proxy", env_proxy
    tg_client.configure_relay(mode=mode, proxy=proxy, base_url=base_url)
    force_v4 = bool(s.get("force_ipv4"))
    if force_v4:
        if not getattr(socket, "_tg_force_v4_applied", False):
            def _v4_only(*args, **kwargs):
                return [r for r in _orig_getaddrinfo(*args, **kwargs)
                        if r[0] == socket.AF_INET]
            socket.getaddrinfo = _v4_only
            socket._tg_force_v4_applied = True
    elif getattr(socket, "_tg_force_v4_applied", False):
        socket.getaddrinfo = _orig_getaddrinfo
        socket._tg_force_v4_applied = False
    print(f"[net] relay_mode={mode} force_ipv4={force_v4}", flush=True)


apply_network_settings()


# ---------- پردازش هوشمند آرشیو ----------
def _is_generic_media_filename(filename: str) -> bool:
    low = (filename or "").strip().lower()
    if not low:
        return True
    stem, _ext = os.path.splitext(low)
    if stem.isdigit():
        return True
    return stem.startswith(("media-", "animation-", "photo_", "video_", "img_", "doc_"))


def enrich_message(msg: dict, channel: str) -> dict:
    """عنوان و دسته‌بندی قابل استفاده در آرشیو؛ در صورت تنظیم API از مدل سازگار با OpenAI کمک می‌گیرد."""
    filename = msg.get("media_name") or ""
    text_body = (msg.get("text") or "").strip()
    fallback_title = filename or (text_body[:90] if text_body else
                                  {"photo": "تصویر تلگرام", "video": "ویدئو تلگرام",
                                   "audio": "فایل صوتی تلگرام", "document": "فایل تلگرام"}.get(
                                       msg.get("has_media"), "پیام تلگرام"))
    msg.setdefault("title", fallback_title)
    msg.setdefault("description", text_body)
    msg.setdefault("category", guess_category(filename, text_body, msg.get("has_media")))
    msg.setdefault("tags", [])
    cfg = ai_cfg()
    if not (cfg["base_url"] and cfg["api_key"] and cfg["model"]):
        msg["ai_status"] = "fallback"
        return msg
    # برای عکس/ویدئوهای بدون متن و با نام فایل عمومی (مثل 46518.jpg یا media-0.mp4)
    # فراخوانی AI متنی بی‌فایده است؛ متادیتا در مرحله گروه‌بندی محصول یا بینایی پر می‌شود.
    if not text_body and msg.get("has_media") in ("photo", "video") and _is_generic_media_filename(filename):
        msg["ai_status"] = "fallback"
        return msg
    try:
        prompt = (
            "برای آرشیو فایل‌های یک کانال تلگرام، از اطلاعات زیر متادیتا بساز. "
            "فقط JSON معتبر با کلیدهای title (عنوان فارسی کوتاه و دقیق)، "
            "description (توضیح فارسی کوتاه)، category (یکی از مدل سه‌بعدی، "
            "تصویر، ویدئو، صوت، سند، نرم‌افزار، آرشیو، سایر) و tags (آرایه رشته‌ای فارسی) برگردان. "
            "چیزی را که از داده‌ها معلوم نیست جعل نکن.\n"
            + json.dumps({"channel": channel, "message": text_body,
                          "filename": filename, "media_type": msg.get("has_media")},
                         ensure_ascii=False)
        )
        response = requests.post(
            cfg["base_url"] + "/chat/completions",
            headers={"Authorization": "Bearer " + cfg["api_key"],
                     "Content-Type": "application/json",
                     "User-Agent": products.AI_USER_AGENT},
            json={"model": cfg["model"], "temperature": 0.2,
                  "messages": [{"role": "system", "content": "Return only valid JSON."},
                               {"role": "user", "content": prompt}]},
            timeout=35)
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        data = products.extract_json(content)
        if data.get("title"):
            msg["title"] = str(data["title"])[:200]
        if data.get("description"):
            msg["description"] = str(data["description"])[:1500]
        if data.get("category"):
            msg["category"] = str(data["category"])[:80]
        if isinstance(data.get("tags"), list):
            msg["tags"] = [str(x)[:50] for x in data["tags"][:12]]
        msg["ai_status"] = "generated"
        msg.pop("ai_error", None)
    except Exception as e:
        # دریافت پیام باید حتی در صورت اختلال سرویس AI ادامه پیدا کند.
        msg["ai_status"] = "fallback"
        msg["ai_error"] = str(e)[:250]
    return msg


def guess_category(filename: str, text_body: str, media_type: str) -> str:
    value = (filename + " " + text_body).lower()
    ext = os.path.splitext(filename)[1].lower()
    if ext in {".stl", ".3mf", ".obj", ".step", ".stp", ".gcode", ".amf"} or any(
            x in value for x in ["پرینت سه بعدی", "مدل سه بعدی", "3d model"]):
        return "مدل سه‌بعدی"
    if ext in {".zip", ".rar", ".7z", ".tar", ".gz"}: return "آرشیو"
    if ext in {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt"}: return "سند"
    if ext in {".exe", ".msi", ".apk", ".deb", ".dmg"}: return "نرم‌افزار"
    if media_type == "photo" or ext in {".jpg", ".jpeg", ".png", ".webp", ".gif"}: return "تصویر"
    if media_type == "video" or ext in {".mp4", ".mov", ".mkv", ".webm"}: return "ویدئو"
    if media_type == "audio" or ext in {".mp3", ".wav", ".ogg", ".m4a"}: return "صوت"
    if media_type == "document": return "فایل"
    return "سایر"


# ---------- منطق دریافت پیام‌ها ----------
# رسانه‌ها قبل از انتشار در تمپ دانلود می‌شوند تا دیسک دائمی Railway (۵۰۰MB) پر نشود.
MEDIA_TMP_ROOT = os.environ.get("MEDIA_TMP_ROOT", "/tmp/tg-media")


def _auto_group_new(channel: str, new_msgs: list) -> int:
    """بعد از دریافت پیام‌های جدید: اگر پست فایل‌دار جدید رسیده،
    گروه‌بندی محصولات جدید (حتی بدون AI، با قاعده zip-boundary) انجام می‌شود."""
    if not new_msgs or not publisher.publish_enabled():
        return 0
    if not any(products.is_file_post(m) for m in new_msgs):
        return 0  # پست فایل‌دار جدیدی نیست؛ الگوی محصول تکمیل نشده
    try:
        grouped, _, _ = _group_products_job(channel, only_ungrouped=True)
        if grouped:
            print(f"[group] @{channel}: auto-grouped {grouped} product(s)", flush=True)
        return grouped
    except Exception as ge:
        print(f"[group] @{channel}: auto failed: {ge}", flush=True)
        return 0


def do_fetch(channel: str, full_history: bool = False,
             offset_id: int = 0, fetch_limit: int | None = None,
             auto_group: bool = True) -> dict:
    """یک بار دریافت پیام‌های جدید یک کانال و ذخیره (افزایشی، بر اساس min_id).
    full_history=True → از اول کانال (min_id=0) دریافت می‌شود.
    اگر انتشار (endpoint/FTP) تنظیم شده باشد، هر پیام به cPanel منتشر می‌شود و
    فایل رسانه از تمپ حذف می‌شود؛ در غیر این صورت مثل قبل محلی نگه داشته می‌شود."""
    s = store.get_settings()
    engine = s.get("engine", "telethon")
    pub_cfg = publisher.publish_config()
    do_publish = publisher.publish_enabled(pub_cfg)
    # وقتی انتشار فعال است، رسانه به تمپ می‌رود؛ وقتی نه، به دیسک دائمی
    media_root = MEDIA_TMP_ROOT if do_publish else os.path.join(DATA_DIR, "media")
    print(f"[fetch] @{channel} publish={'on' if do_publish else 'off'} "
          f"endpoint={'set' if pub_cfg.get('endpoint_url') else 'missing'}", flush=True)
    try:
        if engine == "telethon":
            api_id = int(API_ID_ENV or s.get("api_id", "") or 0)
            api_hash = API_HASH_ENV or s.get("api_hash", "")
            sess = TG_SESSION_ENV or s.get("tg_session", "")
            if not (api_id and api_hash and sess):
                return {"ok": False, "new": 0,
                        "error": "برای موتور telethon باید API_ID و API_HASH و "
                                 "سشن ورود (از بخش ورود تلگرام پایین همین صفحه) تنظیم شده باشد."}
            res = tg_client.fetch_messages(
                api_id, api_hash, sess, channel,
                limit=fetch_limit or s.get("history_limit", 100),
                min_id=0 if (full_history or offset_id) else (store.latest_id(channel) or 0),
                media_root=media_root,
                offset_id=offset_id)
            if not res.get("ok"):
                return {"ok": False, "new": 0, "error": res.get("error", "خطای ناشناخته")}
            msgs = [enrich_message(m, channel) for m in res["messages"]]
            store.upsert_messages(channel, msgs)
            published, ftp_errors = 0, 0
            if do_publish and msgs:
                for m in msgs:
                    try:
                        pr = publisher.publish_message(m, pub_cfg, media_root=media_root, channel=channel)
                        if pr.get("ok"):
                            published += 1
                        if str(pr.get("ftp", "")).startswith("error"):
                            ftp_errors += 1
                    except Exception as pe:
                        print(f"[publish] @{channel}#{m.get('id')}: {pe}", flush=True)
                store.upsert_messages(channel, msgs)  # مسیر/URL نهایی رسانه به‌صورت دسته‌ای ذخیره شود
            grouped_cnt = _auto_group_new(channel, msgs) if auto_group else 0
            return {"ok": True, "new": len(msgs), "title": res.get("title", ""),
                    "downloaded": sum(1 for m in msgs if m.get("media_path")),
                    "published": published, "ftp_errors": ftp_errors,
                    "grouped": grouped_cnt}
        else:  # web
            msgs = scraper.fetch_new(channel,
                                     max_pages=s.get("web_max_pages", 5),
                                     min_id=0 if full_history else (store.latest_id(channel) or 0))
            msgs = [enrich_message(m, channel) for m in msgs]
            store.upsert_messages(channel, msgs)
            published = 0
            if do_publish and msgs:
                for m in msgs:
                    try:
                        if publisher.publish_message(m, pub_cfg, media_root=media_root, channel=channel).get("ok"):
                            published += 1
                    except Exception as pe:
                        print(f"[publish] @{channel}#{m.get('id')}: {pe}", flush=True)
                store.upsert_messages(channel, msgs)
            return {"ok": True, "new": len(msgs), "downloaded": 0, "published": published}
    except Exception as e:
        return {"ok": False, "new": 0, "error": str(e)}


_worker_lock_fh = None


def _worker_loop():
    """حلقه پس‌زمینه: هر refresh_interval ثانیه همه کانال‌ها را چک می‌کند."""
    while True:
        s = store.get_settings()
        if s.get("live_listen", True):
            for ch in s.get("channels", []):
                r = do_fetch(ch)
                print(f"[worker] @{ch}: new={r.get('new')} err={r.get('error', '-')}",
                      flush=True)
        time.sleep(max(15, int(s.get("refresh_interval", 60))))


def _start_worker():
    # اگر چند instance اجرا شود، با قفل فایل فقط یکی حلقه را اجرا می‌کند.
    # فایل‌هندل در متغیر سطح ماژول نگه داشته می‌شود تا توسط GC بسته نشود!
    global _worker_lock_fh
    lock_path = os.path.join(DATA_DIR, "worker.lock")
    try:
        if fcntl is not None:
            fh = open(lock_path, "w")
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _worker_lock_fh = fh
        else:
            if os.path.exists(lock_path):
                try:
                    os.remove(lock_path)
                except OSError:
                    print("[worker] another instance holds the lock; skipping", flush=True)
                    return
            open(lock_path, "x").close()
        t = threading.Thread(target=_worker_loop, daemon=True)
        t.start()
        print("[worker] background loop started", flush=True)
    except OSError:
        print("[worker] another instance holds the lock; skipping", flush=True)


if os.environ.get("WORKER_ENABLED", "1") != "0":
    _start_worker()


# ---------- احراز هویت ادمین ----------
def is_admin():
    return session.get("admin") is True


def require_admin():
    if not is_admin():
        return redirect(url_for("admin_login"))
    return None


# ---------- تست اتصال به تلگرام (سمت سرور اجرا می‌شود) ----------
TELEGRAM_DC_HOST = "api.telegram.org"  # هم MTProto و هم Bot API از این دامنه استفاده می‌کنند


def telegram_connectivity_check() -> dict:
    """بررسی دسترسی سرور به تلگرام: ۱) TCP به سرورهای تلگرام  ۲) HTTPS به t.me.
    هر دو از داخل همین سرور اجرا می‌شوند؛ نتیجه یعنی سرور فیلتر است یا نه."""
    checks, ok_all = [], True

    # ۱) اتصال TCP به پورت 443 — در حالت پروکسی، خودِ پروکسی تست می‌شود
    target = tg_client.proxy_conn_target() or (TELEGRAM_DC_HOST, 443)
    t0 = time.time()
    try:
        with socket.create_connection(target, timeout=8):
            latency = round((time.time() - t0) * 1000)
        checks.append({"name": f"اتصال TCP به {target[0]}:{target[1]}",
                       "ok": True, "detail": f"موفق — تأخیر {latency} میلی‌ثانیه"})
    except Exception as e:
        ok_all = False
        checks.append({"name": f"اتصال TCP به {target[0]}:{target[1]}",
                       "ok": False, "detail": f"ناموفق — {e}"})

    # ۲) در صورت تنظیم بودن BOT_TOKEN، فراخوانی واقعی getMe (روش بات)
    bot_token = (os.environ.get("BOT_TOKEN") or "").strip()
    if bot_token:
        t0 = time.time()
        try:
            r = requests.get(f"https://api.telegram.org/bot{bot_token}/getMe", timeout=10,
                             proxies=tg_client.proxies_for_requests())
            latency = round((time.time() - t0) * 1000)
            data = r.json()
            if data.get("ok"):
                bot_name = data["result"].get("username", "")
                checks.append({"name": "فراخوانی getMe با BOT_TOKEN",
                               "ok": True, "detail": f"موفق — ربات @{bot_name}، تأخیر {latency} میلی‌ثانیه"})
            else:
                ok_all = False
                checks.append({"name": "فراخوانی getMe با BOT_TOKEN",
                               "ok": False, "detail": f"تلگرام خطا برگرداند: {data.get('description', r.status_code)}"})
        except Exception as e:
            ok_all = False
            checks.append({"name": "فراخوانی getMe با BOT_TOKEN",
                           "ok": False, "detail": f"ناموفق — {e}"})

    # ۳) بازکردن پیش‌نمایش وب تلگرام — در حالت base_url، رله سفارشی تست می‌شود
    web_base = tg_client.telegram_web_base()
    t0 = time.time()
    try:
        r = requests.get(web_base + "/telegram", timeout=10,
                         headers={"User-Agent": "Mozilla/5.0"},
                         proxies=tg_client.proxies_for_requests())
        latency = round((time.time() - t0) * 1000)
        if r.status_code == 200:
            checks.append({"name": f"دسترسی HTTPS به پیش‌نمایش وب ({web_base})",
                           "ok": True, "detail": f"موفق — کد {r.status_code}، تأخیر {latency} میلی‌ثانیه"})
        else:
            ok_all = False
            checks.append({"name": f"دسترسی HTTPS به پیش‌نمایش وب ({web_base})",
                           "ok": False, "detail": f"کد وضعیت غیرمنتظره: {r.status_code} — آدرس رله درست است؟"})
    except Exception as e:
        ok_all = False
        checks.append({"name": f"دسترسی HTTPS به پیش‌نمایش وب ({web_base})",
                       "ok": False, "detail": f"ناموفق — {e}"})

    return {"ok": ok_all, "checks": checks,
            "time": time.strftime("%Y-%m-%d %H:%M:%S")}


@app.route("/admin/telegram-test")
def tg_test():
    r = require_admin()
    if r:
        return r
    return jsonify(telegram_connectivity_check())


# ---------- عیب‌یابی کامل شبکه (سمت سرور اجرا می‌شود) ----------
def _dns_records(host: str) -> dict:
    v4, v6 = [], []
    try:
        for fam, _st, _proto, _cn, sa in socket.getaddrinfo(host, 443):
            if fam == socket.AF_INET and sa[0] not in v4:
                v4.append(sa[0])
            elif fam == socket.AF_INET6 and sa[0] not in v6:
                v6.append(sa[0])
    except Exception as e:
        return {"ok": False, "detail": str(e), "v4": [], "v6": []}
    return {"ok": bool(v4 or v6), "v4": v4, "v6": v6,
            "detail": f"{len(v4)} رکورد IPv4، {len(v6)} رکورد IPv6"}


def _tcp_probe(host: str, port: int = 443, timeout: float = 8.0) -> dict:
    """اتصال TCP خام؛ family=0 یعنی هر خانواده، 4 و 6 فقط همان نسخه."""
    t0 = time.time()
    last_err = None
    try:
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    except Exception as e:
        return {"ok": False, "detail": f"خطای DNS — {e}"}
    for fam, _st, _proto, _cn, sa in infos:
        sock = socket.socket(fam, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(sa[:2] if fam == socket.AF_INET else sa)
            sock.close()
            latency = round((time.time() - t0) * 1000)
            ver = "IPv4" if fam == socket.AF_INET else "IPv6"
            return {"ok": True, "detail": f"موفق از {ver} ({sa[0]}) — تأخیر {latency} میلی‌ثانیه"}
        except Exception as e:
            last_err = e
            ver = "IPv4" if fam == socket.AF_INET else "IPv6"
            last_err = f"{ver} ({sa[0]}): {e}"
        finally:
            try:
                sock.close()
            except Exception:
                pass
    return {"ok": False, "detail": f"ناموفق — {last_err}"}


def network_diagnosis() -> dict:
    """عیب‌یابی گام‌به‌گام: DNS، اینترنت عمومی (میزبان خنثی)، و تلگرام —
    تا مشخص شود کل خروجی سرور قطع است یا فقط دسترسی به تلگرام بسته شده."""
    checks = []

    # ۱) DNS
    dns_tg = _dns_records("api.telegram.org")
    checks.append({"name": "DNS — resolve کردن api.telegram.org",
                   "ok": dns_tg["ok"],
                   "detail": ("موفق — " + dns_tg["detail"] +
                              (" | IPv4: " + ", ".join(dns_tg["v4"][:3]) if dns_tg["v4"] else "") +
                              (" | IPv6: " + ", ".join(dns_tg["v6"][:3]) if dns_tg["v6"] else ""))
                   if dns_tg["ok"] else f"ناموفق — {dns_tg['detail']}"})

    dns_n = _dns_records("example.com")
    checks.append({"name": "DNS — resolve کردن example.com (میزبان خنثی)",
                   "ok": dns_n["ok"],
                   "detail": ("موفق — " + dns_n["detail"]) if dns_n["ok"]
                   else f"ناموفق — {dns_n['detail']}"})

    # ۲) اینترنت عمومی با میزبان خنثی — اگر این کار کند، خروجی اینترنت سرور سالم است
    pub = _tcp_probe("example.com", 443)
    checks.append({"name": "اینترنت عمومی — اتصال TCP به example.com:443",
                   "ok": pub["ok"], "detail": pub["detail"]})

    # ۳) تلگرام مستقیم
    tg = _tcp_probe("api.telegram.org", 443)
    checks.append({"name": "تلگرام — اتصال TCP به api.telegram.org:443 (مستقیم)",
                   "ok": tg["ok"], "detail": tg["detail"]})

    # ۴) HTTPS واقعی به تلگرام
    t0 = time.time()
    try:
        r = requests.get("https://api.telegram.org", timeout=10,
                         headers={"User-Agent": "Mozilla/5.0"})
        latency = round((time.time() - t0) * 1000)
        ok = r.status_code < 500
        checks.append({"name": "تلگرام — HTTPS به api.telegram.org",
                       "ok": ok,
                       "detail": (f"پاسخ گرفته شد — کد {r.status_code}، تأخیر {latency} میلی‌ثانیه") if ok
                       else f"سرور تلگرام پاسخ خطا داد — کد {r.status_code}"})
    except Exception as e:
        checks.append({"name": "تلگرام — HTTPS به api.telegram.org",
                       "ok": False, "detail": f"ناموفق — {e}"})

    # ۵) IP خروجی سرور
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 53))
        egress = s.getsockname()[0]
        s.close()
        checks.append({"name": "IP خروجی سرور (سمت اینترنت)",
                       "ok": True, "detail": egress})
    except Exception as e:
        checks.append({"name": "IP خروجی سرور (سمت اینترنت)",
                       "ok": False, "detail": str(e)})

    ok_all = all(c["ok"] for c in checks)
    if pub["ok"] and not tg["ok"]:
        verdict = ("🔎 نتیجه: اینترنت سرور سالم است ولی دسترسی به تلگرام بسته شده "
                   "(بلاک سطح دیتاسنتر/ISP). باید از رله (پروکسی یا آدرس پایه سفارشی) استفاده کنید.")
    elif not pub["ok"]:
        verdict = ("🔎 نتیجه: خروجی اینترنت سرور به‌طور کلی مشکل دارد "
                   "(حتی میزبان خنثی هم باز نشد) — با پشتیبانی هاست تماس بگیرید.")
    else:
        verdict = "🔎 نتیجه: مسیر اتصال سالم است."
    checks.append({"name": verdict, "ok": True, "detail": ""})

    return {"ok": ok_all, "checks": checks,
            "time": time.strftime("%Y-%m-%d %H:%M:%S")}


@app.route("/admin/diagnose")
def admin_diagnose():
    r = require_admin()
    if r:
        return r
    return jsonify(network_diagnosis())


# ---------- صفحات عمومی ----------
@app.route("/")
def index():
    s = store.get_settings()
    channels = s.get("channels", [])
    active = request.args.get("ch", channels[0] if channels else "")
    limit = int(s.get("display_limit", 50))
    msgs = store.get_messages(active, limit) if active else []
    counts = {ch: store.count(ch) for ch in channels}
    return render_template("index.html", settings=s, channels=channels,
                           active=active, messages=msgs, counts=counts)


@app.route("/media/<path:filename>")
def media_file(filename):
    """عرض الصور وتنزيل الملفات المؤرشفة من مجلد الوسائط."""
    media_root = os.path.realpath(os.path.join(DATA_DIR, "media"))
    target = os.path.realpath(os.path.join(media_root, filename))
    if not target.startswith(media_root + os.sep) or not os.path.isfile(target):
        abort(404)
    return send_from_directory(media_root, filename, as_attachment=request.args.get("download") == "1")


@app.route("/api/messages/<channel>")
def api_messages(channel):
    limit = int(request.args.get("limit", 50))
    return jsonify({"channel": channel,
                    "messages": store.get_messages(channel, limit)})


# ---------- ورود ادمین ----------
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        if request.form.get("password", "") == ADMIN_PASSWORD:
            session["admin"] = True
            return redirect(url_for("admin"))
        flash("رمز اشتباه است.")
    return render_template("login.html")


@app.route("/admin/logout")
def admin_logout():
    session.clear()
    return redirect(url_for("index"))


def _default_channel() -> str:
    channels = store.get_settings().get("channels", [])
    return channels[0] if channels else "morozprintm"


# ---------- صفحه ادمین ----------
@app.route("/admin")
def admin():
    r = require_admin()
    if r:
        return r
    s = store.get_settings()
    channels = s.get("channels", [])
    counts = {ch: store.count(ch) for ch in channels}
    product_counts = {ch: store.product_count(ch) for ch in channels}
    result = None
    raw = request.args.get("result", "")
    if raw.startswith("fetch_ok="):
        try:
            result = {"ok": True, **json.loads(raw[9:])}
        except Exception:
            result = {"ok": True}
    elif raw.startswith("fetch_err="):
        result = {"ok": False, "error": raw[10:]}
    ai_eff = ai_cfg()
    return render_template("admin.html", settings=s, counts=counts,
                           product_counts=product_counts,
                           api_id_env=API_ID_ENV or s.get("api_id", ""),
                           api_hash_set=bool(API_HASH_ENV or s.get("api_hash", "")),
                           ai_effective=ai_eff,
                           ai_key_set=bool(ai_eff.get("api_key")),
                           publish_on=publisher.publish_enabled(),
                           result=result, has_session=bool(s.get("tg_session") or TG_SESSION_ENV),
                           relay=tg_client.relay_settings())


@app.route("/admin/save", methods=["POST"])
def admin_save():
    r = require_admin()
    if r:
        return r
    s = {
        "engine": request.form.get("engine", "telethon"),
        "channels": [c.strip().lstrip("@") for c in
                     request.form.get("channels", "").splitlines() if c.strip()],
        "history_limit": int(request.form.get("history_limit", 100) or 100),
        "web_max_pages": int(request.form.get("web_max_pages", 5) or 5),
        "refresh_interval": int(request.form.get("refresh_interval", 60) or 60),
        "max_stored": int(request.form.get("max_stored", 2000) or 2000),
        "display_limit": int(request.form.get("display_limit", 50) or 50),
        "live_listen": request.form.get("live_listen") == "on",
    }
    store.save_settings(s)
    flash("تنظیمات ذخیره شد ✓")
    return redirect(url_for("admin"))


# ---------- وضعیت کار دریافت پس‌زمینه (دریافت دستی به‌صورت async) ----------
_job_lock = threading.Lock()
_job_state = {"running": False, "channel": "", "result": None, "started": 0.0}


def _run_fetch_job(channel: str, full_history: bool = False):
    """اجرای دریافت در thread جدا؛ نتیجه در _job_state ذخیره می‌شود.
    دلیل: دریافت تاریخچه + دانلود رسانه + انتشار FTP ممکن است دقیقه‌ها طول
    بکشد و درون درخواست HTTP باعث timeout گنجورکورن می‌شود."""
    global _job_state
    try:
        res = do_fetch(channel, full_history=full_history)
    except Exception as e:
        res = {"ok": False, "new": 0, "error": str(e)}
    with _job_lock:
        _job_state = {"running": False, "channel": channel,
                      "result": res, "started": _job_state.get("started", 0.0)}


@app.route("/admin/fetch", methods=["POST"])
def admin_fetch():
    r = require_admin()
    if r:
        return r
    global _job_state
    channel = request.form.get("channel", "").strip().lstrip("@")
    full = request.form.get("full") == "1"
    with _job_lock:
        if _job_state.get("running"):
            return redirect(url_for("admin", result="fetch_err=یک دریافت در حال اجراست؛ کمی صبر کنید."))
        _job_state = {"running": True, "channel": channel, "result": None,
                      "started": time.time()}
    threading.Thread(target=_run_fetch_job, args=(channel, full), daemon=True).start()
    flash(f"دریافت @{channel} در پس‌زمینه شروع شد؛ نتیجه را از دکمه «وضعیت کار» ببینید.")
    return redirect(url_for("admin"))


@app.route("/admin/republish", methods=["POST"])
def admin_republish():
    """انتشار مجدد پیام‌های ذخیره‌شده به receiver.php به‌صورت دسته‌ای (شامل product_folder).
    limit=0 یا بزرگ → همگام‌سازی کل آرشیو. اگر AI فعال باشد پیام‌های fallback هم غنی می‌شوند."""
    r = require_admin()
    if r:
        return r
    global _job_state
    channel = (request.form.get("channel") or _default_channel()).strip().lstrip("@")
    raw_limit = int(request.form.get("limit", 500) or 0)
    limit = 10**9 if raw_limit <= 0 else min(raw_limit, 5000)
    with _job_lock:
        if _job_state.get("running"):
            return redirect(url_for("admin", result="fetch_err=یک کار در حال اجراست؛ کمی صبر کنید."))
        _job_state = {"running": True, "channel": channel + " (republish)",
                      "result": None, "started": time.time()}

    def job():
        global _job_state
        pub_cfg = publisher.publish_config()
        if not publisher.publish_enabled(pub_cfg):
            with _job_lock:
                _job_state = {"running": False,
                              "channel": channel, "started": 0,
                              "result": {"ok": False, "error": "PUBLISH_ENDPOINT_URL/PUBLISH_SECRET ست نشده است."}}
            return
        msgs = store.get_messages(channel, limit)
        ok, fail, ai_ok = 0, 0, 0
        ai_auth_broken = False
        has_ai = ai_ready()
        updated = []
        payloads = []
        for m in msgs:
            # اصلاح URLهای دارای فاصله یا حروف غیرانگلیسی پیش از ارسال
            if m.get("media_path") and pub_cfg.get("media_base_url"):
                enc_url = publisher.encode_media_url(pub_cfg["media_base_url"], m["media_path"])
                if m.get("media_url") != enc_url:
                    m["media_url"] = enc_url
                    updated.append(m)
            # backfill هوشمند با تنظیمات AI فعلی (پنل یا متغیر محیطی)
            if has_ai and not ai_auth_broken and m.get("ai_status") == "fallback":
                m = enrich_message(m, channel)
                if m.get("ai_status") == "generated":
                    ai_ok += 1
                    updated.append(m)
                elif "401" in str(m.get("ai_error", "")) or "403" in str(m.get("ai_error", "")):
                    ai_auth_broken = True
                    print(f"[republish] AI auth error — skipping further AI calls: {m.get('ai_error')}", flush=True)
            payloads.append(publisher.build_payload(m, channel=channel))
        if updated:
            store.upsert_messages(channel, updated)
        # ارسال دسته‌ای در بسته‌های ۳۰تایی (با fallback خودکار به ارسال تکی در publisher)
        for i in range(0, len(payloads), 30):
            chunk = payloads[i:i + 30]
            try:
                res = publisher.post_metadata_batch(chunk, pub_cfg, chunk_size=30)
                ok += int(res.get("stored") or len(chunk))
            except Exception as pe:
                fail += len(chunk)
                print(f"[republish] @{channel} chunk {i}: {pe}", flush=True)
        with _job_lock:
            _job_state = {"running": False, "channel": channel, "started": 0,
                          "result": {"ok": fail == 0 or ok > 0, "new": len(msgs), "published": ok,
                                     "ftp_errors": fail, "ai_generated": ai_ok}}

    threading.Thread(target=job, daemon=True).start()
    flash(f"انتشار مجدد {'کل' if raw_limit <= 0 else raw_limit} پیام @{channel} شروع شد؛ نتیجه را از «وضعیت کار» ببینید.")
    return redirect(url_for("admin"))


@app.route("/admin/recent-activity")
def admin_recent_activity():
    """خلاصه آخرین پیام‌ها، وضعیت هوش مصنوعی و خطاهای اخیر برای نمایش در داشبورد ادمین."""
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    channels = store.get_settings().get("channels", [])
    items = []
    ai_generated = 0
    ai_fallback = 0
    last_ai_error = ""
    for ch in channels:
        msgs = store.get_messages(ch, 50)
        for m in msgs:
            if m.get("ai_status") == "generated":
                ai_generated += 1
            else:
                ai_fallback += 1
                if not last_ai_error and m.get("ai_error"):
                    last_ai_error = str(m["ai_error"])[:140]
        for m in msgs[:8]:
            items.append({
                "channel": ch,
                "id": m.get("id"),
                "date": (m.get("date") or "")[:16].replace("T", " "),
                "title": (m.get("title") or m.get("media_name") or m.get("text") or "بدون عنوان")[:60],
                "has_media": m.get("has_media"),
                "product_folder": m.get("product_folder"),
                "ai_status": m.get("ai_status") or "-",
                "has_url": bool(m.get("media_url")),
            })
    return jsonify({
        "ok": True,
        "items": items[:12],
        "recent_ai": {"generated": ai_generated, "fallback": ai_fallback, "last_error": last_ai_error},
    })


@app.route("/admin/job-status")
def admin_job_status():
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    with _job_lock:
        st = dict(_job_state)
    if st.get("running"):
        elapsed = round(time.time() - st.get("started", time.time()))
        return jsonify({"running": True, "channel": st.get("channel"),
                        "elapsed": elapsed})
    return jsonify({"running": False, "channel": st.get("channel"),
                    "result": st.get("result")})


@app.route("/admin/storage-debug")
def admin_storage_debug():
    """دیباگ: ساختار واقعی پوشه رسانه روی دیسک + مسیرهای ذخیره‌شده در store."""
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    out = {"data_dir": DATA_DIR, "dirs": {}}
    for root_key, root in (("DATA_DIR/media", os.path.join(DATA_DIR, "media")),
                           ("MEDIA_TMP_ROOT", MEDIA_TMP_ROOT)):
        entries = []
        try:
            for dirpath, _dirs, files in os.walk(root):
                for f in files[:400]:
                    entries.append(os.path.relpath(os.path.join(dirpath, f), root)
                                   .replace(os.sep, "/"))
        except OSError as e:
            entries = [f"walk error: {e}"]
        out["dirs"][root_key] = {"exists": os.path.isdir(root), "files": entries[:60],
                                 "total": len(entries)}
    return jsonify(out)


@app.route("/admin/media-selftest")
def admin_media_selftest():
    """تست دسترسی‌پذیری رسانه‌ها: تا ۲۰ URL تصادفی از store با HTTP HEAD/GET چک می‌شود."""
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    import random
    channel = (request.args.get("channel") or _default_channel()).strip().lstrip("@")
    msgs = [m for m in store.get_messages(channel, 10**9) if m.get("media_url")]
    sample = random.sample(msgs, min(20, len(msgs)))
    results = []
    ok = 0
    hdrs = {"User-Agent": publisher.BROWSER_UA, "Accept": "*/*",
            "Referer": (publisher.publish_config().get("media_base_url") or "https://stlkala.com/")}
    for m in sample:
        url = m["media_url"]
        try:
            rr = requests.head(url, timeout=15, headers=hdrs, allow_redirects=True)
            if rr.status_code == 405:
                rr = requests.get(url, timeout=20, stream=True, headers=hdrs)
            status = rr.status_code
            rr.close()
        except Exception as e:
            status = str(e)[:60]
        good = status == 200
        ok += 1 if good else 0
        results.append({"id": m["id"], "folder": m.get("product_folder"),
                        "status": status, "url": url[:110]})
    return jsonify({"channel": channel, "total_media": len(msgs), "sampled": len(sample),
                    "ok": ok, "fail": len(sample) - ok, "results": results})


HARVEST_TARGET = int(os.environ.get("HARVEST_TARGET", 100))


@app.route("/admin/ai-save", methods=["POST"])
def admin_ai_save():
    """ذخیره تنظیمات هوش مصنوعی از پنل (در store؛ بدون نیاز به متغیر Railway)."""
    r = require_admin()
    if r:
        return r
    s = store.get_settings()
    s["ai_base_url"] = (request.form.get("ai_base_url") or "").strip().rstrip("/")
    key = (request.form.get("ai_api_key") or "").strip()
    if key:
        s["ai_api_key"] = key  # خالی = تغییر نکن
    s["ai_model"] = (request.form.get("ai_model") or "").strip()
    s["ai_vision"] = request.form.get("ai_vision") == "on"
    store.save_settings(s)
    flash("تنظیمات هوش مصنوعی ذخیره شد ✓")
    return redirect(url_for("admin"))


@app.route("/admin/ai-test")
def admin_ai_test():
    """تست سریع اتصال به سرویس AI با تنظیمات فعلی (store یا env)."""
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    c = ai_cfg()
    if not (c["base_url"] and c["api_key"] and c["model"]):
        return jsonify({"ok": False, "error": "تنظیمات AI ناقص است (آدرس پایه، کلید یا مدل خالی است)"})
    try:
        resp = requests.post(
            c["base_url"] + "/chat/completions",
            headers={"Authorization": "Bearer " + c["api_key"],
                     "Content-Type": "application/json",
                     "User-Agent": products.AI_USER_AGENT},
            json={"model": c["model"], "temperature": 0,
                  "messages": [{"role": "user", "content": "Return JSON: {\"ok\": true}"}]},
            timeout=30)
        if not resp.ok:
            detail = ""
            try:
                err_j = resp.json()
                detail = (err_j.get("error", {}).get("message")
                          if isinstance(err_j.get("error"), dict) else str(err_j))[:200]
            except Exception:
                detail = resp.text[:200]
            return jsonify({"ok": False, "error": f"HTTP {resp.status_code}: {detail}"})
        content = resp.json()["choices"][0]["message"]["content"]
        return jsonify({"ok": True, "model": c["model"], "response": str(content)[:120]})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)[:200]})


@app.route("/admin/harvest", methods=["POST"])
def admin_harvest():
    """برداشت افزایشی تاریخچه: هر دور مقداری پیام قدیمی‌تر می‌گیرد، همان
    را گروه‌بندی/منتشر می‌کند و می‌شمارد؛ تا رسیدن به HARVEST_TARGET محصول."""
    r = require_admin()
    if r:
        return r
    global _job_state
    channel = (request.form.get("channel") or _default_channel()).strip().lstrip("@")
    target = min(int(request.form.get("target", HARVEST_TARGET) or HARVEST_TARGET), 300)
    with _job_lock:
        if _job_state.get("running"):
            return redirect(url_for("admin", result="fetch_err=یک کار در حال اجراست؛ کمی صبر کنید."))
        _job_state = {"running": True, "channel": channel + " (harvest)",
                      "result": None, "started": time.time()}

    def job():
        global _job_state
        s = store.get_settings()
        try:
            api_id = int(API_ID_ENV or s.get("api_id", "") or 0)
            api_hash = API_HASH_ENV or s.get("api_hash", "")
            sess = TG_SESSION_ENV or s.get("tg_session", "")
            if not (api_id and api_hash and sess):
                raise RuntimeError("سشن تلگرام ست نشده است.")
            total_products = store.product_count(channel)
            # برداشت از قدیمی‌ترین پیامِ موجود در store به سمت قدیمی‌تر
            offset = store.oldest_id(channel) or 0
            rounds = 0
            while total_products < target and rounds < 40:
                rounds += 1
                print(f"[harvest] round {rounds}: products={total_products}/{target} "
                      f"offset={offset}", flush=True)
                prev_count = store.count(channel)
                res = do_fetch(channel, offset_id=offset, fetch_limit=60, auto_group=False)
                if not res.get("ok"):
                    raise RuntimeError(res.get("error", "fetch خطا"))
                # گروه‌بندی فقط خوشه‌های جدید/بی‌گروه (بدون پردازش مجدد همه محصولات قبلی)
                _group_products_job(channel, only_ungrouped=True)
                total_products = store.product_count(channel)
                new_count = store.count(channel)
                new_oldest = store.oldest_id(channel) or 0
                if new_count == prev_count or (offset != 0 and new_oldest >= offset):
                    # هیچ پیام قدیمی‌تری نیامد = به ابتدای کانال رسیدیم
                    print(f"[harvest] reached channel start at round {rounds}",
                          flush=True)
                    break
                offset = new_oldest
            with _job_lock:
                _job_state = {"running": False, "channel": channel, "started": 0,
                              "result": {"ok": True, "products": total_products,
                                         "target": target, "rounds": rounds}}
        except Exception as he:
            with _job_lock:
                _job_state = {"running": False, "channel": channel, "started": 0,
                              "result": {"ok": False, "error": str(he)[:250]}}

    threading.Thread(target=job, daemon=True).start()
    flash(f"برداشت تاریخچه تا {target} محصول شروع شد؛ پیشرفت را از «وضعیت کار» ببینید.")
    return redirect(url_for("admin"))


@app.route("/admin/sync-media-paths", methods=["POST"])
def admin_sync_media_paths():
    """همگام‌سازی یک‌جا: اصلاح مسیر/URL پیام‌های دارای product_folder در store
    و ارسال دسته‌ای متادیتای به‌روزشده به receiver.php روی سایت تا MySQL هم کاملاً همگام شود."""
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    pub_cfg = publisher.publish_config()
    if request.is_json:
        channel = (request.json.get("channel") or _default_channel()).strip().lstrip("@")
        push_all = bool(request.json.get("push_all", True))
    else:
        channel = (request.form.get("channel") or _default_channel()).strip().lstrip("@")
        push_all = request.form.get("push_all", "1") != "0"

    fixed, skipped_no_url, pushed, push_errors = 0, 0, 0, 0
    msgs = store.get_messages(channel, 10**9)
    updated_msgs = []
    to_push = []
    for m in msgs:
        folder = m.get("product_folder")
        url = m.get("media_url") or ""
        if not folder or not url:
            if m.get("has_media"):
                skipped_no_url += 1
            continue
        fname = os.path.basename((m.get("media_path") or url.split("?")[0]))
        expected_rel = f"{channel}/{folder}/{fname}"
        expected_url = publisher.encode_media_url(pub_cfg["media_base_url"], expected_rel) \
            if pub_cfg.get("media_base_url") else expected_rel
        if m.get("media_path") != expected_rel or url != expected_url:
            m["media_path"] = expected_rel
            m["media_url"] = expected_url
            updated_msgs.append(m)
            fixed += 1
            to_push.append(publisher.build_payload(m, channel=channel))
        elif push_all:
            to_push.append(publisher.build_payload(m, channel=channel))
    if updated_msgs:
        store.upsert_messages(channel, updated_msgs)
    if publisher.publish_enabled(pub_cfg) and to_push:
        for i in range(0, len(to_push), 30):
            chunk = to_push[i:i + 30]
            try:
                res = publisher.post_metadata_batch(chunk, pub_cfg, chunk_size=30)
                pushed += int(res.get("stored") or len(chunk))
            except Exception as pe:
                push_errors += len(chunk)
                print(f"[sync-media] chunk {i}: {pe}", flush=True)
    return jsonify({"ok": push_errors == 0 or pushed > 0, "channel": channel,
                    "fixed": fixed, "pushed": pushed, "push_errors": push_errors,
                    "skipped_no_url": skipped_no_url, "total": len(msgs)})


@app.route("/admin/repair-media", methods=["POST"])
def admin_repair_media():
    """بازیابی رسانه‌های واقعاً گم‌شده از تلگرام:
    - در حالت انتشار: پیام‌هایی که media_url ندارند یا فایلشان روی هاست 404 است.
    - در حالت محلی: پیام‌هایی که فایلشان روی دیسک نیست.
    فایل دوباره دانلود و با حفظ product_folder در مقصد درست منتشر می‌شود."""
    r = require_admin()
    if r:
        return r
    global _job_state
    channel = (request.form.get("channel") or _default_channel()).strip().lstrip("@")
    limit = min(int(request.form.get("limit", 100) or 100), 500)
    with _job_lock:
        if _job_state.get("running"):
            return redirect(url_for("admin", result="fetch_err=یک کار در حال اجراست؛ کمی صبر کنید."))
        _job_state = {"running": True, "channel": channel + " (repair-media)",
                      "result": None, "started": time.time()}

    def job():
        global _job_state
        s = store.get_settings()
        pub_cfg = publisher.publish_config()
        do_pub = publisher.publish_enabled(pub_cfg) and bool(pub_cfg["ftp_host"])
        if not do_pub:
            with _job_lock:
                _job_state = {"running": False, "channel": channel, "started": 0,
                              "result": {"ok": False, "error": "FTP/endpoint ست نشده است."}}
            return
        need = []
        hdrs = {"User-Agent": publisher.BROWSER_UA, "Accept": "*/*",
                "Referer": pub_cfg.get("media_base_url") or "https://stlkala.com/"}
        for m in store.get_messages(channel, 10**9):
            if len(need) >= limit:
                break
            if not m.get("has_media") or m.get("media_skipped"):
                continue
            url = m.get("media_url") or ""
            if not url:
                need.append(m)
                continue
            # بررسی سبک HEAD روی هاست — فقط اگر واقعاً 404/گم‌شده بود بازیابی شود
            try:
                hr = requests.head(url, timeout=10, headers=hdrs, allow_redirects=True)
                missing = hr.status_code == 404
                hr.close()
            except Exception:
                missing = False
            if missing:
                need.append(m)
        if not need:
            with _job_lock:
                _job_state = {"running": False, "channel": channel, "started": 0,
                              "result": {"ok": True, "recovered": 0, "failed": 0}}
            return
        api_id = int(API_ID_ENV or s.get("api_id", "") or 0)
        api_hash = API_HASH_ENV or s.get("api_hash", "")
        sess = TG_SESSION_ENV or s.get("tg_session", "")
        if not (api_id and api_hash and sess):
            with _job_lock:
                _job_state = {"running": False, "channel": channel, "started": 0,
                              "result": {"ok": False, "error": "سشن تلگرام ست نشده است."}}
            return
        import tempfile
        import shutil
        tmp_root = tempfile.mkdtemp(prefix="tg-repair-")
        ids = [int(m["id"]) for m in need]
        print(f"[repair] @{channel}: re-fetching {len(ids)} missing media messages", flush=True)
        res = tg_client.fetch_messages(api_id, api_hash, sess, channel,
                                       limit=0, min_id=0, media_root=tmp_root,
                                       only_ids=ids)
        recovered, failed = 0, 0
        updated = []
        try:
            if res.get("ok"):
                old_by_id = {str(m["id"]): m for m in need}
                for fresh in res["messages"]:
                    old = old_by_id.get(str(fresh["id"]))
                    if not old or not fresh.get("media_path"):
                        continue
                    old.update({k: fresh[k] for k in ("media_name", "media_path",
                                                      "media_mime") if fresh.get(k)})
                    try:
                        if publisher.publish_message(old, pub_cfg,
                                                     media_root=tmp_root,
                                                     channel=channel).get("ok"):
                            updated.append(old)
                            recovered += 1
                        else:
                            failed += 1
                    except Exception as pe:
                        failed += 1
                        print(f"[repair] @{channel}#{old.get('id')}: {pe}", flush=True)
                if updated:
                    store.upsert_messages(channel, updated)
            else:
                failed = len(need)
                print(f"[repair] @{channel}: fetch error {res.get('error')}", flush=True)
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)
        with _job_lock:
            _job_state = {"running": False, "channel": channel, "started": 0,
                          "result": {"ok": True, "recovered": recovered,
                                     "failed": failed}}

    threading.Thread(target=job, daemon=True).start()
    flash(f"بازیابی رسانه‌های گم‌شده @{channel} شروع شد؛ نتیجه را از «وضعیت کار» ببینید.")
    return redirect(url_for("admin"))


@app.route("/admin/group-products", methods=["POST"])
def admin_group_products():
    """گروه‌بندی هوشمند محصولات: عکس‌های پست‌های متوالی + فایل زیرشان = یک محصول.
    با AI تأیید و نام پوشه انگلیسی می‌سازد؛ رسانه‌ها روی هاست به پوشه محصول
    منتقل و متادیتا (product_folder) به‌روز می‌شود."""
    r = require_admin()
    if r:
        return r
    global _job_state
    channel = (request.form.get("channel") or _default_channel()).strip().lstrip("@")
    only_ungrouped = request.form.get("only_ungrouped") == "1"
    with _job_lock:
        if _job_state.get("running"):
            return redirect(url_for("admin", result="fetch_err=یک کار در حال اجراست؛ کمی صبر کنید."))
        _job_state = {"running": True, "channel": channel + " (group-products)",
                      "result": None, "started": time.time()}

    def job():
        global _job_state
        try:
            groups_done, skipped, failed = _group_products_job(channel, only_ungrouped=only_ungrouped)
            with _job_lock:
                _job_state = {"running": False, "channel": channel, "started": 0,
                              "result": {"ok": failed == 0 or groups_done > 0, "grouped": groups_done,
                                         "skipped": skipped, "failed": failed}}
        except Exception as e:
            with _job_lock:
                _job_state = {"running": False, "channel": channel, "started": 0,
                              "result": {"ok": False, "error": str(e)[:300]}}

    threading.Thread(target=job, daemon=True).start()
    flash(f"گروه‌بندی محصولات @{channel} شروع شد؛ نتیجه را از «وضعیت کار» ببینید.")
    return redirect(url_for("admin"))


def _group_products_job(channel: str, only_ungrouped: bool = False) -> tuple:
    # گروه‌بندی zip-محور (قاعده کاربر): از هر zip تا zip قبلی = یک محصول
    pub_cfg = publisher.publish_config()
    if not publisher.publish_enabled(pub_cfg):
        raise RuntimeError("PUBLISH_ENDPOINT_URL/PUBLISH_SECRET ست نشده است.")
    _ai = ai_cfg()
    ai_ok = bool(_ai["base_url"] and _ai["api_key"] and _ai["model"])
    ai_auth_broken = False
    msgs = store.get_messages(channel, 10**9)
    media_msgs = [m for m in msgs if m.get("has_media") and m.get("media_url")]
    zgroups = products.zip_boundary_groups(media_msgs)
    print(f"[group] @{channel}: {len(zgroups)} zip-boundary group(s), "
          f"only_ungrouped={only_ungrouped}, ai={'ready' if ai_ok else 'OFF'} (model={_ai['model']})",
          flush=True)
    grouped_done = skipped = failed = 0
    seen_folders = {}
    for zg in zgroups:
        try:
            members = [m for m in zg["members"] if m.get("media_url")]
            if not members:
                skipped += 1
                continue
            existing_folders = [m.get("product_folder") for m in members if m.get("product_folder")]
            already_grouped = (
                len(existing_folders) == len(members)
                and len(set(existing_folders)) == 1
                and all(f"/{channel}/{existing_folders[0]}/" in (m.get("media_url") or "") for m in members)
            )
            if already_grouped:
                f0 = existing_folders[0]
                seen_folders[f0] = seen_folders.get(f0, 0) + 1
                if only_ungrouped:
                    skipped += 1
                    continue

            z = zg.get("zip")
            zip_name = (z.get("media_name") or "") if z else ""
            cap = next((m for m in members if (m.get("text") or "").strip()), None)
            if already_grouped:
                folder = existing_folders[0]
            else:
                if zip_name:
                    fallback_slug = products._slug(
                        os.path.splitext(zip_name)[0],
                        products.slug_from_caption(
                            (cap.get("text") or "") if cap else "",
                            f"product-{members[0]['id']}"))
                else:
                    fallback_slug = products.slug_from_caption(
                        (cap.get("text") or "") if cap else "",
                        f"product-{members[0]['id']}")
                folder = fallback_slug

            meta = None
            need_ai_meta = any(m.get("ai_status") != "generated" for m in members)
            if ai_ok and not ai_auth_broken and need_ai_meta and (cap is not None or zip_name):
                try:
                    meta = products._call_ai(
                        "Caption/filename of a 3D-printing product post (Russian/Persian). "
                        "Return ONLY valid JSON: {\"folder_name\": \"english-slug\", "
                        "\"title\": \"عنوان فارسی کوتاه و دقیق\", "
                        "\"description\": \"توضیح فارسی ۱-۲ جمله‌ای\", "
                        "\"category\": \"مدل سه‌بعدی\", "
                        "\"tags\": [\"تگ فارسی\"]}. Input: "
                        + json.dumps({"caption": (cap.get("text") or "")[:500] if cap else "",
                                      "filename": zip_name or None},
                                     ensure_ascii=False),
                        _ai["base_url"], _ai["api_key"], _ai["model"])
                    if not already_grouped:
                        folder = products._slug(str(meta.get("folder_name") or ""), folder)
                    print(f"[group] zip#{z['id'] if z else '-'}: AI -> '{folder}'", flush=True)
                except Exception as ai_err:
                    err_s = str(ai_err)
                    if "401" in err_s or "403" in err_s:
                        ai_auth_broken = True
                        print(f"[group] AI auth error ({err_s[:80]}) — disabling AI for remaining groups", flush=True)
                    else:
                        print(f"[group] zip#{z['id'] if z else '-'}: AI err ({err_s[:80]}) -> '{folder}'", flush=True)

            if not already_grouped:
                if folder in seen_folders:
                    seen_folders[folder] += 1
                    folder = f"{folder}-{seen_folders[folder]}"
                else:
                    seen_folders[folder] = 1

            moved = _move_media_to_product(channel, folder, members, pub_cfg)

            # تحلیل بینایی: عکس کاور محصول → عنوان/توضیح/تگ فارسی از خود تصویر
            if ai_ok and not ai_auth_broken and _ai["vision"] and need_ai_meta and not meta:
                cover = next((m for m in members
                              if m.get("has_media") == "photo" and m.get("media_url")),
                             None)
                if cover:
                    try:
                        img_r = requests.get(
                            cover["media_url"], timeout=30,
                            headers={"User-Agent": publisher.BROWSER_UA,
                                     "Accept": "*/*",
                                     "Referer": pub_cfg.get("media_base_url") or "https://stlkala.com/"})
                        img_r.raise_for_status()
                        ctype = (img_r.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
                        vis = products.ai_vision_describe(
                            img_r.content, ctype,
                            _ai["base_url"], _ai["api_key"], _ai["model"])
                        meta = vis
                        print(f"[group] محصول '{folder}': vision OK — "
                              f"{str(vis.get('title'))[:50]}", flush=True)
                    except Exception as ve:
                        if "401" in str(ve) or "403" in str(ve):
                            ai_auth_broken = True
                        print(f"[group] vision '{folder}': {str(ve)[:100]}", flush=True)

            payloads = []
            for m in members:
                m["product_folder"] = folder
                if meta:
                    if meta.get("title") and (m.get("ai_status") != "generated" or not m.get("title")):
                        m["title"] = str(meta["title"])[:200]
                    if meta.get("description") and (m.get("ai_status") != "generated" or not m.get("description")):
                        m["description"] = str(meta["description"])[:1500]
                    if meta.get("category") and m.get("ai_status") != "generated":
                        m["category"] = str(meta["category"])[:80]
                    if isinstance(meta.get("tags"), list) and meta["tags"]:
                        m["tags"] = [str(x)[:50] for x in meta["tags"][:12]]
                    m["ai_status"] = "generated"
                    m.pop("ai_error", None)
                payloads.append(publisher.build_payload(m, channel=channel))

            # ذخیره یک‌جا در store
            store.upsert_messages(channel, members)

            # ارسال دسته‌ای متادیتا (با pycurl/curl/requests و fallback تکی)
            try:
                publisher.post_metadata_batch(payloads, pub_cfg, chunk_size=30)
                grouped_done += 1
                print(f"[group] product '{folder}': {moved}/{len(members)} media synced", flush=True)
            except Exception as pe:
                failed += 1
                print(f"[group] batch metadata FAILED '{folder}': {str(pe)[:160]}", flush=True)
        except Exception as ge:
            failed += 1
            print(f"[group] group error: {str(ge)[:150]}", flush=True)
    return grouped_done, skipped, failed


def _move_media_to_product(channel: str, folder: str, members: list,
                           pub_cfg: dict) -> int:
    """انتقال رسانه‌های گروه به پوشه محصول روی هاست با یک اتصال FTP واحد (اول rename آنی)."""
    moves = []
    member_by_new = {}
    already_ok = 0
    for m in members:
        old_rel = (m.get("media_path") or "").lstrip("/")
        old_url = m.get("media_url") or ""
        if not old_rel or not old_url:
            continue
        new_rel = f"{channel}/{folder}/{os.path.basename(old_rel)}"
        if old_rel == new_rel:
            # اطمینان از percent-encoding صحیح در URL
            if pub_cfg.get("media_base_url"):
                m["media_url"] = publisher.encode_media_url(pub_cfg["media_base_url"], new_rel)
            already_ok += 1
            continue
        moves.append((old_rel, new_rel))
        member_by_new.setdefault(new_rel, []).append(m)

    if not moves:
        return already_ok

    res = publisher.ftp_move_files(moves, pub_cfg)
    for err_src, err_msg in res["errors"]:
        print(f"[group] move {err_src}: {err_msg}", flush=True)

    moved_now = 0
    for new_rel in res["ok"]:
        for m in member_by_new.get(new_rel, []):
            m["media_path"] = new_rel
            if pub_cfg.get("media_base_url"):
                m["media_url"] = publisher.encode_media_url(pub_cfg["media_base_url"], new_rel)
            moved_now += 1
    return already_ok + moved_now


@app.route("/admin/migrate-media", methods=["POST"])
def admin_migrate_media():
    """مهاجرت رسانه‌های ذخیره‌شده روی ولوم Railway به هاست cPanel با ساختار per-post:
    <channel>/post-<id>/ یا <channel>/album-<group>/.
    برای هر پیامِ دارای media_path محلی: FTP آپلود → پاک‌سازی محلی →
    به‌روزرسانی media_path/media_url در store و ارسال متادیتای نو به receiver."""
    r = require_admin()
    if r:
        return r
    global _job_state
    channel = request.form.get("channel", "").strip().lstrip("@")
    limit = min(int(request.form.get("limit", 500) or 500), 2000)
    with _job_lock:
        if _job_state.get("running"):
            return redirect(url_for("admin", result="fetch_err=یک کار در حال اجراست؛ کمی صبر کنید."))
        _job_state = {"running": True, "channel": channel + " (migrate-media)",
                      "result": None, "started": time.time()}

    def job():
        global _job_state
        pub_cfg = publisher.publish_config()
        if not (publisher.publish_enabled(pub_cfg) and pub_cfg["ftp_host"]):
            with _job_lock:
                _job_state = {"running": False, "channel": channel, "started": 0,
                              "result": {"ok": False,
                                         "error": "FTP/endpoint ست نشده است."}}
            return
        msgs = store.get_messages(channel, limit)
        uploaded, skipped, fail = 0, 0, 0
        for m in msgs:
            mp = m.get("media_path") or ""
            if not mp:
                continue
            # فقط رسانه‌هایی که هنوز محلی هستند (مسیر نسبی از media root دائمی)
            local_path = os.path.join(DATA_DIR, "media", mp.replace("/", os.sep))
            if not os.path.isfile(local_path):
                skipped += 1
                continue
            try:
                m["channel"] = channel
                pr = publisher.publish_message(m, pub_cfg, media_root=os.path.join(DATA_DIR, "media"))
                if pr.get("ok"):
                    uploaded += 1
                    store.upsert_messages(channel, [m])  # media_path/url جدید ذخیره شود
                elif str(pr.get("ftp", "")).startswith("error"):
                    fail += 1
                    print(f"[migrate] @{channel}#{m.get('id')}: {pr.get('ftp')}", flush=True)
            except Exception as me:
                fail += 1
                print(f"[migrate] @{channel}#{m.get('id')}: {me}", flush=True)
        with _job_lock:
            _job_state = {"running": False, "channel": channel, "started": 0,
                          "result": {"ok": True, "uploaded": uploaded,
                                     "skipped": skipped, "failed": fail}}

    threading.Thread(target=job, daemon=True).start()
    flash(f"مهاجرت رسانه‌های @{channel} شروع شد؛ نتیجه را از «وضعیت کار» ببینید.")
    return redirect(url_for("admin"))


@app.route("/admin/relay", methods=["POST"])
def admin_relay():
    r = require_admin()
    if r:
        return r
    s = store.get_settings()
    s["relay_mode"] = request.form.get("relay_mode", "none")
    s["relay_proxy"] = request.form.get("relay_proxy", "").strip()
    s["relay_base_url"] = request.form.get("relay_base_url", "").strip().rstrip("/")
    s["force_ipv4"] = request.form.get("force_ipv4") == "on"
    store.save_settings(s)
    apply_network_settings()
    flash("مسیر اتصال ذخیره و اعمال شد ✓ — دوباره تست اتصال را بگیرید.")
    return redirect(url_for("admin"))


# ---------- ورود تلگرام (روش اول: Telethon) ----------
@app.route("/admin/telegram/send-code", methods=["POST"])
def tg_send_code():
    r = require_admin()
    if r:
        return r
    try:
        saved = store.get_settings()
        api_id = int(request.form.get("api_id", "") or API_ID_ENV or saved.get("api_id", "") or 0)
        api_hash = (request.form.get("api_hash", "").strip()
                    or API_HASH_ENV or saved.get("api_hash", ""))
        phone = request.form.get("phone", "").strip()
        if not (api_id and api_hash and phone):
            raise ValueError("همه فیلدها را پر کنید.")
        # Keep API credentials in the persistent settings file, not only in process memory.
        saved["api_id"] = str(api_id)
        saved["api_hash"] = api_hash
        store.save_settings(saved)
        res = tg_client.send_code(api_id, api_hash, phone)
        if not res["ok"]:
            raise ValueError(res["error"])
        session["tg_tmp"] = {"session": res["session"],
                             "phone_code_hash": res["phone_code_hash"],
                             "api_id": api_id, "api_hash": api_hash,
                             "phone": phone}
        flash("کد ورود ارسال شد؛ کد ۵ رقمی را در فیلد کد وارد کنید.")
    except Exception as e:
        flash(f"خطا: {e}")
    return redirect(url_for("admin"))


@app.route("/admin/telegram/signin", methods=["POST"])
def tg_signin():
    r = require_admin()
    if r:
        return r
    tmp = session.get("tg_tmp")
    if not tmp:
        flash("اول شماره را وارد و کد درخواست کنید.")
        return redirect(url_for("admin"))
    res = tg_client.sign_in(tmp["api_id"], tmp["api_hash"], tmp["session"],
                            tmp["phone"], request.form.get("code", "").strip(),
                            tmp["phone_code_hash"],
                            request.form.get("password", "").strip())
    if res["ok"]:
        s = store.get_settings()
        s["tg_session"] = res["session"]
        store.save_settings(s)
        session.pop("tg_tmp", None)
        flash(f"ورود موفق ({res.get('name', '').strip()}) و ذخیره سشن ✓")
    else:
        flash(f"خطا: {res['error']}")
    return redirect(url_for("admin"))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port)
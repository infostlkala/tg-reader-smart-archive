"""Telegram Public Channel Reader — Flask app for Liara
صفحه عمومی برای نمایش محتوا + صفحه ادمین محافظت‌شده با رمز برای تنظیم متغیرها."""
import gc
import hmac
import os
import sys
import json
import socket
import threading
import time
from collections import deque, Counter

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
import archive_cleaner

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

# ---------- بافر لاگ زنده برای کنسول پنل مدیریت ----------
_log_lock = threading.Lock()
_log_buffer = deque(maxlen=250)


def _log(tag: str, message: str, level: str = "info"):
    ts = time.strftime("%H:%M:%S")
    entry = {"ts": ts, "tag": tag, "level": level, "msg": str(message)[:400]}
    with _log_lock:
        _log_buffer.append(entry)
    print(f"[{tag}] {message}", flush=True)

# ---------- متغیرهای هوش مصنوعی (پیش‌فرض از محیط، قابل بازنویسی از پنل) ----------
AI_API_BASE_URL = (os.environ.get("AI_API_BASE_URL") or "").strip().rstrip("/")
AI_API_KEY = (os.environ.get("AI_API_KEY") or "").strip()
AI_MODEL = (os.environ.get("AI_MODEL") or "").strip()

# کلیدهای محیطی که در بکاپ ابری (روی سایت) ذخیره می‌شوند تا سرور Railway جدید فقط با BOOTSTRAP_CONFIG بالا بیاید
PORTABLE_ENV_KEYS = (
    "FTP_HOST", "FTP_PORT", "FTP_USER", "FTP_PASS", "FTP_SECURE",
    "FTP_REMOTE_DIR", "MEDIA_PUBLIC_BASE_URL", "MAX_MEDIA_MB",
    "VISION_ENABLED", "AI_API_BASE_URL", "AI_API_KEY", "AI_MODEL",
    "ADMIN_PASSWORD", "API_ID", "API_HASH", "TG_SESSION", "TG_PROXY",
)
_HYDRATED_FROM_CLOUD = False


def current_pub_cfg() -> dict:
    """تنظیمات انتشار با fallback خودکار از runtime_env بازیابی‌شده از سایت."""
    fb = store.get_settings().get("runtime_env") or {}
    return publisher.publish_config(fallback_env=fb)


def effective_admin_password() -> str:
    env_pw = (os.environ.get("ADMIN_PASSWORD") or "").strip()
    if env_pw:
        return env_pw
    fb = store.get_settings().get("runtime_env") or {}
    return (fb.get("ADMIN_PASSWORD") or "").strip() or ADMIN_PASSWORD


def _pause_file() -> str:
    return os.path.join(DATA_DIR, "worker.paused")


def is_locally_paused() -> bool:
    return os.path.isfile(_pause_file())


def set_locally_paused(paused: bool):
    p = _pause_file()
    if paused:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S"))
    else:
        try:
            os.remove(p)
        except OSError:
            pass


def ai_cfg() -> dict:
    """تنظیمات هوش مصنوعی: اول از پنل (store)، بعد متغیر محیطی، بعد runtime_env بازیابی‌شده."""
    s = store.get_settings()
    fb = s.get("runtime_env") or {}
    vis_env = os.environ.get("VISION_ENABLED")
    if vis_env is None:
        vis_env = str(fb.get("VISION_ENABLED") if fb.get("VISION_ENABLED") is not None else "1")
    return {
        "base_url": (s.get("ai_base_url") or AI_API_BASE_URL or fb.get("AI_API_BASE_URL") or "").strip().rstrip("/"),
        "api_key": (s.get("ai_api_key") or AI_API_KEY or fb.get("AI_API_KEY") or "").strip(),
        "model": (s.get("ai_model") or AI_MODEL or fb.get("AI_MODEL") or "").strip(),
        "vision": bool(s.get("ai_vision", True)) and str(vis_env).strip() == "1",
    }


def _collect_runtime_env() -> dict:
    """جمع‌آوری متغیرهای قابل انتقال از محیط فعلی + fallback ذخیره‌شده."""
    saved_fb = store.get_settings().get("runtime_env") or {}
    out = {}
    for k in PORTABLE_ENV_KEYS:
        val = (os.environ.get(k) or "").strip() or (str(saved_fb.get(k) or "")).strip()
        if val:
            out[k] = val
    return out


def build_cloud_state() -> dict:
    """بسته کامل وضعیت سرور برای ذخیره در دیتابیس سایت و بازیابی فوری روی سرور Railway جدید."""
    s = store.get_settings()
    # اطمینان از ذخیره api_id/api_hash/tg_session حتی اگر فقط در env باشند
    clean_settings = dict(s)
    clean_settings.pop("runtime_env", None)
    if API_ID_ENV and not clean_settings.get("api_id"):
        clean_settings["api_id"] = API_ID_ENV
    if API_HASH_ENV and not clean_settings.get("api_hash"):
        clean_settings["api_hash"] = API_HASH_ENV
    if TG_SESSION_ENV and not clean_settings.get("tg_session"):
        clean_settings["tg_session"] = TG_SESSION_ENV
    return {
        "version": 1,
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        "settings": clean_settings,
        "runtime_env": _collect_runtime_env(),
        "deleted_folders": store.get_deleted_folders(),
    }


def sync_state_to_cloud(reason: str = "auto") -> dict:
    """پشتیبان‌گیری امن وضعیت سرور روی دیتابیس سایت (tg_app_state)."""
    cfg = current_pub_cfg()
    if not publisher.publish_enabled(cfg):
        return {"ok": False, "error": "انتشار (PUBLISH_ENDPOINT_URL/SECRET) تنظیم نشده است."}
    state = build_cloud_state()
    res = publisher.save_cloud_state(state, cfg)
    now_str = res.get("updated_at") or state["saved_at"]
    store.save_settings({"last_cloud_backup": now_str, "runtime_env": state["runtime_env"]})
    print(f"[cloud-state] backup OK ({reason}, {res.get('bytes', 0)} bytes)", flush=True)
    return {"ok": True, "updated_at": now_str, "bytes": res.get("bytes", 0)}


def _sync_state_async(reason: str = "auto"):
    def _run():
        try:
            sync_state_to_cloud(reason=reason)
        except Exception as e:
            print(f"[cloud-state] auto-backup failed ({reason}): {str(e)[:120]}", flush=True)
    threading.Thread(target=_run, daemon=True).start()


_hydrate_lock = threading.Lock()


def auto_hydrate_from_cloud(force: bool = False, include_messages: bool = True) -> dict:
    """بازیابی خودکار هنگام بالا آمدن سرور تازه (حتی بدون Volume مثل Render Free):
    - include_messages=False → بازیابی سریع فقط تنظیمات/سشن/رمز (زیر ۱ ثانیه برای باز شدن فوری پورت)
    - include_messages=True  → بازیابی تنظیمات + کل پیام‌های MySQL سایت"""
    global _HYDRATED_FROM_CLOUD
    if not _hydrate_lock.acquire(blocking=False):
        return {"ok": True, "skipped": True, "reason": "hydrate already in progress"}
    try:
        return _auto_hydrate_from_cloud_impl(force=force, include_messages=include_messages)
    finally:
        _hydrate_lock.release()


def _auto_hydrate_from_cloud_impl(force: bool = False, include_messages: bool = True) -> dict:
    global _HYDRATED_FROM_CLOUD
    cfg = current_pub_cfg()
    if not publisher.publish_enabled(cfg):
        return {"ok": False, "skipped": True, "reason": "publish not enabled"}
    s = store.get_settings()
    has_sess = bool(s.get("tg_session") or TG_SESSION_ENV)
    local_total = store.total_count()
    if not force and has_sess and (not include_messages or local_total > 0):
        return {"ok": True, "skipped": True, "reason": "local state present"}
    restored_settings = False
    restored_messages = 0
    try:
        if force or not has_sess:
            st_res = publisher.load_cloud_state(cfg)
            if st_res.get("found") and isinstance(st_res.get("state"), dict):
                cloud_state = st_res["state"]
                cs = cloud_state.get("settings") or {}
                renv = cloud_state.get("runtime_env") or {}
                merged = dict(cs)
                if renv:
                    merged["runtime_env"] = renv
                if st_res.get("updated_at"):
                    merged["last_cloud_backup"] = str(st_res["updated_at"])
                store.save_settings(merged)
                if isinstance(cloud_state.get("deleted_folders"), list):
                    store.restore_deleted_folders(cloud_state["deleted_folders"])
                apply_network_settings()
                restored_settings = True
        if include_messages and (force or local_total == 0):
            _log("hydrate", "در حال بازیابی صفحه‌بندی‌شده پیام‌ها از دیتابیس سایت...", "info")
            channels_seen = set()
            offset = 0
            page_size = 250
            while restored_messages < 10000:
                batch_res = publisher._post_json(
                    cfg, {"action": "export_messages", "limit": page_size, "offset": offset},
                    timeout=45, retries=4
                )
                batch = batch_res.get("messages") or []
                if not batch:
                    break
                by_ch = {}
                for m in batch:
                    ch = (m.get("channel") or "").strip()
                    if ch:
                        by_ch.setdefault(ch, []).append(m)
                        channels_seen.add(ch)
                for ch, ch_msgs in by_ch.items():
                    store.upsert_messages(ch, ch_msgs)
                    restored_messages += len(ch_msgs)
                batch_len = len(batch)
                del batch, by_ch
                gc.collect()
                if len(channels_seen) == 0 or batch_len < page_size:
                    break
                offset += page_size
                time.sleep(0.4)
            # اگر کانال‌ها هنوز روی پیش‌فرض telegram مانده‌اند، از کانال‌های دیتابیس پر کن
            cur_s = store.get_settings()
            if channels_seen and (not cur_s.get("channels") or cur_s.get("channels") == ["telegram"]):
                store.save_settings({"channels": sorted(channels_seen)})
        if restored_settings or restored_messages > 0:
            _HYDRATED_FROM_CLOUD = True
        _log("hydrate", f"cloud restore OK: settings={restored_settings}, messages={restored_messages}", "ok")
        return {"ok": True, "settings": restored_settings, "messages": restored_messages}
    except Exception as e:
        _log("hydrate", f"cloud restore failed: {str(e)[:160]}", "err")
        return {"ok": False, "error": str(e)[:200]}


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
        prompt = products.build_retail_product_prompt(
            caption=text_body,
            filename=filename,
            include_folder=False,
        )
        response = requests.post(
            cfg["base_url"] + "/chat/completions",
            headers={"Authorization": "Bearer " + cfg["api_key"],
                     "Content-Type": "application/json",
                     "User-Agent": products.AI_USER_AGENT},
            json={"model": cfg["model"], "temperature": 0.35,
                  "messages": [{"role": "system", "content": products.RETAIL_SYSTEM_PROMPT},
                               {"role": "user", "content": prompt}]},
            timeout=45)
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


def _auto_group_new(channel: str, new_msgs: list, skip_oldest_group: bool = False) -> int:
    """بعد از دریافت پیام‌های جدید: اگر پست فایل‌دار جدید رسیده،
    گروه‌بندی محصولات جدید (حتی بدون AI، با قاعده zip-boundary) انجام می‌شود."""
    if not new_msgs or not publisher.publish_enabled(current_pub_cfg()):
        return 0
    if not any(products.is_file_post(m) for m in new_msgs):
        return 0  # پست فایل‌دار جدیدی نیست؛ الگوی محصول تکمیل نشده
    try:
        grouped, _, _ = _group_products_job(channel, only_ungrouped=True, skip_oldest_group=skip_oldest_group)
        if grouped:
            print(f"[group] @{channel}: auto-grouped {grouped} product(s)", flush=True)
        return grouped
    except Exception as ge:
        print(f"[group] @{channel}: auto failed: {ge}", flush=True)
        return 0


def _clean_local_archive_for_msg(msg: dict, media_root: str) -> dict | None:
    """پاک‌سازی خودکار فایل آرشیو/مدل دانلودشده: حذف logo.jpeg و README.txt،
    نام‌گذاری انگلیسی با پسوند stlkala.com و زیپ مجدد پیش از آپلود به سایت."""
    if not media_root or not msg.get("media_path"):
        return None
    if not products.is_file_post(msg):
        return None
    local_path = os.path.join(media_root, msg["media_path"].replace("/", os.sep))
    if not os.path.isfile(local_path):
        return None
    res = archive_cleaner.clean_and_rezip(
        local_path=local_path,
        original_name=msg.get("media_name") or os.path.basename(local_path),
        product_folder=msg.get("product_folder") or "",
        msg_id=msg.get("id") or "",
        caption=msg.get("text") or "",
    )
    if res.get("ok") and res.get("changed"):
        msg["media_name"] = res["name"]
        msg["media_path"] = os.path.relpath(res["path"], media_root).replace(os.sep, "/")
        msg["media_mime"] = "application/zip"
        msg["archive_cleaned"] = True
        print(f"[clean] #{msg.get('id')}: stripped={res.get('removed')} -> {res['name']}", flush=True)
    elif res.get("error"):
        print(f"[clean] #{msg.get('id')}: skipped ({res['error']})", flush=True)
    return res


def do_fetch(channel: str, full_history: bool = False,
             offset_id: int = 0, fetch_limit: int | None = None,
             auto_group: bool = True, cancel_check=None,
             progress_cb=None) -> dict:
    """یک بار دریافت پیام‌های جدید یک کانال و ذخیره (افزایشی، بر اساس min_id).
    full_history=True → از اول کانال (min_id=0) دریافت می‌شود.
    اگر انتشار (endpoint/FTP) تنظیم شده باشد، هر پیام به cPanel منتشر می‌شود و
    فایل رسانه از تمپ حذف می‌شود؛ در غیر این صورت مثل قبل محلی نگه داشته می‌شود."""
    s = store.get_settings()
    engine = s.get("engine", "telethon")
    pub_cfg = current_pub_cfg()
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
                offset_id=offset_id,
                cancel_check=cancel_check,
                progress_cb=progress_cb)
            if not res.get("ok"):
                return {"ok": False, "new": 0, "error": res.get("error", "خطای ناشناخته")}
            cancelled = bool(res.get("cancelled"))
            msgs = []
            for m in res["messages"]:
                if cancel_check and cancel_check():
                    cancelled = True
                    break
                m = enrich_message(m, channel)
                _clean_local_archive_for_msg(m, media_root)
                msgs.append(m)
            if msgs:
                store.upsert_messages(channel, msgs)
            published, ftp_errors = 0, 0
            if do_publish and msgs and not cancelled:
                for idx, m in enumerate(msgs, 1):
                    if cancel_check and cancel_check():
                        cancelled = True
                        break
                    if progress_cb:
                        progress_cb(idx, len(msgs), f"انتشار پیام #{m.get('id')}")
                    try:
                        pr = publisher.publish_message(m, pub_cfg, media_root=media_root, channel=channel)
                        if pr.get("ok"):
                            published += 1
                        if str(pr.get("ftp", "")).startswith("error"):
                            ftp_errors += 1
                    except Exception as pe:
                        print(f"[publish] @{channel}#{m.get('id')}: {pe}", flush=True)
                store.upsert_messages(channel, msgs)  # مسیر/URL نهایی رسانه به‌صورت دسته‌ای ذخیره شود
            grouped_cnt = _auto_group_new(channel, msgs) if (auto_group and msgs and not cancelled) else 0
            out = {"ok": not cancelled, "cancelled": cancelled,
                   "new": len(msgs), "title": res.get("title", ""),
                   "downloaded": sum(1 for m in msgs if m.get("media_path")),
                   "published": published, "ftp_errors": ftp_errors,
                   "grouped": grouped_cnt}
            if cancelled:
                out["error"] = f"دریافت متوقف شد ({len(msgs)} پیام ذخیره، {published} منتشر)."
            del msgs
            gc.collect()
            return out
        else:  # web
            msgs = scraper.fetch_new(channel,
                                     max_pages=s.get("web_max_pages", 5),
                                     min_id=0 if full_history else (store.latest_id(channel) or 0))
            cancelled = bool(cancel_check and cancel_check())
            if not cancelled:
                msgs = [enrich_message(m, channel) for m in msgs]
                store.upsert_messages(channel, msgs)
            published = 0
            if do_publish and msgs and not cancelled:
                for idx, m in enumerate(msgs, 1):
                    if cancel_check and cancel_check():
                        cancelled = True
                        break
                    if progress_cb:
                        progress_cb(idx, len(msgs), f"انتشار پیام #{m.get('id')}")
                    try:
                        if publisher.publish_message(m, pub_cfg, media_root=media_root, channel=channel).get("ok"):
                            published += 1
                    except Exception as pe:
                        print(f"[publish] @{channel}#{m.get('id')}: {pe}", flush=True)
                store.upsert_messages(channel, msgs)
            out = {"ok": not cancelled, "cancelled": cancelled,
                   "new": len(msgs) if not cancelled else 0,
                   "downloaded": 0, "published": published}
            if cancelled:
                out["error"] = f"دریافت متوقف شد ({published} پیام منتشر شد)."
            return out
    except Exception as e:
        return {"ok": False, "new": 0, "error": str(e)}


_idle_backfill_lock = threading.Lock()
_idle_backfill_state = {
    "active": False,
    "channel": "",
    "phase": "idle",
    "current_oldest_id": None,
    "last_product_title": "",
    "last_product_msgs": 0,
    "total_products_extracted": 0,
    "last_run_at": "",
    "last_error": "",
}


def _set_backfill_state(**kw):
    with _idle_backfill_lock:
        _idle_backfill_state.update(kw)


def _get_backfill_state() -> dict:
    s = store.get_settings()
    with _idle_backfill_lock:
        st = dict(_idle_backfill_state)
    st["enabled"] = bool(s.get("idle_history_backfill", True))
    st["exhausted_channels"] = dict(s.get("backfill_exhausted") or {})
    return st


def do_idle_history_backfill_step(channel: str) -> dict:
    """تکمیل تدریجی تاریخچه کانال به صورت محصول-به-محصول در زمان بیکاری:
    هر بار دقیقاً یک محصول کامل (از فایل زیپ/مدل تا قبل از فایل محصول قدیمی‌تر) را استخراج،
    منتشر و گروه‌بندی می‌کند و سپس سراغ محصول بعدی می‌رود."""
    s = store.get_settings()
    engine = s.get("engine", "telethon")
    exhausted_map = dict(s.get("backfill_exhausted") or {})
    if exhausted_map.get(channel):
        _set_backfill_state(active=False, channel=channel, phase="exhausted")
        return {"ok": True, "new": 0, "exhausted": True}

    oldest = store.oldest_id(channel)
    if oldest is None:
        return do_fetch(channel, fetch_limit=min(20, int(s.get("idle_backfill_batch", 20) or 20)))
    if int(oldest) <= 1:
        exhausted_map[channel] = True
        store.save_settings({"backfill_exhausted": exhausted_map})
        _set_backfill_state(active=False, channel=channel, phase="exhausted", current_oldest_id=int(oldest))
        return {"ok": True, "new": 0, "exhausted": True}

    pub_cfg = current_pub_cfg()
    do_publish = publisher.publish_enabled(pub_cfg)
    media_root = MEDIA_TMP_ROOT if do_publish else os.path.join(DATA_DIR, "media")
    _set_backfill_state(
        active=True,
        channel=channel,
        phase="fetching",
        current_oldest_id=int(oldest),
        last_error="",
        last_run_at=time.strftime("%H:%M:%S"),
    )

    try:
        # واکشی در دسته‌های کوچک تا رسیدن به مرز فایل محصول قدیمی‌تر (حداکثر ۴۰ پیام برای یک محصول)
        chunk_size = 10
        max_chunks = 4
        cursor = int(oldest)
        collected_raw = []
        hit_next_product_file = False
        reached_channel_start = False

        for _ in range(max_chunks):
            if cursor <= 1:
                reached_channel_start = True
                break
            if engine == "telethon":
                api_id = int(API_ID_ENV or s.get("api_id", "") or 0)
                api_hash = API_HASH_ENV or s.get("api_hash", "")
                sess = TG_SESSION_ENV or s.get("tg_session", "")
                if not (api_id and api_hash and sess):
                    _set_backfill_state(active=False, phase="error", last_error="telegram_not_configured")
                    return {"ok": False, "new": 0, "error": "telegram_not_configured"}
                res = tg_client.fetch_messages(
                    api_id, api_hash, sess, channel,
                    limit=chunk_size,
                    min_id=0,
                    media_root=media_root,
                    offset_id=cursor,
                )
                if not res.get("ok"):
                    err = res.get("error", "خطای ناشناخته")
                    _set_backfill_state(active=False, phase="error", last_error=err)
                    return {"ok": False, "new": 0, "error": err}
                batch = res.get("messages") or []
            else:
                batch = scraper.fetch_older(channel, before_id=cursor, max_pages=1)

            if not batch:
                reached_channel_start = True
                break

            # مرتب‌سازی از جدیدترین به قدیمی‌ترین تا مرز محصول دقیق پیدا شود
            batch_sorted = sorted(batch, key=lambda x: int(x.get("id") or 0), reverse=True)
            files_in_collected = sum(1 for x in collected_raw if products.is_file_post(x))

            for m in batch_sorted:
                if products.is_file_post(m):
                    if files_in_collected >= 1:
                        # به فایل محصولِ قدیمی‌تر رسیدیم؛ همین‌جا متوقف می‌شویم تا محصول فعلی کامل بماند
                        hit_next_product_file = True
                        break
                    files_in_collected += 1
                collected_raw.append(m)

            if hit_next_product_file:
                break

            ids_b = [int(m["id"]) for m in batch_sorted if m.get("id")]
            min_b = min(ids_b) if ids_b else 1
            if min_b <= 1 or (engine == "telethon" and len(batch) < chunk_size):
                reached_channel_start = True
                break
            cursor = min_b

        if not collected_raw:
            exhausted_map[channel] = True
            store.save_settings({"backfill_exhausted": exhausted_map})
            _set_backfill_state(active=False, channel=channel, phase="exhausted")
            return {"ok": True, "new": 0, "exhausted": True}

        # فیلتر قطعی شناسه‌های تکراری پیش از پردازش/انتشار تا محصول تکراری ساخته نشود
        existing_ids = store.existing_message_ids(channel, [m.get("id") for m in collected_raw])
        fresh_raw = [m for m in collected_raw if m.get("id") is not None and str(m.get("id")) not in existing_ids]

        msgs = []
        for m in fresh_raw:
            m = enrich_message(m, channel)
            if engine == "telethon":
                _clean_local_archive_for_msg(m, media_root)
            msgs.append(m)

        new_inserted = store.upsert_messages(channel, msgs) if msgs else 0
        published = 0
        if do_publish and msgs:
            _set_backfill_state(phase="publishing")
            for m in msgs:
                try:
                    if publisher.publish_message(m, pub_cfg, media_root=media_root, channel=channel).get("ok"):
                        published += 1
                except Exception as pe:
                    print(f"[idle-backfill][publish] @{channel}#{m.get('id')}: {pe}", flush=True)
            store.upsert_messages(channel, msgs)

        exhausted_now = reached_channel_start and not hit_next_product_file
        if exhausted_now:
            exhausted_map[channel] = True
            store.save_settings({"backfill_exhausted": exhausted_map})

        grouped_cnt = 0
        if msgs:
            _set_backfill_state(phase="grouping")
            # چون دقیقاً یک محصول کامل تا مرز فایل قبلی استخراج شده، گروه‌بندی را کامل انجام می‌دهیم
            grouped_cnt = _auto_group_new(channel, msgs, skip_oldest_group=False)

        last_title = ""
        for m in msgs:
            if m.get("title"):
                last_title = str(m.get("title"))[:80]
                break
        if not last_title and msgs:
            last_title = str(msgs[0].get("media_name") or f"#{msgs[0].get('id')}")[:80]

        new_oldest = store.oldest_id(channel)
        with _idle_backfill_lock:
            _idle_backfill_state["active"] = False
            _idle_backfill_state["channel"] = channel
            _idle_backfill_state["phase"] = "exhausted" if exhausted_now else "idle"
            _idle_backfill_state["current_oldest_id"] = new_oldest
            if last_title:
                _idle_backfill_state["last_product_title"] = last_title
            _idle_backfill_state["last_product_msgs"] = len(msgs)
            _idle_backfill_state["total_products_extracted"] += max(0, int(grouped_cnt or (1 if published else 0)))
            _idle_backfill_state["last_run_at"] = time.strftime("%H:%M:%S")

        del msgs, collected_raw, fresh_raw
        gc.collect()
        return {
            "ok": True,
            "new": new_inserted,
            "published": published,
            "grouped": grouped_cnt,
            "exhausted": exhausted_now,
        }
    except Exception as e:
        _set_backfill_state(active=False, channel=channel, phase="error", last_error=str(e)[:200])
        return {"ok": False, "new": 0, "error": str(e)}


_worker_lock_fh = None
_worker_thread = None
_worker_pid = 0
_worker_start_lock = threading.Lock()
WORKER_BATCH_LIMIT = max(1, int(os.environ.get("WORKER_BATCH_LIMIT", "10") or 10))


def _worker_loop():
    """حلقه پس‌زمینه: ابتدا با اولویت کامل پیام‌های جدید تمام کانال‌ها را بررسی می‌کند،
    و فقط وقتی هیچ پست جدیدی نیامده (زمان بیکاری سرور) تاریخچه کانال‌ها را بدون تکرار تکمیل می‌کند."""
    if os.environ.get("AUTO_HYDRATE", "1") != "0" and store.total_count() == 0:
        auto_hydrate_from_cloud(force=False, include_messages=True)
    time.sleep(5)  # فرصت کوتاه تا سرور HTTP کاملاً تثبیت شود
    _log("worker", f"حلقه خودکار دریافت پیام‌ها فعال شد (pid={os.getpid()}, batch={WORKER_BATCH_LIMIT})", "ok")
    backfill_rr_idx = 0
    while True:
        # اگر بازیابی ابری هنگام بالا آمدن به دلیل تغییر IP/DNS یا قطعی موقت ناموفق بوده، خودکار مجدداً تلاش کن
        if os.environ.get("AUTO_HYDRATE", "1") != "0" and (not _HYDRATED_FROM_CLOUD or store.total_count() == 0):
            s_chk = store.get_settings()
            if not (s_chk.get("tg_session") or TG_SESSION_ENV) or store.total_count() == 0:
                auto_hydrate_from_cloud(force=False, include_messages=True)
        s = store.get_settings()
        had_full_batch = False
        total_new_this_cycle = 0
        backfill_did_work = False
        if s.get("live_listen", True) and not is_locally_paused():
            channels = list(s.get("channels", []))
            for ch in channels:
                r = do_fetch(ch, fetch_limit=WORKER_BATCH_LIMIT)
                got_new = int(r.get("new") or 0)
                total_new_this_cycle += got_new
                if got_new >= WORKER_BATCH_LIMIT:
                    had_full_batch = True
                lvl = "err" if r.get("error") else ("ok" if got_new else "info")
                _log("worker", f"@{ch}: new={r.get('new')} pub={r.get('published', 0)} grp={r.get('grouped', 0)} err={r.get('error', '-')}", lvl)
                gc.collect()

            # فقط زمانی که هیچ پست جدیدی از کانال‌ها نیامده (سرور بیکار است) و جاب دستی فعال نیست، یک قدم تاریخچه قدیمی‌تر را بررسی کن
            if total_new_this_cycle == 0 and s.get("idle_history_backfill", True) and channels and not _job_state.get("running"):
                if os.environ.get("AUTO_HYDRATE", "1") != "0" and store.total_count() == 0:
                    _set_backfill_state(active=False, phase="error", last_error="در انتظار تکمیل بازیابی ابری پیام‌ها")
                    _log("idle-backfill", "در انتظار تکمیل بازیابی ابری پیام‌ها از سایت پیش از استخراج تاریخچه", "info")
                else:
                    exhausted_map = s.get("backfill_exhausted") or {}
                    candidates = [c for c in channels if not exhausted_map.get(c)]
                    if candidates:
                        target_ch = candidates[backfill_rr_idx % len(candidates)]
                        backfill_rr_idx += 1
                        br = do_idle_history_backfill_step(target_ch)
                        lvl_b = "err" if br.get("error") else ("ok" if br.get("new") else "info")
                        _log(
                            "idle-backfill",
                            f"@{target_ch}: old_new={br.get('new', 0)} pub={br.get('published', 0)} grp={br.get('grouped', 0)} exhausted={br.get('exhausted', False)} err={br.get('error', '-')}",
                            lvl_b,
                        )
                        if (br.get("new") or 0) > 0:
                            backfill_did_work = True
                        gc.collect()

        # اولویت با فایل‌های جدید: اگر دسته کامل جدید بود ۱۵ ثانیه، اگر بیکار بود و تاریخچه پر شد ۲۰ ثانیه، وگرنه refresh_interval
        if had_full_batch:
            wait_s = 15
        elif backfill_did_work:
            wait_s = min(20, max(15, int(s.get("refresh_interval", 60))))
        else:
            wait_s = max(15, int(s.get("refresh_interval", 60)))
        time.sleep(wait_s)


def _start_worker():
    """راه‌اندازی ایمن ورکر در PID جاری (پس از fork در Gunicorn)."""
    global _worker_lock_fh, _worker_thread, _worker_pid
    pid = os.getpid()
    if _worker_pid == pid and _worker_thread is not None and _worker_thread.is_alive():
        return True
    with _worker_start_lock:
        if _worker_pid == pid and _worker_thread is not None and _worker_thread.is_alive():
            return True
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
                        return False
                open(lock_path, "x").close()
            t = threading.Thread(target=_worker_loop, daemon=True, name="tg-worker")
            t.start()
            _worker_thread = t
            _worker_pid = pid
            _log("worker", f"ترد ورکر در PID={pid} شروع به کار کرد", "ok")
            return True
        except OSError:
            return False


# بازیابی سریع تنظیمات/سشن (زیر ۱ ثانیه) برای بالا آمدن فوری سرور روی Render/PaaS
if os.environ.get("AUTO_HYDRATE", "1") != "0":
    auto_hydrate_from_cloud(force=False, include_messages=False)


@app.before_request
def _ensure_worker_after_fork():
    """در Gunicorn (به‌خصوص با --preload یا چند worker)، تردهای ساخته‌شده قبل از fork
    از بین می‌روند؛ این هوک در اولین درخواست HTTP (مثل /health) ورکر را داخل PID واقعی روشن می‌کند."""
    if os.environ.get("WORKER_ENABLED", "1") != "0":
        if _worker_pid != os.getpid() or _worker_thread is None or not _worker_thread.is_alive():
            _start_worker()


# اگر بیرون از Gunicorn (مثلاً اجرای محلی python app.py) اجرا شد، بلافاصله ورکر را شروع کن
_running_under_gunicorn = "gunicorn" in (sys.argv[0] if sys.argv else "").lower()
if not _running_under_gunicorn:
    if os.environ.get("WORKER_ENABLED", "1") != "0":
        _start_worker()
    elif os.environ.get("AUTO_HYDRATE", "1") != "0" and store.total_count() == 0:
        threading.Thread(target=auto_hydrate_from_cloud, kwargs={"force": False, "include_messages": True}, daemon=True).start()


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
    msgs = store.get_recent_activity_messages(active, limit) if active else []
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


@app.route("/api/sync-from-store", methods=["POST"])
def api_sync_from_store():
    """همگام‌سازی دوطرفه ویرایش/حذف محصول از سایت stlkala.com به سرور تلگرام."""
    pub_cfg = current_pub_cfg()
    # سایت با همان SYNC_SECRET خود پنل (PUBLISH_SECRET) صدا می‌زند؛ کلید بازگشتی current_pub_cfg «secret» است.
    expected = (
        os.environ.get("SYNC_SECRET", "").strip()
        or (pub_cfg.get("secret") or "").strip()
    )
    provided = (request.headers.get("X-Sync-Secret") or "").strip()
    if not expected or not provided or not hmac.compare_digest(expected, provided):
        return jsonify({"ok": False, "error": "unauthorized"}), 403

    data = request.get_json(silent=True) or {}
    act = str(data.get("action") or "").strip()
    channel = str(data.get("channel") or "").strip().lstrip("@")
    folder = str(data.get("product_folder") or "").strip()
    if not channel or not folder:
        return jsonify({"ok": False, "error": "channel and product_folder required"}), 400

    if act == "delete":
        affected = store.delete_product_folder(channel, folder)
        return jsonify({"ok": True, "action": "delete", "affected": affected})
    if act == "update":
        affected = store.update_product_folder(
            channel,
            folder,
            title=str(data.get("title") or "").strip(),
            description=str(data.get("description") or "").strip(),
            category=str(data.get("category") or "").strip(),
            tags=data.get("tags") if isinstance(data.get("tags"), list) else None,
        )
        return jsonify({"ok": True, "action": "update", "affected": affected})
    return jsonify({"ok": False, "error": "invalid action"}), 400


# ---------- ورود ادمین ----------
@app.route("/health")
def health_check():
    """بررسی سلامت و وضعیت بازیابی سرور (مفید برای Railway و اسکریپت انتقال ۱-کلیک)."""
    s = store.get_settings()
    channels = s.get("channels", [])
    pub = current_pub_cfg()
    return jsonify({
        "ok": True,
        "hydrated_from_cloud": _HYDRATED_FROM_CLOUD,
        "has_session": bool(s.get("tg_session") or TG_SESSION_ENV),
        "publish_on": publisher.publish_enabled(pub),
        "ftp_ready": bool(pub.get("ftp_host") and pub.get("ftp_user")),
        "worker_enabled": os.environ.get("WORKER_ENABLED", "1") != "0",
        "worker_alive": bool(_worker_thread is not None and _worker_thread.is_alive() and _worker_pid == os.getpid()),
        "worker_paused": is_locally_paused(),
        "live_listen": bool(s.get("live_listen", True)),
        "channels": channels,
        "total_messages": store.total_count(),
        "total_products": sum(store.product_count(ch) for ch in channels),
        "last_cloud_backup": s.get("last_cloud_backup") or "",
    })


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        if request.form.get("password", "") == effective_admin_password():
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
    pub = current_pub_cfg()
    return render_template("admin.html", settings=s, counts=counts,
                           product_counts=product_counts,
                           api_id_env=API_ID_ENV or s.get("api_id", ""),
                           api_hash_set=bool(API_HASH_ENV or s.get("api_hash", "")),
                           ai_effective=ai_eff,
                           ai_key_set=bool(ai_eff.get("api_key")),
                           publish_on=publisher.publish_enabled(pub),
                           ftp_ready=bool(pub.get("ftp_host") and pub.get("ftp_user")),
                           worker_paused=is_locally_paused(),
                           hydrated=_HYDRATED_FROM_CLOUD,
                           last_cloud_backup=s.get("last_cloud_backup") or "",
                           result=result, has_session=bool(s.get("tg_session") or TG_SESSION_ENV),
                           relay=tg_client.relay_settings())


@app.route("/admin/save", methods=["POST"])
def admin_save():
    r = require_admin()
    if r:
        return r
    raw_channels = [tg_client.normalize_channel(c) for c in
                    request.form.get("channels", "").splitlines() if c.strip()]
    # حذف تکراری با حفظ ترتیب
    dedup_channels = []
    seen_ch = set()
    for c in raw_channels:
        if c and c.lower() not in seen_ch:
            seen_ch.add(c.lower())
            dedup_channels.append(c)
    s = {
        "engine": request.form.get("engine", "telethon"),
        "channels": dedup_channels,
        "history_limit": int(request.form.get("history_limit", 100) or 100),
        "web_max_pages": int(request.form.get("web_max_pages", 5) or 5),
        "refresh_interval": int(request.form.get("refresh_interval", 60) or 60),
        "max_stored": int(request.form.get("max_stored", 2000) or 2000),
        "display_limit": int(request.form.get("display_limit", 50) or 50),
        "live_listen": request.form.get("live_listen") == "on",
        "idle_history_backfill": request.form.get("idle_history_backfill") == "on",
    }
    store.save_settings(s)
    _sync_state_async("admin_save")
    flash("تنظیمات ذخیره شد ✓ (بکاپ ابری هم به‌روزرسانی شد)")
    return redirect(url_for("admin"))


@app.route("/admin/channels/add", methods=["POST"])
def admin_channel_add():
    """افزودن کانال جدید (پشتیبانی از @username یا لینک t.me/...) + بررسی زنده در تلگرام + دریافت اولیه اختیاری."""
    r = require_admin()
    if r:
        return (jsonify({"ok": False, "error": "unauthorized"}), 401) if request.is_json else r
    is_json = request.is_json
    data = request.get_json(silent=True) if is_json else request.form
    raw = (data.get("channel") or "").strip()
    verify = str(data.get("verify", "1")).lower() not in ("0", "false", "off")
    fetch_now = str(data.get("fetch_now", "1")).lower() not in ("0", "false", "off")

    ch = tg_client.normalize_channel(raw)
    if not ch or not all(c.isalnum() or c in "_-." for c in ch):
        err = "نام کانال نامعتبر است (مثال: morozprintm یا https://t.me/morozprintm)."
        return (jsonify({"ok": False, "error": err}), 400) if is_json else (flash(err) or redirect(url_for("admin")))

    s = store.get_settings()
    channels = list(s.get("channels") or [])
    if any(c.lower() == ch.lower() for c in channels):
        err = f"کانال @{ch} از قبل در لیست وجود دارد."
        return (jsonify({"ok": False, "error": err}), 400) if is_json else (flash(err) or redirect(url_for("admin")))

    title = ch
    api_id = int(API_ID_ENV or s.get("api_id", "") or 0)
    api_hash = API_HASH_ENV or s.get("api_hash", "")
    sess = TG_SESSION_ENV or s.get("tg_session", "")
    if verify and api_id and api_hash and sess and s.get("engine", "telethon") == "telethon":
        chk = tg_client.check_channel(api_id, api_hash, sess, ch)
        if not chk.get("ok"):
            err = chk.get("error", "خطا در بررسی کانال")
            return (jsonify({"ok": False, "error": err}), 400) if is_json else (flash(f"❌ {err}") or redirect(url_for("admin")))
        ch = chk.get("username") or ch
        title = chk.get("title") or ch

    channels.append(ch)
    store.save_settings({"channels": channels})
    _sync_state_async("channel_add")
    _log("channels", f"کانال جدید اضافه شد: @{ch} ({title})", "ok")

    started_fetch = False
    if fetch_now:
        jid = _job_try_start(ch + " (initial-fetch)", detail=f"دریافت اولیه @{ch}")
        if jid:
            started_fetch = True
            def _init_fetch():
                try:
                    res = do_fetch(
                        ch, fetch_limit=WORKER_BATCH_LIMIT,
                        cancel_check=lambda: _job_cancelled(jid),
                        progress_cb=lambda d, t, msg="": _job_progress(d, t, msg, jid=jid),
                    )
                except Exception as e:
                    res = {"ok": False, "new": 0, "error": str(e)}
                _job_finish(jid, ch, res)
            threading.Thread(target=_init_fetch, daemon=True).start()

    if is_json:
        return jsonify({"ok": True, "channel": ch, "title": title,
                        "channels": channels, "started_fetch": started_fetch})
    flash(f"✅ کانال @{ch} ({title}) اضافه شد و بکاپ ابری به‌روزرسانی شد."
          + (" دریافت اولیه در پس‌زمینه شروع شد." if started_fetch else ""))
    return redirect(url_for("admin"))


@app.route("/admin/channels/remove", methods=["POST"])
def admin_channel_remove():
    """حذف یک کانال از لیست دریافت خودکار (داده‌های آرشیوشده قبلی حفظ می‌شوند)."""
    r = require_admin()
    if r:
        return (jsonify({"ok": False, "error": "unauthorized"}), 401) if request.is_json else r
    is_json = request.is_json
    data = request.get_json(silent=True) if is_json else request.form
    ch = tg_client.normalize_channel(data.get("channel") or "")
    s = store.get_settings()
    channels = list(s.get("channels") or [])
    new_channels = [c for c in channels if c.lower() != ch.lower()]
    if len(new_channels) == len(channels):
        err = f"کانال @{ch} در لیست پیدا نشد."
        return (jsonify({"ok": False, "error": err}), 404) if is_json else (flash(err) or redirect(url_for("admin")))

    store.save_settings({"channels": new_channels})
    _sync_state_async("channel_remove")
    _log("channels", f"کانال @{ch} از لیست دریافت حذف شد", "warn")
    if is_json:
        return jsonify({"ok": True, "removed": ch, "channels": new_channels})
    flash(f"کانال @{ch} از لیست دریافت حذف شد ✓")
    return redirect(url_for("admin"))


# ---------- وضعیت کار دریافت پس‌زمینه (دریافت دستی به‌صورت async + امکان لغو و توقف) ----------
_job_lock = threading.Lock()
_job_cancel_event = threading.Event()
_job_seq = 0
_job_state = {"running": False, "cancelling": False, "job_id": 0,
              "channel": "", "result": None, "started": 0.0,
              "done": 0, "total": 0, "detail": ""}


def _job_try_start(label: str, detail: str = "") -> int:
    """شروع اتمیک یک کار پس‌زمینه؛ اگر کاری در حال اجرا باشد 0 برمی‌گرداند."""
    global _job_state, _job_seq
    with _job_lock:
        if _job_state.get("running"):
            return 0
        _job_seq += 1
        _job_cancel_event.clear()
        _job_state = {
            "running": True, "cancelling": False, "job_id": _job_seq,
            "channel": label, "result": None, "started": time.time(),
            "done": 0, "total": 0, "detail": detail,
        }
        return _job_seq


def _job_cancelled(jid: int | None = None) -> bool:
    """بررسی اینکه آیا دستور توقف برای کار جاری صادر شده است یا نه."""
    if _job_cancel_event.is_set():
        return True
    if jid is not None:
        with _job_lock:
            if _job_seq != jid:
                return True
    return False


def _job_finish(jid: int, channel: str, res: dict):
    """ثبت پایان کار؛ اگر کار قبلاً لغو اجباری شده باشد از بازنویسی وضعیت جدید جلوگیری می‌کند."""
    global _job_state
    with _job_lock:
        if jid and _job_state.get("job_id") != jid:
            return
        _job_state = {
            "running": False, "cancelling": False, "job_id": jid,
            "channel": channel, "started": 0, "done": 0, "total": 0,
            "detail": "", "result": res,
        }


def _job_progress(done: int, total: int, detail: str = "", jid: int | None = None):
    with _job_lock:
        if _job_state.get("running") and (jid is None or _job_state.get("job_id") == jid):
            _job_state["done"] = int(done)
            _job_state["total"] = int(total)
            if not _job_state.get("cancelling"):
                _job_state["detail"] = str(detail)[:140]


def _run_fetch_job(jid: int, channel: str, full_history: bool = False):
    """اجرای دریافت در thread جدا؛ نتیجه در _job_state ذخیره می‌شود.
    دلیل: دریافت تاریخچه + دانلود رسانه + انتشار FTP ممکن است دقیقه‌ها طول
    بکشد و درون درخواست HTTP باعث timeout گنجورکورن می‌شود."""
    try:
        res = do_fetch(
            channel, full_history=full_history,
            cancel_check=lambda: _job_cancelled(jid),
            progress_cb=lambda d, t, msg="": _job_progress(d, t, msg, jid=jid),
        )
    except Exception as e:
        res = {"ok": False, "new": 0, "error": str(e)}
    _job_finish(jid, channel, res)


@app.route("/admin/fetch", methods=["POST"])
def admin_fetch():
    r = require_admin()
    if r:
        return r
    channel = request.form.get("channel", "").strip().lstrip("@")
    full = request.form.get("full") == "1"
    jid = _job_try_start(channel + (" (full-history)" if full else ""), detail=f"دریافت @{channel}")
    if not jid:
        return redirect(url_for("admin", result="fetch_err=یک کار در حال اجراست؛ می‌توانید آن را متوقف کنید یا کمی صبر کنید."))
    threading.Thread(target=_run_fetch_job, args=(jid, channel, full), daemon=True).start()
    flash(f"دریافت @{channel} در پس‌زمینه شروع شد؛ نتیجه را از بخش «وضعیت کار پس‌زمینه» ببینید.")
    return redirect(url_for("admin"))


@app.route("/admin/republish", methods=["POST"])
def admin_republish():
    """انتشار مجدد پیام‌های ذخیره‌شده به receiver.php به‌صورت دسته‌ای (شامل product_folder).
    limit=0 یا بزرگ → همگام‌سازی کل آرشیو. اگر AI فعال باشد پیام‌های fallback هم غنی می‌شوند."""
    r = require_admin()
    if r:
        return r
    channel = (request.form.get("channel") or _default_channel()).strip().lstrip("@")
    raw_limit = int(request.form.get("limit", 500) or 0)
    limit = 10**9 if raw_limit <= 0 else min(raw_limit, 5000)
    jid = _job_try_start(channel + " (republish)", detail=f"آماده‌سازی انتشار @{channel}")
    if not jid:
        return redirect(url_for("admin", result="fetch_err=یک کار در حال اجراست؛ می‌توانید آن را متوقف کنید یا کمی صبر کنید."))

    def job():
        pub_cfg = current_pub_cfg()
        if not publisher.publish_enabled(pub_cfg):
            _job_finish(jid, channel, {"ok": False, "error": "PUBLISH_ENDPOINT_URL/PUBLISH_SECRET ست نشده است."})
            return
        msgs = store.get_messages(channel, limit)
        ok, fail, ai_ok = 0, 0, 0
        ai_auth_broken = False
        has_ai = ai_ready()
        updated = []
        payloads = []
        cancelled = False
        for m in msgs:
            if _job_cancelled(jid):
                cancelled = True
                break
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
        if not cancelled:
            for i in range(0, len(payloads), 30):
                if _job_cancelled(jid):
                    cancelled = True
                    break
                chunk = payloads[i:i + 30]
                _job_progress(i, len(payloads), f"ارسال دسته {i // 30 + 1}", jid=jid)
                try:
                    res = publisher.post_metadata_batch(chunk, pub_cfg, chunk_size=30)
                    ok += int(res.get("stored") or len(chunk))
                except Exception as pe:
                    fail += len(chunk)
                    _log("republish", f"@{channel} chunk {i}: {pe}", "err")
        if cancelled:
            _log("republish", f"@{channel}: متوقف شد توسط مدیر (published={ok} fail={fail})", "warn")
            _job_finish(jid, channel, {
                "ok": False, "cancelled": True, "new": len(msgs),
                "published": ok, "ftp_errors": fail, "ai_generated": ai_ok,
                "error": f"انتشار مجدد متوقف شد ({ok} پیام پیش از توقف همگام‌سازی شد).",
            })
            return
        _job_progress(len(payloads), len(payloads), "کامل شد", jid=jid)
        _log("republish", f"@{channel}: published={ok} fail={fail} ai={ai_ok}", "ok" if fail == 0 else "warn")
        _job_finish(jid, channel, {
            "ok": fail == 0 or ok > 0, "new": len(msgs), "published": ok,
            "ftp_errors": fail, "ai_generated": ai_ok,
        })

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
        done = int(st.get("done") or 0)
        total = int(st.get("total") or 0)
        pct = round((done / total) * 100, 1) if total > 0 else min(round((elapsed / 300) * 100, 1), 95)
        return jsonify({"running": True, "cancelling": bool(st.get("cancelling")),
                        "job_id": st.get("job_id") or 0,
                        "channel": st.get("channel"),
                        "elapsed": elapsed, "done": done, "total": total,
                        "percent": pct, "detail": st.get("detail") or "",
                        "idle_backfill": _get_backfill_state()})
    return jsonify({"running": False, "cancelling": False,
                    "job_id": st.get("job_id") or 0,
                    "channel": st.get("channel"),
                    "result": st.get("result"),
                    "idle_backfill": _get_backfill_state()})


@app.route("/admin/job-cancel", methods=["POST"])
def admin_job_cancel():
    """توقف ایمن (نرم) یا لغو اجباری کار در حال اجرا در پس‌زمینه."""
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    data = request.get_json(silent=True) or request.form or {}
    force = str(data.get("force", "0")).lower() in ("1", "true", "yes", "on")
    global _job_state, _job_seq
    with _job_lock:
        if not _job_state.get("running"):
            return jsonify({"ok": True, "already_stopped": True,
                            "message": "در حال حاضر هیچ کاری در حال اجرا نیست."})
        ch = _job_state.get("channel") or ""
        _job_cancel_event.set()
        if force:
            _job_seq += 1
            _job_state = {
                "running": False, "cancelling": False, "job_id": _job_seq,
                "channel": ch, "started": 0, "done": 0, "total": 0,
                "detail": "",
                "result": {"ok": False, "cancelled": True,
                           "error": "عملیات با دستور مدیر لغو اجباری شد."},
            }
            _log("job", f"لغو اجباری کار پس‌زمینه: {ch}", "warn")
            return jsonify({"ok": True, "forced": True, "channel": ch,
                            "message": f"کار «{ch}» لغو اجباری شد و صف آزاد شد."})
        _job_state["cancelling"] = True
        _job_state["detail"] = "در حال توقف ایمن پس از اتمام مرحله جاری..."
    _log("job", f"درخواست توقف کار پس‌زمینه ارسال شد: {ch}", "warn")
    return jsonify({"ok": True, "forced": False, "channel": ch,
                    "message": f"درخواست توقف «{ch}» ارسال شد؛ به‌محض پایان مورد جاری متوقف می‌شود."})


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
            "Referer": (current_pub_cfg().get("media_base_url") or "https://stlkala.com/")}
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
    _sync_state_async("admin_ai_save")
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
    channel = (request.form.get("channel") or _default_channel()).strip().lstrip("@")
    target = min(int(request.form.get("target", HARVEST_TARGET) or HARVEST_TARGET), 300)
    jid = _job_try_start(channel + " (harvest)", detail=f"برداشت تاریخچه @{channel} (هدف {target} محصول)")
    if not jid:
        return redirect(url_for("admin", result="fetch_err=یک کار در حال اجراست؛ می‌توانید آن را متوقف کنید یا کمی صبر کنید."))

    def job():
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
            cancelled = False
            while total_products < target and rounds < 40:
                if _job_cancelled(jid):
                    cancelled = True
                    break
                rounds += 1
                _job_progress(total_products, target, f"دور {rounds} — {total_products}/{target} محصول", jid=jid)
                print(f"[harvest] round {rounds}: products={total_products}/{target} "
                      f"offset={offset}", flush=True)
                prev_count = store.count(channel)
                res = do_fetch(channel, offset_id=offset, fetch_limit=60, auto_group=False,
                               cancel_check=lambda: _job_cancelled(jid))
                if res.get("cancelled") or _job_cancelled(jid):
                    cancelled = True
                    break
                if not res.get("ok"):
                    raise RuntimeError(res.get("error", "fetch خطا"))
                # گروه‌بندی فقط خوشه‌های جدید/بی‌گروه (بدون پردازش مجدد همه محصولات قبلی)
                _group_products_job(channel, only_ungrouped=True, cancel_check=lambda: _job_cancelled(jid))
                total_products = store.product_count(channel)
                if _job_cancelled(jid):
                    cancelled = True
                    break
                new_count = store.count(channel)
                new_oldest = store.oldest_id(channel) or 0
                if new_count == prev_count or (offset != 0 and new_oldest >= offset):
                    # هیچ پیام قدیمی‌تری نیامد = به ابتدای کانال رسیدیم
                    print(f"[harvest] reached channel start at round {rounds}",
                          flush=True)
                    break
                offset = new_oldest
            if cancelled:
                _log("harvest", f"@{channel}: متوقف شد در دور {rounds} ({total_products}/{target} محصول)", "warn")
                _job_finish(jid, channel, {
                    "ok": False, "cancelled": True, "products": total_products,
                    "target": target, "rounds": rounds,
                    "error": f"برداشت تاریخچه متوقف شد ({total_products}/{target} محصول در {rounds} دور).",
                })
                return
            _job_finish(jid, channel, {
                "ok": True, "products": total_products,
                "target": target, "rounds": rounds,
            })
        except Exception as he:
            _job_finish(jid, channel, {"ok": False, "error": str(he)[:250]})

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
    pub_cfg = current_pub_cfg()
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
    channel = (request.form.get("channel") or _default_channel()).strip().lstrip("@")
    limit = min(int(request.form.get("limit", 100) or 100), 500)
    jid = _job_try_start(channel + " (repair-media)", detail=f"بررسی لینک‌های 404 در @{channel}")
    if not jid:
        return redirect(url_for("admin", result="fetch_err=یک کار در حال اجراست؛ می‌توانید آن را متوقف کنید یا کمی صبر کنید."))

    def job():
        s = store.get_settings()
        pub_cfg = current_pub_cfg()
        do_pub = publisher.publish_enabled(pub_cfg) and bool(pub_cfg["ftp_host"])
        if not do_pub:
            _job_finish(jid, channel, {"ok": False, "error": "FTP/endpoint ست نشده است."})
            return
        need = []
        hdrs = {"User-Agent": publisher.BROWSER_UA, "Accept": "*/*",
                "Referer": pub_cfg.get("media_base_url") or "https://stlkala.com/"}
        all_msgs = store.get_messages(channel, 10**9)
        for scan_i, m in enumerate(all_msgs, 1):
            if _job_cancelled(jid):
                _job_finish(jid, channel, {"ok": False, "cancelled": True, "recovered": 0, "failed": 0,
                                           "error": "بازیابی رسانه در مرحله اسکن متوقف شد."})
                return
            if len(need) >= limit:
                break
            if not m.get("has_media") or m.get("media_skipped"):
                continue
            if scan_i % 20 == 0:
                _job_progress(scan_i, len(all_msgs), f"اسکن لینک‌ها ({len(need)} مورد گم‌شده)", jid=jid)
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
            _job_finish(jid, channel, {"ok": True, "recovered": 0, "failed": 0})
            return
        api_id = int(API_ID_ENV or s.get("api_id", "") or 0)
        api_hash = API_HASH_ENV or s.get("api_hash", "")
        sess = TG_SESSION_ENV or s.get("tg_session", "")
        if not (api_id and api_hash and sess):
            _job_finish(jid, channel, {"ok": False, "error": "سشن تلگرام ست نشده است."})
            return
        import tempfile
        import shutil
        tmp_root = tempfile.mkdtemp(prefix="tg-repair-")
        ids = [int(m["id"]) for m in need]
        print(f"[repair] @{channel}: re-fetching {len(ids)} missing media messages", flush=True)
        res = tg_client.fetch_messages(
            api_id, api_hash, sess, channel,
            limit=0, min_id=0, media_root=tmp_root, only_ids=ids,
            cancel_check=lambda: _job_cancelled(jid),
            progress_cb=lambda d, t, msg="": _job_progress(d, t, msg, jid=jid),
        )
        recovered, failed = 0, 0
        cancelled = bool(res.get("cancelled"))
        updated = []
        try:
            if res.get("ok"):
                old_by_id = {str(m["id"]): m for m in need}
                for idx, fresh in enumerate(res["messages"], 1):
                    if _job_cancelled(jid):
                        cancelled = True
                        break
                    _job_progress(idx, len(res["messages"]), f"آپلود مجدد #{fresh.get('id')}", jid=jid)
                    old = old_by_id.get(str(fresh["id"]))
                    if not old or not fresh.get("media_path"):
                        continue
                    old.update({k: fresh[k] for k in ("media_name", "media_path",
                                                      "media_mime") if fresh.get(k)})
                    _clean_local_archive_for_msg(old, tmp_root)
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
        if cancelled:
            _log("repair", f"@{channel}: متوقف شد (recovered={recovered}, failed={failed})", "warn")
            _job_finish(jid, channel, {
                "ok": False, "cancelled": True, "recovered": recovered, "failed": failed,
                "error": f"بازیابی رسانه متوقف شد ({recovered} فایل پیش از توقف بازیابی شد).",
            })
            return
        _job_finish(jid, channel, {"ok": True, "recovered": recovered, "failed": failed})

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
    channel = (request.form.get("channel") or _default_channel()).strip().lstrip("@")
    only_ungrouped = request.form.get("only_ungrouped") == "1"
    jid = _job_try_start(channel + " (group-products)", detail=f"گروه‌بندی محصولات @{channel}")
    if not jid:
        return redirect(url_for("admin", result="fetch_err=یک کار در حال اجراست؛ می‌توانید آن را متوقف کنید یا کمی صبر کنید."))

    def job():
        try:
            groups_done, skipped, failed = _group_products_job(
                channel, only_ungrouped=only_ungrouped,
                cancel_check=lambda: _job_cancelled(jid),
                progress_cb=lambda d, t, msg="": _job_progress(d, t, msg, jid=jid),
            )
            if _job_cancelled(jid):
                _log("group", f"@{channel}: متوقف شد (grouped={groups_done}, skipped={skipped})", "warn")
                _job_finish(jid, channel, {
                    "ok": False, "cancelled": True,
                    "grouped": groups_done, "skipped": skipped, "failed": failed,
                    "error": f"گروه‌بندی متوقف شد ({groups_done} محصول پیش از توقف گروه‌بندی شد).",
                })
                return
            _job_finish(jid, channel, {
                "ok": failed == 0 or groups_done > 0, "grouped": groups_done,
                "skipped": skipped, "failed": failed,
            })
        except Exception as e:
            _job_finish(jid, channel, {"ok": False, "error": str(e)[:300]})

    threading.Thread(target=job, daemon=True).start()
    flash(f"گروه‌بندی محصولات @{channel} شروع شد؛ نتیجه را از «وضعیت کار» ببینید.")
    return redirect(url_for("admin"))


def _group_products_job(channel: str, only_ungrouped: bool = False,
                        cancel_check=None, progress_cb=None,
                        skip_oldest_group: bool = False) -> tuple:
    # گروه‌بندی zip-محور (قاعده کاربر): از هر zip تا zip قبلی = یک محصول
    pub_cfg = current_pub_cfg()
    if not publisher.publish_enabled(pub_cfg):
        raise RuntimeError("PUBLISH_ENDPOINT_URL/PUBLISH_SECRET ست نشده است.")
    _ai = ai_cfg()
    ai_ok = bool(_ai["base_url"] and _ai["api_key"] and _ai["model"])
    ai_auth_broken = False
    msgs = store.get_messages(channel, 10**9)
    media_msgs = [m for m in msgs if m.get("has_media") and m.get("media_url")]
    zgroups = products.zip_boundary_groups(media_msgs)
    if skip_oldest_group and len(zgroups) > 1:
        oldest_idx = min(
            range(len(zgroups)),
            key=lambda i: min((int(m.get("id") or 0) for m in (zgroups[i].get("members") or []) if m.get("id")), default=0),
        )
        zgroups = [zg for i, zg in enumerate(zgroups) if i != oldest_idx]
    print(f"[group] @{channel}: {len(zgroups)} zip-boundary group(s), "
          f"only_ungrouped={only_ungrouped}, ai={'ready' if ai_ok else 'OFF'} (model={_ai['model']})",
          flush=True)
    grouped_done = skipped = failed = 0
    seen_folders = {}
    for g_idx, zg in enumerate(zgroups, 1):
        if cancel_check and cancel_check():
            print(f"[group] @{channel}: cancelled at group {g_idx}/{len(zgroups)}", flush=True)
            break
        if progress_cb:
            progress_cb(g_idx - 1, len(zgroups), f"گروه {g_idx} از {len(zgroups)}")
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
            cap_text = (cap.get("text") or "") if cap else ""
            hint_name = zip_name or folder

            # اولویت اول: تحلیل بینایی عکس کاور محصول برای تولید عنوان و توضیحات
            if ai_ok and not ai_auth_broken and _ai["vision"] and need_ai_meta:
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
                        meta = products.ai_vision_describe(
                            img_r.content, ctype,
                            _ai["base_url"], _ai["api_key"], _ai["model"],
                            caption=cap_text, filename=hint_name, include_folder=True)
                        if not already_grouped and meta.get("folder_name"):
                            folder = products._slug(str(meta.get("folder_name") or ""), folder)
                        print(f"[group] محصول '{folder}': vision OK — {str(meta.get('title'))[:50]}", flush=True)
                    except Exception as ve:
                        if "401" in str(ve) or "403" in str(ve):
                            ai_auth_broken = True
                        print(f"[group] vision '{folder}': {str(ve)[:100]}", flush=True)

            # Fallback متنی فقط در صورتی که عکس موجود نباشد یا تحلیل تصویر ناموفق باشد
            if ai_ok and not ai_auth_broken and need_ai_meta and not meta and (cap is not None or zip_name):
                try:
                    meta = products._call_ai(
                        products.build_retail_product_prompt(
                            caption=cap_text,
                            filename=hint_name,
                            include_folder=True,
                        ),
                        _ai["base_url"], _ai["api_key"], _ai["model"])
                    if not already_grouped:
                        folder = products._slug(str(meta.get("folder_name") or ""), folder)
                    print(f"[group] zip#{z['id'] if z else '-'}: AI text fallback -> '{folder}'", flush=True)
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


@app.route("/admin/clean-archives", methods=["POST"])
def admin_clean_archives():
    """پاک‌سازی و زیپ مجدد فایل‌های آرشیو موجود روی سایت:
    دانلود فایل از سایت → حذف logo.jpeg و README.txt → زیپ مجدد با نام انگلیسی و پسوند stlkala.com →
    آپلود روی FTP و حذف فایل خام قبلی + به‌روزرسانی متادیتا در SQLite و MySQL سایت."""
    r = require_admin()
    if r:
        return r
    channel = (request.form.get("channel") or _default_channel()).strip().lstrip("@")
    raw_limit = int(request.form.get("limit", 100) or 0)
    limit = 10**9 if raw_limit <= 0 else min(raw_limit, 1000)
    force_raw = (request.form.get("force") or "").strip().lower()
    force = force_raw in ("1", "all", "true")
    force_all = force_raw == "all"
    jid = _job_try_start(channel + " (clean-archives)", detail=f"پاک‌سازی آرشیو @{channel}")
    if not jid:
        return redirect(url_for("admin", result="fetch_err=یک کار در حال اجراست؛ می‌توانید آن را متوقف کنید یا کمی صبر کنید."))

    def job():
        import tempfile as _tf
        import shutil as _sh
        pub_cfg = current_pub_cfg()
        if not (publisher.publish_enabled(pub_cfg) and pub_cfg.get("ftp_host") and pub_cfg.get("ftp_user")):
            _job_finish(jid, channel, {"ok": False, "error": "FTP/endpoint تنظیم نشده است."})
            return

        all_msgs = store.get_messages(channel, 10**9)
        targets = []
        for m in all_msgs:
            if not products.is_file_post(m) or not m.get("media_url"):
                continue
            cur_name = m.get("media_name") or os.path.basename((m.get("media_path") or "").split("?")[0])
            if m.get("archive_cleaned") and not force_all:
                continue
            if not force and archive_cleaner.is_already_branded_zip(cur_name):
                continue
            targets.append(m)
            if len(targets) >= limit:
                break

        cleaned = failed = stripped_total = 0
        cancelled = False
        hdrs = {"User-Agent": publisher.BROWSER_UA, "Accept": "*/*",
                "Referer": pub_cfg.get("media_base_url") or "https://stlkala.com/"}
        base_dir = (pub_cfg.get("ftp_remote_dir") or "").strip().strip("/")

        for idx, m in enumerate(targets, 1):
            if _job_cancelled(jid):
                cancelled = True
                break
            _job_progress(idx - 1, len(targets), f"#{m.get('id')} — {(m.get('media_name') or '')[:45]}", jid=jid)
            tmp_dir = _tf.mkdtemp(prefix="tg-clean-")
            try:
                old_rel = (m.get("media_path") or "").lstrip("/")
                old_fname = os.path.basename(old_rel) if old_rel else f"{m['id']}.zip"
                dl_path = os.path.join(tmp_dir, old_fname)

                # دانلود فایل فعلی از سایت به تمپ به‌صورت استریم (با امکان توقف وسط دانلود)
                with requests.get(m["media_url"], headers=hdrs, stream=True, timeout=60) as resp:
                    resp.raise_for_status()
                    with open(dl_path, "wb") as f:
                        for chunk in resp.iter_content(chunk_size=131072):
                            if _job_cancelled(jid):
                                cancelled = True
                                break
                            if chunk:
                                f.write(chunk)
                if cancelled:
                    break

                res = archive_cleaner.clean_and_rezip(
                    local_path=dl_path,
                    original_name=m.get("media_name") or old_fname,
                    product_folder=m.get("product_folder") or "",
                    msg_id=m.get("id") or "",
                    caption=m.get("text") or "",
                )
                if not res.get("ok"):
                    raise RuntimeError(res.get("error") or "خطا در زیپ مجدد")
                if _job_cancelled(jid):
                    cancelled = True
                    break

                new_name = res["name"]
                subdir = os.path.dirname(old_rel) if old_rel and "/" in old_rel else publisher.media_subdir(m)
                remote_dir = f"{base_dir}/{subdir}" if base_dir else subdir
                publisher.ftp_upload(res["path"], remote_dir, new_name, pub_cfg)

                new_rel = f"{subdir}/{new_name}"
                # حذف فایل خام قبلی روی FTP اگر نام تغییر کرده است
                if old_rel and old_rel != new_rel:
                    try:
                        ftp = publisher._ftp_connect(pub_cfg)
                        try:
                            old_ftp = f"/{base_dir}/{old_rel}" if base_dir else f"/{old_rel}"
                            ftp.delete(old_ftp)
                        finally:
                            publisher._ftp_close(ftp)
                    except Exception:
                        pass

                m["media_name"] = new_name
                m["media_path"] = new_rel
                if pub_cfg.get("media_base_url"):
                    m["media_url"] = publisher.encode_media_url(pub_cfg["media_base_url"], new_rel)
                m["media_mime"] = "application/zip"
                m["archive_cleaned"] = True
                # ذخیره فوری هر فایل در SQLite و ارسال متادیتای به‌روزشده به سایت
                store.upsert_messages(channel, [m])
                publisher.post_metadata(publisher.build_payload(m, channel=channel), pub_cfg)
                cleaned += 1
                stripped_total += len(res.get("removed") or [])
                _log("clean-archives", f"#{m['id']}: stripped={res.get('removed')} -> {new_name}", "ok")
                _job_progress(idx, len(targets), f"✓ {new_name[:45]}", jid=jid)
            except Exception as ce:
                failed += 1
                _log("clean-archives", f"#{m.get('id')} err: {str(ce)[:150]}", "err")
                _job_progress(idx, len(targets), f"✕ #{m.get('id')}", jid=jid)
            finally:
                _sh.rmtree(tmp_dir, ignore_errors=True)

        if cancelled:
            _log("clean-archives", f"@{channel}: متوقف شد (cleaned={cleaned}/{len(targets)}, failed={failed})", "warn")
            _job_finish(jid, channel, {
                "ok": False, "cancelled": True,
                "cleaned": cleaned, "stripped": stripped_total,
                "failed": failed, "total_candidates": len(targets),
                "error": f"پاک‌سازی آرشیو متوقف شد ({cleaned} از {len(targets)} فایل پیش از توقف پاک‌سازی شد).",
            })
            return

        _job_finish(jid, channel, {
            "ok": failed == 0 or cleaned > 0,
            "cleaned": cleaned, "stripped": stripped_total,
            "failed": failed, "total_candidates": len(targets),
        })

    threading.Thread(target=job, daemon=True).start()
    flash(f"پاک‌سازی و زیپ مجدد فایل‌های @{channel} شروع شد؛ نتیجه را از «وضعیت کار» ببینید.")
    return redirect(url_for("admin"))


# ---------- APIهای پیشرفته پنل مدیریت (آمار، لاگ زنده، مدیریت و ویرایش محصولات) ----------
def _collect_channel_products(channel: str) -> list:
    """تجمیع پیام‌های کانال به لیست ساختاریافته محصولات (مرتب از جدید به قدیم)."""
    msgs = store.get_messages(channel, 10**9)
    by_folder = {}
    for m in msgs:
        pf = (m.get("product_folder") or "").strip()
        if pf and m.get("media_url"):
            by_folder.setdefault(pf, []).append(m)

    bad_titles = {"تصویر تلگرام", "فایل تلگرام", "ویدئو تلگرام", "تصویر بدون توضیح",
                  "سند نامشخص", "بدون عنوان", "پیام تلگرام"}
    cards = []
    for folder, members in by_folder.items():
        newest = max((int(m["id"]) for m in members), default=0)
        file_m = next((m for m in members if products.is_file_post(m)), None)
        cover_m = next((m for m in members if m.get("has_media") == "photo" and m.get("media_url")), None)
        if not cover_m:
            cover_m = next((m for m in members if m.get("has_media") == "video" and m.get("media_url")), None)
        title = ""
        for m in members:
            t = (m.get("title") or "").strip()
            if t and t not in bad_titles and not t.startswith("http") and not t.lower().endswith(
                    (".jpg", ".jpeg", ".png", ".mp4", ".zip", ".stl", ".3mf", ".rar", ".7z")):
                title = t
                break
        if not title:
            cap_m = next((m for m in members if (m.get("text") or "").strip()), None)
            title = (cap_m["text"].strip().splitlines()[0][:75] if cap_m else
                     archive_cleaner.clean_english_slug(folder, folder).replace("-", " "))
        desc = next(((m.get("description") or "").strip() for m in members
                     if len((m.get("description") or "").strip()) > 10), "")
        cat = next(((m.get("category") or "").strip() for m in members
                    if (m.get("category") or "").strip() and m.get("category") != "سایر"), "مدل سه‌بعدی")
        tags = []
        seen_t = set()
        for m in members:
            for tg in (m.get("tags") or []):
                tg = str(tg).strip()
                if tg and tg not in seen_t:
                    seen_t.add(tg)
                    tags.append(tg)
        ai_gen = any(m.get("ai_status") == "generated" for m in members)
        file_name = (file_m.get("media_name") or "") if file_m else ""
        is_cleaned = bool(file_m and (file_m.get("archive_cleaned") or archive_cleaner.is_already_branded_zip(file_name)))
        date_str = next(((m.get("date") or "")[:16].replace("T", " ") for m in members if m.get("date")), "")
        cards.append({
            "folder": folder,
            "channel": channel,
            "newest_id": newest,
            "date": date_str,
            "title": title,
            "description": desc,
            "category": cat,
            "tags": tags[:8],
            "media_count": len(members),
            "cover_url": cover_m.get("media_url") if cover_m else "",
            "cover_is_video": bool(cover_m and cover_m.get("has_media") == "video"),
            "file_id": int(file_m["id"]) if file_m else None,
            "file_name": file_name,
            "file_url": file_m.get("media_url") if file_m else "",
            "archive_cleaned": is_cleaned,
            "ai_generated": ai_gen,
            "tg_link": f"https://t.me/{channel}/{newest}",
        })
    cards.sort(key=lambda x: x["newest_id"], reverse=True)
    return cards


@app.route("/admin/stats")
def admin_stats():
    """آمار تحلیلی کامل برای داشبورد حرفه‌ای (پشتیبانی از channel=all یا یک کانال مشخص)."""
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    s = store.get_settings()
    channels = list(s.get("channels") or [])
    req_ch = (request.args.get("channel") or "all").strip().lstrip("@")
    target_channels = channels if (not req_ch or req_ch.lower() == "all") else [req_ch]
    if not target_channels:
        target_channels = ["morozprintm"]

    msgs = []
    cards = []
    for ch in target_channels:
        msgs.extend(store.get_messages(ch, 10**9))
        cards.extend(_collect_channel_products(ch))

    total_msgs = len(msgs)
    total_media = sum(1 for m in msgs if m.get("media_url"))
    ai_gen = sum(1 for m in msgs if m.get("ai_status") == "generated")
    file_msgs = [m for m in msgs if products.is_file_post(m) and m.get("media_url")]
    cleaned_files = sum(
        1 for m in file_msgs
        if m.get("archive_cleaned") or archive_cleaner.is_already_branded_zip(m.get("media_name") or "")
    )
    cat_counts = Counter(c["category"] for c in cards).most_common(8)

    # توزیع پست‌ها در ۱۲ روز اخیر
    day_counts = Counter()
    for m in msgs:
        d = (m.get("date") or "")[:10]
        if len(d) == 10 and d[4] == "-":
            day_counts[d] += 1
    recent_days = sorted(day_counts.items())[-12:]

    pub = current_pub_cfg()
    return jsonify({
        "ok": True,
        "channel": req_ch or "all",
        "channels": channels,
        "total_messages": total_msgs,
        "total_media": total_media,
        "total_products": len(cards),
        "total_files": len(file_msgs),
        "cleaned_files": cleaned_files,
        "cleaned_pct": round((cleaned_files / len(file_msgs)) * 100, 1) if file_msgs else 0,
        "ai_generated": ai_gen,
        "ai_pct": round((ai_gen / total_msgs) * 100, 1) if total_msgs else 0,
        "products_with_ai": sum(1 for c in cards if c["ai_generated"]),
        "categories": [{"name": k, "count": v} for k, v in cat_counts],
        "daily": [{"day": k[5:], "count": v} for k, v in recent_days],
        "status": {
            "has_session": bool(s.get("tg_session") or TG_SESSION_ENV),
            "publish_on": publisher.publish_enabled(pub),
            "ftp_ready": bool(pub.get("ftp_host") and pub.get("ftp_user")),
            "live_listen": bool(s.get("live_listen", True)),
            "worker_paused": is_locally_paused(),
            "ai_ready": ai_ready(),
            "last_cloud_backup": s.get("last_cloud_backup") or "",
        },
    })


@app.route("/admin/logs")
def admin_logs():
    """خروجی کنسول لاگ‌های زنده سرور."""
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    q = (request.args.get("q") or "").strip().lower()
    lvl = (request.args.get("level") or "").strip().lower()
    with _log_lock:
        entries = list(_log_buffer)
    if q:
        entries = [e for e in entries if q in e["msg"].lower() or q in e["tag"].lower()]
    if lvl:
        entries = [e for e in entries if e["level"] == lvl]
    return jsonify({"ok": True, "entries": entries[-150:]})


@app.route("/admin/products")
def admin_products_list():
    """لیست صفحه‌بندی‌شده و قابل جستجو از محصولات (پشتیبانی از channel=all یا یک کانال مشخص)."""
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    channels = list(store.get_settings().get("channels") or [])
    req_ch = (request.args.get("channel") or "all").strip().lstrip("@")
    target_channels = channels if (not req_ch or req_ch.lower() == "all") else [req_ch]
    if not target_channels:
        target_channels = ["morozprintm"]

    q = (request.args.get("q") or "").strip().lower()
    flt = (request.args.get("filter") or "all").strip().lower()
    page = max(1, int(request.args.get("page", 1) or 1))
    per_page = min(50, max(6, int(request.args.get("per_page", 18) or 18)))

    cards = []
    for ch in target_channels:
        cards.extend(_collect_channel_products(ch))
    cards.sort(key=lambda x: (x["date"] or "", x["newest_id"]), reverse=True)

    out = []
    for c in cards:
        if flt == "ai" and not c["ai_generated"]:
            continue
        if flt == "no_ai" and c["ai_generated"]:
            continue
        if flt == "cleaned" and not c["archive_cleaned"]:
            continue
        if flt == "uncleaned" and (c["archive_cleaned"] or not c["file_url"]):
            continue
        if q:
            hay = f"{c['channel']} {c['title']} {c['description']} {c['folder']} {c['file_name']} {' '.join(c['tags'])} {c['newest_id']}".lower()
            if q not in hay:
                continue
        out.append(c)

    total = len(out)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    slice_items = out[(page - 1) * per_page: page * per_page]
    return jsonify({
        "ok": True, "channel": req_ch or "all", "total": total, "page": page, "pages": pages,
        "items": slice_items,
    })


@app.route("/admin/product/edit", methods=["POST"])
def admin_product_edit():
    """ویرایش مستقیم عنوان، توضیح، دسته‌بندی و تگ‌های یک محصول و همگام‌سازی فوری با سایت."""
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    ch = (data.get("channel") or _default_channel()).strip().lstrip("@")
    folder = (data.get("folder") or "").strip()
    if not folder:
        return jsonify({"ok": False, "error": "شناسه پوشه محصول الزامی است"}), 400
    title = (data.get("title") or "").strip()[:200]
    desc = (data.get("description") or "").strip()[:1500]
    cat = (data.get("category") or "").strip()[:80]
    raw_tags = data.get("tags")
    if isinstance(raw_tags, str):
        tags = [x.strip()[:50] for x in raw_tags.replace("،", ",").split(",") if x.strip()][:12]
    elif isinstance(raw_tags, list):
        tags = [str(x).strip()[:50] for x in raw_tags if str(x).strip()][:12]
    else:
        tags = None

    msgs = store.get_messages(ch, 10**9)
    members = [m for m in msgs if (m.get("product_folder") or "").strip() == folder]
    if not members:
        return jsonify({"ok": False, "error": "محصول یافت نشد"}), 404

    payloads = []
    for m in members:
        if title:
            m["title"] = title
        if desc is not None:
            m["description"] = desc
        if cat:
            m["category"] = cat
        if tags is not None:
            m["tags"] = tags
        m["ai_status"] = "generated"
        m.pop("ai_error", None)
        payloads.append(publisher.build_payload(m, channel=ch))

    store.upsert_messages(ch, members)
    synced = False
    sync_err = ""
    pub = current_pub_cfg()
    if publisher.publish_enabled(pub):
        try:
            publisher.post_metadata_batch(payloads, pub, chunk_size=30)
            synced = True
        except Exception as e:
            sync_err = str(e)[:150]
    _log("product-edit", f"@{ch}/{folder} -> '{title[:40]}' (synced={synced})", "ok" if synced else "warn")
    return jsonify({"ok": True, "updated": len(members), "synced": synced, "sync_error": sync_err})


@app.route("/admin/product/ai-enrich", methods=["POST"])
def admin_product_ai_enrich():
    """تولید فوری عنوان، توضیح، دسته‌بندی و تگ فارسی برای یک محصول مشخص با AI و ارسال به سایت."""
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    ch = (data.get("channel") or _default_channel()).strip().lstrip("@")
    folder = (data.get("folder") or "").strip()
    if not folder:
        return jsonify({"ok": False, "error": "پوشه محصول مشخص نیست"}), 400
    _ai = ai_cfg()
    if not (_ai["base_url"] and _ai["api_key"] and _ai["model"]):
        return jsonify({"ok": False, "error": "تنظیمات هوش مصنوعی کامل نیست"}), 400

    msgs = store.get_messages(ch, 10**9)
    members = [m for m in msgs if (m.get("product_folder") or "").strip() == folder]
    if not members:
        return jsonify({"ok": False, "error": "محصول یافت نشد"}), 404

    cap = next((m for m in members if (m.get("text") or "").strip()), None)
    file_m = next((m for m in members if products.is_file_post(m)), None)
    zip_name = (file_m.get("media_name") or "") if file_m else ""
    cap_text = (cap.get("text") or "") if cap else ""
    pub = current_pub_cfg()
    meta = None
    if _ai.get("vision"):
        cover = next((m for m in members if m.get("has_media") == "photo" and m.get("media_url")), None)
        if cover:
            try:
                img_r = requests.get(
                    cover["media_url"], timeout=30,
                    headers={"User-Agent": publisher.BROWSER_UA, "Accept": "*/*",
                             "Referer": pub.get("media_base_url") or "https://stlkala.com/"})
                img_r.raise_for_status()
                ctype = (img_r.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
                meta = products.ai_vision_describe(
                    img_r.content, ctype, _ai["base_url"], _ai["api_key"], _ai["model"],
                    caption=cap_text, filename=zip_name or folder, include_folder=False)
            except Exception as ve:
                _log("product-ai", f"{folder} vision fallback: {str(ve)[:100]}", "warn")
    if not meta:
        try:
            meta = products._call_ai(
                products.build_retail_product_prompt(
                    caption=cap_text,
                    filename=zip_name or folder,
                    include_folder=False,
                ),
                _ai["base_url"], _ai["api_key"], _ai["model"])
        except Exception as e:
            _log("product-ai", f"{folder} failed: {str(e)[:120]}", "err")
            return jsonify({"ok": False, "error": str(e)[:200]}), 500

    payloads = []
    for m in members:
        if meta.get("title"):
            m["title"] = str(meta["title"])[:200]
        if meta.get("description"):
            m["description"] = str(meta["description"])[:2500]
        if meta.get("category"):
            m["category"] = str(meta["category"])[:80]
        if isinstance(meta.get("tags"), list) and meta["tags"]:
            m["tags"] = [str(x)[:50] for x in meta["tags"][:12]]
        m["ai_status"] = "generated"
        m.pop("ai_error", None)
        payloads.append(publisher.build_payload(m, channel=ch))

    store.upsert_messages(ch, members)
    pub = current_pub_cfg()
    if publisher.publish_enabled(pub):
        publisher.post_metadata_batch(payloads, pub, chunk_size=30)
    _log("product-ai", f"@{ch}/{folder} -> {meta.get('title', '')[:45]}", "ok")
    return jsonify({"ok": True, "meta": meta})


@app.route("/admin/ai-rewrite", methods=["POST"])
def admin_ai_rewrite():
    """بازنویسی گروهی عنوان و توضیحات فروشگاهی محصولات با AI (با امکان توقف/لغو و همگام‌سازی فوری با سایت)."""
    r = require_admin()
    if r:
        return r
    channel = (request.form.get("channel") or _default_channel()).strip().lstrip("@")
    force = (request.form.get("force") or "").strip().lower() in ("1", "true", "all")
    raw_limit = int(request.form.get("limit", 0) or 0)
    limit = 10**9 if raw_limit <= 0 else min(raw_limit, 2000)

    _ai = ai_cfg()
    if not (_ai["base_url"] and _ai["api_key"] and _ai["model"]):
        flash("❌ ابتدا در تب «هوش مصنوعی» کلید API معتبر ذخیره کنید.")
        return redirect(url_for("admin"))

    jid = _job_try_start(channel + " (ai-rewrite)", detail=f"تولید محتوای فروشگاهی @{channel}")
    if not jid:
        return redirect(url_for("admin", result="fetch_err=یک کار در حال اجراست؛ می‌توانید آن را متوقف کنید یا کمی صبر کنید."))

    def job():
        pub_cfg = current_pub_cfg()
        can_pub = publisher.publish_enabled(pub_cfg)
        all_msgs = store.get_messages(channel, 10**9)
        by_folder = {}
        for m in all_msgs:
            pf = (m.get("product_folder") or "").strip()
            if pf and m.get("media_url"):
                by_folder.setdefault(pf, []).append(m)

        targets = []
        for pf, members in by_folder.items():
            already_ai = any(m.get("ai_status") == "generated" for m in members)
            if already_ai and not force:
                continue
            targets.append((pf, members))
            if len(targets) >= limit:
                break

        done_cnt = fail_cnt = 0
        cancelled = False
        auth_err = ""

        for idx, (pf, members) in enumerate(targets, 1):
            if _job_cancelled(jid):
                cancelled = True
                break
            _job_progress(idx - 1, len(targets), f"AI: {pf[:45]}", jid=jid)
            cap = next((m for m in members if (m.get("text") or "").strip()), None)
            file_m = next((m for m in members if products.is_file_post(m)), None)
            zip_name = (file_m.get("media_name") or "") if file_m else ""
            cap_text = (cap.get("text") or "") if cap else ""
            try:
                meta = None
                if _ai.get("vision"):
                    cover = next((m for m in members if m.get("has_media") == "photo" and m.get("media_url")), None)
                    if cover:
                        try:
                            img_r = requests.get(
                                cover["media_url"], timeout=30,
                                headers={"User-Agent": publisher.BROWSER_UA, "Accept": "*/*",
                                         "Referer": pub_cfg.get("media_base_url") or "https://stlkala.com/"})
                            img_r.raise_for_status()
                            ctype = (img_r.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
                            meta = products.ai_vision_describe(
                                img_r.content, ctype, _ai["base_url"], _ai["api_key"], _ai["model"],
                                caption=cap_text, filename=zip_name or pf, include_folder=False)
                        except Exception:
                            meta = None
                if not meta:
                    meta = products._call_ai(
                        products.build_retail_product_prompt(
                            caption=cap_text,
                            filename=zip_name or pf,
                            include_folder=False,
                        ),
                        _ai["base_url"], _ai["api_key"], _ai["model"],
                    )
                payloads = []
                for m in members:
                    if meta.get("title"):
                        m["title"] = str(meta["title"])[:200]
                    if meta.get("description"):
                        m["description"] = str(meta["description"])[:2500]
                    if meta.get("category"):
                        m["category"] = str(meta["category"])[:80]
                    if isinstance(meta.get("tags"), list) and meta["tags"]:
                        m["tags"] = [str(x)[:50] for x in meta["tags"][:12]]
                    m["ai_status"] = "generated"
                    m.pop("ai_error", None)
                    payloads.append(publisher.build_payload(m, channel=channel))
                store.upsert_messages(channel, members)
                if can_pub:
                    publisher.post_metadata_batch(payloads, pub_cfg, chunk_size=30)
                done_cnt += 1
                _log("ai-rewrite", f"@{channel}/{pf} -> {str(meta.get('title', ''))[:45]}", "ok")
                _job_progress(idx, len(targets), f"✓ {str(meta.get('title', pf))[:45]}", jid=jid)
            except Exception as e:
                fail_cnt += 1
                es = str(e)
                _log("ai-rewrite", f"@{channel}/{pf} err: {es[:120]}", "err")
                if "401" in es or "403" in es:
                    auth_err = "کلید API هوش مصنوعی نامعتبر است (401/403)."
                    break

        if auth_err:
            _job_finish(jid, channel, {"ok": False, "error": auth_err, "ai_generated": done_cnt})
            return
        if cancelled:
            _log("ai-rewrite", f"@{channel}: متوقف شد ({done_cnt}/{len(targets)})", "warn")
            _job_finish(jid, channel, {
                "ok": False, "cancelled": True, "ai_generated": done_cnt,
                "error": f"تولید محتوای AI متوقف شد ({done_cnt} از {len(targets)} محصول پیش از توقف بروزرسانی شد).",
            })
            return
        _job_finish(jid, channel, {
            "ok": fail_cnt == 0 or done_cnt > 0,
            "new": len(targets), "published": done_cnt, "ai_generated": done_cnt,
            "failed": fail_cnt,
        })

    threading.Thread(target=job, daemon=True).start()
    flash(f"تولید محتوای فروشگاهی با AI برای @{channel} شروع شد؛ پیشرفت را از «وضعیت کار پس‌زمینه» ببینید.")
    return redirect(url_for("admin"))


@app.route("/admin/toggle-live", methods=["POST"])
def admin_toggle_live():
    """روشن/خاموش کردن سریع دریافت خودکار از نوار بالای پنل."""
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    s = store.get_settings()
    new_val = not bool(s.get("live_listen", True))
    store.save_settings({"live_listen": new_val})
    _sync_state_async("toggle_live")
    _log("worker", f"live_listen -> {'ON' if new_val else 'OFF'}", "info")
    return jsonify({"ok": True, "live_listen": new_val})


@app.route("/admin/migrate-media", methods=["POST"])
def admin_migrate_media():
    """مهاجرت رسانه‌های ذخیره‌شده روی ولوم Railway به هاست cPanel با ساختار per-post:
    <channel>/post-<id>/ یا <channel>/album-<group>/.
    برای هر پیامِ دارای media_path محلی: FTP آپلود → پاک‌سازی محلی →
    به‌روزرسانی media_path/media_url در store و ارسال متادیتای نو به receiver."""
    r = require_admin()
    if r:
        return r
    channel = request.form.get("channel", "").strip().lstrip("@")
    limit = min(int(request.form.get("limit", 500) or 500), 2000)
    jid = _job_try_start(channel + " (migrate-media)", detail=f"مهاجرت رسانه‌های @{channel}")
    if not jid:
        return redirect(url_for("admin", result="fetch_err=یک کار در حال اجراست؛ می‌توانید آن را متوقف کنید یا کمی صبر کنید."))

    def job():
        pub_cfg = current_pub_cfg()
        if not (publisher.publish_enabled(pub_cfg) and pub_cfg["ftp_host"]):
            _job_finish(jid, channel, {"ok": False, "error": "FTP/endpoint ست نشده است."})
            return
        msgs = store.get_messages(channel, limit)
        uploaded, skipped, fail = 0, 0, 0
        cancelled = False
        for idx, m in enumerate(msgs, 1):
            if _job_cancelled(jid):
                cancelled = True
                break
            _job_progress(idx - 1, len(msgs), f"رسانه #{m.get('id')}", jid=jid)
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
        if cancelled:
            _job_finish(jid, channel, {
                "ok": False, "cancelled": True, "uploaded": uploaded,
                "skipped": skipped, "failed": fail,
                "error": f"مهاجرت رسانه متوقف شد ({uploaded} فایل پیش از توقف منتقل شد).",
            })
            return
        _job_finish(jid, channel, {"ok": True, "uploaded": uploaded, "skipped": skipped, "failed": fail})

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
    _sync_state_async("admin_relay")
    flash("مسیر اتصال ذخیره و اعمال شد ✓ — دوباره تست اتصال را بگیرید.")
    return redirect(url_for("admin"))


# ---------- انتقال ۱-کلیک سرور Railway (بکاپ/بازیابی ابری و فایل) ----------
@app.route("/admin/cloud-backup", methods=["POST"])
def admin_cloud_backup():
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    try:
        res = sync_state_to_cloud(reason="manual")
        return jsonify(res)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)[:250]}), 500


@app.route("/admin/cloud-restore", methods=["POST"])
def admin_cloud_restore():
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    res = auto_hydrate_from_cloud(force=True)
    return jsonify(res), (200 if res.get("ok") else 500)


@app.route("/admin/migration-bundle")
def admin_migration_bundle():
    """خروجی آماده برای انتقال ۱-کلیک به سرور Railway جدید:
    متغیر تک‌خطی BOOTSTRAP_CONFIG + متن کامل Raw Editor + وضعیت بکاپ روی سایت."""
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    pub = current_pub_cfg()
    boot = publisher.bootstrap_string(pub)
    renv = _collect_runtime_env()
    # ساخت بلوک آماده برای Render / Raw Editor
    minimal_lines = []
    if boot:
        minimal_lines.append(f"BOOTSTRAP_CONFIG={boot}")
    minimal_lines.append(f"SECRET_KEY={SECRET_KEY}")
    minimal_lines.append("DATA_DIR=/tmp/tg-data")
    minimal_lines.append("AUTO_HYDRATE=1")
    minimal_lines.append("WORKER_ENABLED=1")

    full_lines = []
    if pub.get("endpoint_url"):
        full_lines.append(f"PUBLISH_ENDPOINT_URL={pub['endpoint_url']}")
    if pub.get("secret"):
        full_lines.append(f"PUBLISH_SECRET={pub['secret']}")
    if boot:
        full_lines.append(f"BOOTSTRAP_CONFIG={boot}")
    full_lines.append(f"SECRET_KEY={SECRET_KEY}")
    full_lines.append("DATA_DIR=/tmp/tg-data")
    full_lines.append("AUTO_HYDRATE=1")
    full_lines.append("WORKER_ENABLED=1")
    full_lines.append("WORKER_BATCH_LIMIT=10")
    full_lines.append("PYTHON_VERSION=3.11.11")
    for k in ("ADMIN_PASSWORD", "FTP_HOST", "FTP_PORT", "FTP_USER", "FTP_PASS",
              "FTP_SECURE", "FTP_REMOTE_DIR", "MEDIA_PUBLIC_BASE_URL",
              "MAX_MEDIA_MB", "VISION_ENABLED", "AI_API_BASE_URL", "AI_API_KEY", "AI_MODEL"):
        if renv.get(k):
            full_lines.append(f"{k}={renv[k]}")

    cloud_info = {"checked": False}
    if publisher.publish_enabled(pub):
        try:
            st = publisher.load_cloud_state(pub)
            cloud_info = {
                "checked": True,
                "found": bool(st.get("found")),
                "updated_at": st.get("updated_at"),
                "db_messages": st.get("db_messages"),
            }
        except Exception as e:
            cloud_info = {"checked": True, "error": str(e)[:150]}

    return jsonify({
        "ok": True,
        "bootstrap_config": boot,
        "minimal_env": "\n".join(minimal_lines),
        "full_env": "\n".join(full_lines),
        "worker_paused": is_locally_paused(),
        "cloud": cloud_info,
    })


@app.route("/admin/render-migrate", methods=["POST"])
def admin_render_migrate():
    """انتقال خودکار ۱-کلیک به یک اکانت جدید Render.com از طریق Render REST API بدون از دست رفتن هیچ داده‌ای."""
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401

    import re
    import requests as req_lib

    body = request.get_json(silent=True) or {}
    api_key = str(body.get("render_api_key") or "").strip()
    if not api_key:
        return jsonify({"ok": False, "error": "لطفاً API Key اکانت جدید Render را وارد کنید."}), 400

    raw_name = str(body.get("service_name") or "").strip().lower()
    service_name = re.sub(r"[^a-z0-9-]+", "-", raw_name).strip("-")
    if not service_name:
        service_name = f"tg-reader-{time.strftime('%m%d-%H%M')}"
    region = str(body.get("region") or "oregon").strip().lower()
    if region not in ("oregon", "ohio", "virginia", "frankfurt", "singapore"):
        region = "oregon"
    pause_current = bool(body.get("pause_current", True))

    # ۱) بکاپ کامل وضعیت فعلی روی دیتابیس ابری سایت (تنظیمات، سشن، کانال‌ها، AI، FTP، لیست سیاه)
    backup_res = {"ok": False, "skipped": True}
    pub = current_pub_cfg()
    if publisher.publish_enabled(pub):
        try:
            backup_res = sync_state_to_cloud(reason="render_migrate")
        except Exception as e:
            return jsonify({"ok": False, "error": f"خطا در بکاپ ابری پیش از انتقال: {str(e)[:180]}"}), 500

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    # ۲) دریافت ownerId اکانت جدید از Render API
    try:
        ow_resp = req_lib.get("https://api.render.com/v1/owners?limit=10", headers=headers, timeout=20)
        if ow_resp.status_code in (401, 403):
            return jsonify({"ok": False, "error": "API Key نامعتبر یا منقضی است. لطفاً کلید جدید از Render بسازید."}), 400
        if ow_resp.status_code >= 400:
            return jsonify({"ok": False, "error": f"خطای Render API ({ow_resp.status_code}): {ow_resp.text[:200]}"}), 400
        owners_raw = ow_resp.json() or []
        owner_id = ""
        if isinstance(owners_raw, list) and owners_raw:
            first = owners_raw[0]
            owner_obj = first.get("owner") if isinstance(first, dict) and "owner" in first else first
            if isinstance(owner_obj, dict):
                owner_id = str(owner_obj.get("id") or "")
        if not owner_id:
            return jsonify({"ok": False, "error": "Workspace / Owner در اکانت Render جدید یافت نشد."}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": f"خطا در اتصال به Render API: {str(e)[:180]}"}), 500

    # ۳) ساخت لیست کامل متغیرهای محیطی برای سرور جدید
    boot = publisher.bootstrap_string(pub)
    renv = _collect_runtime_env()
    env_map = {
        "PYTHON_VERSION": "3.11.11",
        "DATA_DIR": "/tmp/tg-data",
        "WORKER_ENABLED": "1",
        "WORKER_BATCH_LIMIT": "10",
        "AUTO_HYDRATE": "1",
        "SECRET_KEY": SECRET_KEY,
    }
    if boot:
        env_map["BOOTSTRAP_CONFIG"] = boot
    if pub.get("endpoint_url"):
        env_map["PUBLISH_ENDPOINT_URL"] = pub["endpoint_url"]
    if pub.get("secret"):
        env_map["PUBLISH_SECRET"] = pub["secret"]
    for k in PORTABLE_ENV_KEYS:
        if renv.get(k):
            env_map[k] = str(renv[k])

    env_vars_payload = [{"key": k, "value": v} for k, v in env_map.items() if v != ""]

    payload = {
        "type": "web_service",
        "name": service_name,
        "ownerId": owner_id,
        "repo": "https://github.com/infostlkala/tg-reader-smart-archive",
        "branch": "master",
        "autoDeploy": "yes",
        "serviceDetails": {
            "env": "python",
            "plan": "free",
            "region": region,
            "envSpecificDetails": {
                "buildCommand": "pip install -r requirements.txt",
                "startCommand": "gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 2 --timeout 120",
            },
            "healthCheckPath": "/health",
        },
        "envVars": env_vars_payload,
    }

    # ۴) ساخت سرویس جدید در اکانت جدید Render
    try:
        cr_resp = req_lib.post("https://api.render.com/v1/services", headers=headers, json=payload, timeout=30)
        if cr_resp.status_code == 409:
            # نام سرویس تکراری بود؛ پسوند تصادفی اضافه و دوباره تلاش کن
            payload["name"] = f"{service_name}-{int(time.time()) % 10000}"
            cr_resp = req_lib.post("https://api.render.com/v1/services", headers=headers, json=payload, timeout=30)
        if cr_resp.status_code >= 400:
            return jsonify({"ok": False, "error": f"خطا در ساخت سرویس Render ({cr_resp.status_code}): {cr_resp.text[:250]}"}), 400

        cr_data = cr_resp.json() or {}
        svc = cr_data.get("service") if isinstance(cr_data, dict) and "service" in cr_data else cr_data
        svc_id = str((svc or {}).get("id") or "")
        svc_name = str((svc or {}).get("name") or payload["name"])
        svc_url = str(((svc or {}).get("serviceDetails") or {}).get("url") or f"https://{svc_name}.onrender.com")
        dash_url = str((svc or {}).get("dashboardUrl") or (f"https://dashboard.render.com/web/{svc_id}" if svc_id else "https://dashboard.render.com"))

        if pause_current:
            set_locally_paused(True)

        return jsonify({
            "ok": True,
            "service_id": svc_id,
            "service_name": svc_name,
            "url": svc_url,
            "dashboard_url": dash_url,
            "backup": backup_res,
            "worker_paused": is_locally_paused(),
        })
    except Exception as e:
        return jsonify({"ok": False, "error": f"خطا در ساخت سرویس Render: {str(e)[:180]}"}), 500


@app.route("/admin/pause-local", methods=["POST"])
def admin_pause_local():
    """توقف/ادامه موقت ورکر فقط روی همین سرور (بدون تغییر live_listen در بکاپ ابری)."""
    r = require_admin()
    if r:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    if request.is_json and "paused" in request.json:
        target = bool(request.json["paused"])
    else:
        target = not is_locally_paused()
    set_locally_paused(target)
    return jsonify({"ok": True, "worker_paused": target})


@app.route("/admin/export-backup")
def admin_export_backup():
    """دانلود فایل JSON بکاپ کامل تنظیمات، سشن تلگرام و متغیرها."""
    r = require_admin()
    if r:
        return r
    from flask import Response
    data = json.dumps(build_cloud_state(), ensure_ascii=False, indent=2)
    fname = f"tg-archive-backup-{time.strftime('%Y%m%d-%H%M')}.json"
    return Response(
        data,
        mimetype="application/json; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


@app.route("/admin/import-backup", methods=["POST"])
def admin_import_backup():
    """بازیابی تنظیمات و سشن از فایل JSON بکاپ."""
    r = require_admin()
    if r:
        return r
    f = request.files.get("backup_file")
    if not f:
        flash("فایلی انتخاب نشده است.")
        return redirect(url_for("admin"))
    try:
        parsed = json.loads(f.read().decode("utf-8"))
        cs = parsed.get("settings") or {}
        renv = parsed.get("runtime_env") or {}
        merged = dict(cs)
        if renv:
            merged["runtime_env"] = renv
        store.save_settings(merged)
        if isinstance(parsed.get("deleted_folders"), list):
            store.restore_deleted_folders(parsed["deleted_folders"])
        apply_network_settings()
        _sync_state_async("import_backup")
        flash("بکاپ با موفقیت بازیابی شد ✓")
    except Exception as e:
        flash(f"خطا در خواندن فایل بکاپ: {e}")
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
        _sync_state_async("tg_signin")
        session.pop("tg_tmp", None)
        flash(f"ورود موفق ({res.get('name', '').strip()}) و ذخیره سشن ✓")
    else:
        flash(f"خطا: {res['error']}")
    return redirect(url_for("admin"))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port)
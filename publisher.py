"""انتشار پیام‌ها به هاست cPanel: آپلود FTP رسانه + POST متادیتا به endpoint PHP.

متغیرهای محیطی:
  PUBLISH_ENDPOINT_URL  مثل https://example.com/tg-receiver.php
  PUBLISH_SECRET        رمز مشترک؛ در receiver.php هم باید همان باشد
  FTP_HOST / FTP_PORT   هاست و پورت FTP (پیش‌فرض 21)
  FTP_USER / FTP_PASS   اطلاعات ورود FTP
  FTP_SECURE            1 = FTPS (ضریب امنیت؛ اگر هاست پشتیبانی کند)
  FTP_REMOTE_DIR        پوشه مقصد روی هاست، مثل public_html/wp-content/uploads/tg
  MEDIA_PUBLIC_BASE_URL آدرس عمومی همان پوشه، مثل https://example.com/wp-content/uploads/tg
  MAX_MEDIA_MB          سقف حجم فایل برای دانلود/آپلود (پیش‌فرض 40)
اگر PUBLISH_ENDPOINT_URL و PUBLISH_SECRET ست نباشند، انتشار غیرفعال است و
رفتار مثل قبل (ذخیره محلی) باقی می‌ماند.
"""
import ftplib
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
from urllib.parse import quote

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")

PAYLOAD_KEYS = (
    "id", "channel", "date", "title", "description", "category", "tags",
    "text", "views", "forwards", "has_media", "media_group",
    "media_name", "media_path", "media_url", "media_mime", "link",
    "ai_status", "product_folder",
)


def _parse_bootstrap_env() -> tuple:
    """پشتیبانی از متغیر تک‌خطی BOOTSTRAP_CONFIG با فرمت:
    https://example.com/tg-receiver.php|<PUBLISH_SECRET>
    تا هنگام انتقال به سرور Railway جدید فقط همین یک متغیر کافی باشد."""
    raw = (os.environ.get("BOOTSTRAP_CONFIG") or "").strip()
    if "|" in raw:
        ep, sec = raw.split("|", 1)
        return ep.strip(), sec.strip()
    return "", ""


def publish_config(fallback_env: dict | None = None) -> dict:
    fb = fallback_env if isinstance(fallback_env, dict) else {}
    boot_ep, boot_sec = _parse_bootstrap_env()

    def _val(key: str, default: str = "") -> str:
        v = (os.environ.get(key) or "").strip()
        if v:
            return v
        fv = (str(fb.get(key) or "")).strip()
        return fv or default

    endpoint_url = (os.environ.get("PUBLISH_ENDPOINT_URL") or "").strip() or boot_ep or (str(fb.get("PUBLISH_ENDPOINT_URL") or "")).strip()
    secret = (os.environ.get("PUBLISH_SECRET") or "").strip() or boot_sec or (str(fb.get("PUBLISH_SECRET") or "")).strip()
    return {
        "endpoint_url": endpoint_url,
        "secret": secret,
        "ftp_host": _val("FTP_HOST"),
        "ftp_port": int(_val("FTP_PORT", "21") or 21),
        "ftp_user": _val("FTP_USER"),
        "ftp_pass": _val("FTP_PASS"),
        "ftp_secure": _val("FTP_SECURE", "0") == "1",
        "ftp_remote_dir": _val("FTP_REMOTE_DIR", "public_html/tg-media").rstrip("/"),
        "media_base_url": _val("MEDIA_PUBLIC_BASE_URL").rstrip("/"),
        "max_media_mb": float(_val("MAX_MEDIA_MB", "40") or 40),
    }


def bootstrap_string(cfg: dict | None = None) -> str:
    cfg = cfg or publish_config()
    if cfg["endpoint_url"] and cfg["secret"]:
        return f"{cfg['endpoint_url']}|{cfg['secret']}"
    return ""


def save_cloud_state(state: dict, cfg: dict | None = None, key: str = "default") -> dict:
    """ذخیره بکاپ کامل وضعیت سرور (تنظیمات، سشن تلگرام، متغیرهای FTP/AI) در دیتابیس سایت."""
    cfg = cfg or publish_config()
    if not publish_enabled(cfg):
        raise RuntimeError("PUBLISH_ENDPOINT_URL/PUBLISH_SECRET ست نشده است.")
    return _post_json(cfg, {"action": "save_state", "key": key, "state": state}, timeout=35, retries=2)


def load_cloud_state(cfg: dict | None = None, key: str = "default") -> dict:
    """خواندن آخرین وضعیت ذخیره‌شده از سایت برای راه‌اندازی خودکار سرور Railway جدید."""
    cfg = cfg or publish_config()
    if not publish_enabled(cfg):
        raise RuntimeError("PUBLISH_ENDPOINT_URL/PUBLISH_SECRET ست نشده است.")
    return _post_json(cfg, {"action": "load_state", "key": key}, timeout=35, retries=2)


def fetch_cloud_messages(cfg: dict | None = None, channel: str = "", limit: int = 5000, page_size: int = 500) -> list:
    """دریافت صفحه‌بندی‌شده پیام‌های MySQL سایت (دسته‌های کوچک ۵۰۰تایی با gzip)
    تا روی شبکه‌های بین‌المللی (مثل Render به هاست ایران) سریع و بدون تایم‌اوت باشد."""
    cfg = cfg or publish_config()
    if not publish_enabled(cfg):
        raise RuntimeError("PUBLISH_ENDPOINT_URL/PUBLISH_SECRET ست نشده است.")
    all_msgs = []
    offset = 0
    step = max(50, min(1000, int(page_size)))
    while len(all_msgs) < int(limit):
        want = min(step, int(limit) - len(all_msgs))
        payload = {"action": "export_messages", "limit": want, "offset": offset}
        if channel:
            payload["channel"] = channel
        res = _post_json(cfg, payload, timeout=35, retries=2)
        batch = res.get("messages") or []
        if not batch:
            break
        all_msgs.extend(batch)
        if len(batch) < want:
            break
        offset += len(batch)
    return all_msgs


def publish_enabled(cfg: dict | None = None) -> bool:
    cfg = cfg or publish_config()
    return bool(cfg["endpoint_url"] and cfg["secret"])


def encode_media_url(base_url: str, rel_path: str) -> str:
    """ساخت URL امن با percent-encoding روی بخش‌های مسیر (فاصله و حروف غیرانگلیسی)."""
    clean_rel = str(rel_path or "").lstrip("/")
    encoded_rel = quote(clean_rel, safe="/-_.~")
    base = (base_url or "").rstrip("/")
    return f"{base}/{encoded_rel}" if base else encoded_rel


def build_payload(msg: dict, channel: str = "") -> dict:
    payload = {k: msg.get(k) for k in PAYLOAD_KEYS}
    payload["id"] = str(payload.get("id"))
    payload["channel"] = channel or msg.get("channel") or payload.get("channel") or "unknown"
    return payload


def _ftp_connect(cfg: dict):
    cls = ftplib.FTP_TLS if cfg["ftp_secure"] else ftplib.FTP
    ftp = cls()
    ftp.connect(cfg["ftp_host"], cfg["ftp_port"], timeout=60)
    ftp.login(cfg["ftp_user"], cfg["ftp_pass"])
    if cfg["ftp_secure"]:
        ftp.prot_p()  # کانال داده هم رمز شود
    try:
        ftp.voidcmd("TYPE I")
    except Exception:
        pass
    return ftp


def _ftp_close(ftp):
    if ftp is None:
        return
    try:
        ftp.quit()
    except Exception:
        try:
            ftp.close()
        except Exception:
            pass


def _ftp_ensure_dir(ftp, remote_dir: str):
    """ساخت زنجیره پوشه‌ها روی هاست (مثل mkdir -p)."""
    parts = [p for p in remote_dir.split("/") if p]
    cur = ""
    for part in parts:
        cur += "/" + part
        try:
            ftp.mkd(cur)
        except ftplib.error_perm as e:
            err = str(e)
            if "550" not in err and "521" not in err:  # 550/521 = از قبل وجود دارد
                raise


def _ftp_upload_with_conn(ftp, local_path: str, remote_dir: str, remote_name: str) -> str:
    _ftp_ensure_dir(ftp, remote_dir)
    target_dir = "/" + remote_dir.lstrip("/")
    ftp.cwd(target_dir)
    try:
        existing = ftp.size(remote_name)
    except ftplib.error_perm:
        existing = None
    if existing is not None and existing == os.path.getsize(local_path):
        return remote_name
    with open(local_path, "rb") as f:
        ftp.storbinary("STOR " + remote_name, f, blocksize=1024 * 256)
    return remote_name


def ftp_upload(local_path: str, remote_dir: str, remote_name: str, cfg: dict) -> str:
    """آپلود یک فایل؛ اگر از قبل همان نام/حجم باشد رد می‌شود. خروجی: نام فایل."""
    ftp = _ftp_connect(cfg)
    try:
        return _ftp_upload_with_conn(ftp, local_path, remote_dir, remote_name)
    finally:
        _ftp_close(ftp)


def ftp_move_files(moves: list, cfg: dict) -> dict:
    """انتقال دسته‌ای فایل‌ها روی هاست با یک اتصال FTP واحد.
    moves: لیست تاپل‌های (old_rel, new_rel) نسبت به ftp_remote_dir.
    ابتدا rename سمت سرور (فوری و بدون مصرف پهنای باند) امتحان می‌شود؛
    اگر سرور اجازه نداد، دانلود+آپلود+حذف انجام می‌شود.
    خروجی: {"ok": set(new_rel), "errors": [(old_rel, err_msg), ...]}"""
    ok_rels = set()
    errors = []
    if not moves:
        return {"ok": ok_rels, "errors": errors}
    base = (cfg.get("ftp_remote_dir") or "").strip().strip("/")
    prefix = "/" + base + "/" if base else "/"
    ensured_dirs = set()
    ftp = None
    try:
        ftp = _ftp_connect(cfg)
        for old_rel, new_rel in moves:
            old_clean = old_rel.lstrip("/")
            new_clean = new_rel.lstrip("/")
            if old_clean == new_clean:
                ok_rels.add(new_clean)
                continue
            old_ftp = prefix + old_clean
            new_ftp = prefix + new_clean
            target_dir = os.path.dirname(new_ftp).lstrip("/")
            try:
                if target_dir and target_dir not in ensured_dirs:
                    _ftp_ensure_dir(ftp, target_dir)
                    ensured_dirs.add(target_dir)
                # اگر فایل مقصد از قبل موجود است، انتقال لازم نیست
                in_new = False
                try:
                    sz = ftp.size(new_ftp)
                    if sz is not None and sz > 0:
                        in_new = True
                except Exception:
                    in_new = False
                if in_new:
                    try:
                        ftp.delete(old_ftp)
                    except Exception:
                        pass
                    ok_rels.add(new_clean)
                    continue
                # تلاش اول: rename آنی سمت سرور (RNFR/RNTO)
                try:
                    ftp.rename(old_ftp, new_ftp)
                    ok_rels.add(new_clean)
                    continue
                except Exception:
                    pass
                # تلاش دوم: دانلود به تمپ، آپلود در مقصد و حذف مبدا
                fd, tmp = tempfile.mkstemp(prefix="tg-mv-")
                os.close(fd)
                try:
                    with open(tmp, "wb") as f:
                        ftp.retrbinary("RETR " + old_ftp, f.write, blocksize=1024 * 256)
                    _ftp_upload_with_conn(ftp, tmp, target_dir, os.path.basename(new_clean))
                    try:
                        ftp.delete(old_ftp)
                    except Exception:
                        pass
                    ok_rels.add(new_clean)
                finally:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
            except Exception as me:
                errors.append((old_clean, str(me)[:150]))
                # در صورت قطع اتصال FTP، برای فایل بعدی اتصال را تازه می‌کنیم
                _ftp_close(ftp)
                try:
                    ftp = _ftp_connect(cfg)
                    ensured_dirs.clear()
                except Exception as reconn_err:
                    errors.append(("reconnect", str(reconn_err)[:150]))
                    ftp = None
                    break
    except Exception as conn_err:
        errors.append(("connect", str(conn_err)[:150]))
    finally:
        _ftp_close(ftp)
    return {"ok": ok_rels, "errors": errors}


def _parse_endpoint_response(status: int, text: str) -> dict:
    if status not in (200, 201, 204):
        raise RuntimeError(f"endpoint HTTP {status}: {text[:250]}")
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        data = {}
    if not data.get("ok"):
        raise RuntimeError("endpoint پاسخ ناموفق: " + text[:300])
    return data


def _post_with_curl(cfg: dict, body: bytes, timeout: int = 35) -> dict:
    curl = shutil.which("curl")
    if not curl:
        raise FileNotFoundError("curl not found")
    fd, tmp_path = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(body)
        cmd = [
            curl, "-sk", "--compressed", "--connect-timeout", "15", "-m", str(timeout),
            "-X", "POST", cfg["endpoint_url"],
            "-H", "X-Auth-Secret: " + cfg["secret"],
            "-H", "Content-Type: application/json; charset=utf-8",
            "-H", "User-Agent: " + BROWSER_UA,
            "--data-binary", "@" + tmp_path,
            "-w", "\n%{http_code}",
        ]
        pr = subprocess.run(cmd, capture_output=True, timeout=timeout + 15)
        out = pr.stdout.decode("utf-8", "replace")
        if not out.strip():
            stderr = pr.stderr.decode("utf-8", "replace")[:200] if pr.stderr else ""
            raise RuntimeError("curl پاسخ خالی داد" + (": " + stderr if stderr else ""))
        body_txt, _, http_code = out.strip().rpartition("\n")
        try:
            status = int(http_code.strip())
        except ValueError:
            raise RuntimeError(f"کد وضعیت نامعتبر از curl: {http_code.strip()[:40]}")
        return _parse_endpoint_response(status, body_txt)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _post_with_pycurl(cfg: dict, body: bytes, timeout: int = 35) -> dict:
    import pycurl
    buf = io.BytesIO()
    c = pycurl.Curl()
    try:
        c.setopt(c.URL, cfg["endpoint_url"])
        c.setopt(c.POST, 1)
        c.setopt(c.POSTFIELDS, body)
        c.setopt(c.HTTPHEADER, [
            "X-Auth-Secret: " + cfg["secret"],
            "Content-Type: application/json; charset=utf-8",
            "User-Agent: " + BROWSER_UA,
        ])
        c.setopt(c.WRITEDATA, buf)
        c.setopt(c.CONNECTTIMEOUT, 15)
        c.setopt(c.TIMEOUT, timeout)
        c.setopt(c.HTTP_VERSION, pycurl.CURL_HTTP_VERSION_1_1)
        c.setopt(c.SSL_VERIFYPEER, 0)
        c.setopt(c.SSL_VERIFYHOST, 0)
        c.perform()
        status = int(c.getinfo(c.RESPONSE_CODE))
    finally:
        c.close()
    text = buf.getvalue().decode("utf-8", "replace")
    return _parse_endpoint_response(status, text)


def _post_with_requests(cfg: dict, body: bytes, timeout: int = 35) -> dict:
    import requests
    r = requests.post(
        cfg["endpoint_url"],
        data=body,
        headers={
            "X-Auth-Secret": cfg["secret"],
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": BROWSER_UA,
        },
        timeout=timeout,
    )
    return _parse_endpoint_response(r.status_code, r.text)


def _post_json(cfg: dict, obj, timeout: int = 35, retries: int = 2) -> dict:
    """ارسال امن JSON با ۳ لایه (curl → pycurl → requests) و تلاش مجدد در خطاهای موقت شبکه."""
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    transports = []
    if shutil.which("curl"):
        transports.append(("curl", _post_with_curl))
    try:
        import pycurl  # noqa: F401
        transports.append(("pycurl", _post_with_pycurl))
    except ImportError:
        pass
    transports.append(("requests", _post_with_requests))

    last_err = None
    for attempt in range(max(1, retries)):
        for _name, fn in transports:
            try:
                return fn(cfg, body, timeout=timeout)
            except Exception as e:
                last_err = e
                # اگر سرور پاسخ HTTP 401/403 داد، تغییر کلاینت یا تلاش مجدد فایده‌ای ندارد
                msg = str(e)
                if "HTTP 401" in msg or "HTTP 403" in msg:
                    raise
        if attempt + 1 < retries:
            time.sleep(1.5 * (attempt + 1))
    raise last_err or RuntimeError("ارسال متادیتا ناموفق بود")


def post_metadata(payload: dict, cfg: dict) -> dict:
    """POST متادیتای یک پیام به receiver.php روی cPanel."""
    return _post_json(cfg, payload, timeout=35, retries=2)


def post_metadata_batch(payloads: list, cfg: dict, chunk_size: int = 30) -> dict:
    """ارسال گروهی متادیتا در بسته‌های کوچک با fallback خودکار به ارسال تکی در صورت خطای بسته."""
    if not payloads:
        return {"ok": True, "stored": 0}
    total_stored = 0
    errors = []
    for i in range(0, len(payloads), max(1, chunk_size)):
        chunk = payloads[i:i + chunk_size]
        try:
            res = _post_json(cfg, chunk, timeout=60, retries=2)
            total_stored += int(res.get("stored") or len(chunk))
        except Exception as batch_err:
            # اگر بسته رد شد (مثلاً محدودیت حجم/تایم‌اوت WAF)، تک‌تک امتحان می‌کنیم
            if len(chunk) == 1:
                errors.append(f"#{chunk[0].get('id')}: {str(batch_err)[:120]}")
                continue
            for item in chunk:
                try:
                    post_metadata(item, cfg)
                    total_stored += 1
                except Exception as item_err:
                    errors.append(f"#{item.get('id')}: {str(item_err)[:120]}")
    if errors:
        raise RuntimeError(f"stored={total_stored}, failed={len(errors)}: " + "; ".join(errors[:3]))
    return {"ok": True, "stored": total_stored}


def media_subdir(msg: dict) -> str:
    """پوشه مقصد رسانه روی هاست؛ اگر product_folder مشخص باشد همان استفاده می‌شود،
    وگرنه ساختار مرتب per-post: <channel>/album-<grouped_id>/ یا <channel>/post-<id>/."""
    channel = str(msg.get("channel") or "media")
    folder = (msg.get("product_folder") or "").strip().strip("/")
    if folder:
        return f"{channel}/{folder}"
    group = msg.get("media_group")
    if group:
        return f"{channel}/album-{group}"
    return f"{channel}/post-{msg.get('id', 'x')}"


def publish_message(msg: dict, cfg: dict | None = None, media_root: str = "",
                    channel: str = "") -> dict:
    """یک پیام را منتشر می‌کند: FTP رسانه (در صورت وجود) + POST متادیتا.
    پیام را درجا ویرایش می‌کند: media_path به مسیر روی هاست و media_url به آدرس عمومی تبدیل می‌شود.
    خروجی: {"ok": bool, "ftp": ..., "post": ...} — فقط برای لاگ."""
    cfg = cfg or publish_config()
    if channel:
        msg["channel"] = channel
    result = {"ok": False, "ftp": "-", "post": "-"}

    # ۱) رسانه: دانلود قبلاً در media_root انجام شده؛ حالا FTP و پاک‌سازی تمپ
    local_media = None
    if msg.get("media_path") and media_root:
        local_media = os.path.join(media_root, msg["media_path"].replace("/", os.sep))

    if local_media and os.path.isfile(local_media):
        if cfg["ftp_host"] and cfg["ftp_user"]:
            try:
                remote_name = os.path.basename(msg["media_path"])
                subdir = media_subdir(msg)
                base = cfg["ftp_remote_dir"]
                ftp_upload(local_media, base + "/" + subdir if base else subdir,
                           remote_name, cfg)
                rel = subdir + "/" + remote_name
                msg["media_path"] = rel
                if cfg["media_base_url"]:
                    msg["media_url"] = encode_media_url(cfg["media_base_url"], rel)
                result["ftp"] = "ok"
            except Exception as e:
                result["ftp"] = "error: " + str(e)[:200]
        else:
            result["ftp"] = "skipped (FTP تنظیم نشده)"
        # تمپ را در هر حالت پاک کن — دیسک Railway نباید پر شود
        try:
            os.remove(local_media)
        except OSError:
            pass
    elif msg.get("media_skipped"):
        result["ftp"] = "skipped (" + msg["media_skipped"] + ")"

    # ۲) متادیتا به endpoint
    if publish_enabled(cfg):
        payload = build_payload(msg, channel=channel)
        post_metadata(payload, cfg)
        result["post"] = "ok"
    else:
        result["post"] = "skipped (endpoint تنظیم نشده)"

    result["ok"] = result["post"] == "ok"
    return result

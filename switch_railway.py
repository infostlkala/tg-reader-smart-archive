#!/usr/bin/env python3
"""انتقال ۱-کلیک به سرور/اکانت جدید Railway.

کارهایی که به‌صورت خودکار انجام می‌دهد:
  ۱) ذخیره بکاپ کامل سرور فعلی (تنظیمات، سشن تلگرام، FTP، AI و رمز ادمین) روی دیتابیس stlkala.com
  ۲) متوقف کردن ورکر سرور قدیم (برای جلوگیری از اجرای هم‌زمان دو ورکر)
  ۳) خروج از اکانت قدیم Railway و ورود به اکانت جدید (مرورگر باز می‌شود)
  ۴) ساخت پروژه جدید + سرویس web + تنظیم متغیر تک‌خطی BOOTSTRAP_CONFIG + SECRET_KEY
  ۵) دیپلوی کد، ساخت دامنه عمومی و صبر تا وضعیت SUCCESS
  ۶) بررسی /health روی سرور جدید و تأیید بازیابی خودکار سشن تلگرام و تمام پیام‌ها!
"""
import http.cookiejar
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PROJECT_NAME = "tg-reader-smart-archive"


def _railway_cmd() -> list:
    if shutil.which("railway"):
        return ["railway"]
    npx = shutil.which("npx.cmd") or shutil.which("npx")
    if npx:
        return [npx, "-y", "@railway/cli"]
    raise RuntimeError("نه railway CLI و نه npx نصب است. لطفاً Node.js یا @railway/cli نصب کنید.")


def run_rw(args: list, check: bool = True, capture: bool = True, cwd: str = REPO_DIR) -> str:
    cmd = _railway_cmd() + args
    env = dict(os.environ)
    env["RAILWAY_CALLER"] = "skill:use-railway@1.7.0"
    env.setdefault("RAILWAY_AGENT_SESSION", f"switch-railway-{int(time.time())}")
    if capture:
        pr = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if check and pr.returncode != 0:
            raise RuntimeError(f"دستور ناموفق ({' '.join(args)}):\n{pr.stderr or pr.stdout}")
        return (pr.stdout or "").strip()
    pr = subprocess.run(cmd, cwd=cwd, env=env)
    if check and pr.returncode != 0:
        raise RuntimeError(f"دستور ناموفق ({' '.join(args)})")
    return ""


def _find_current_project() -> dict | None:
    try:
        out = run_rw(["project", "list", "--json"], check=True)
        projects = json.loads(out)
        for p in projects:
            if DEFAULT_PROJECT_NAME in (p.get("name") or "").lower():
                env_edges = (p.get("environments") or {}).get("edges") or []
                svc_edges = (p.get("services") or {}).get("edges") or []
                if env_edges and svc_edges:
                    return {
                        "project_id": p["id"],
                        "environment_id": env_edges[0]["node"]["id"],
                        "service_id": svc_edges[0]["node"]["id"],
                    }
    except Exception:
        return None
    return None


def _backup_and_pause_old_server() -> dict:
    """بکاپ‌گیری از سرور قدیم روی stlkala.com و استخراج BOOTSTRAP_CONFIG + SECRET_KEY."""
    print("\n[1/6] بررسی سرور Railway فعلی و ذخیره بکاپ روی سایت...")
    bootstrap = (os.environ.get("BOOTSTRAP_CONFIG") or "").strip()
    secret_key = (os.environ.get("SECRET_KEY") or "").strip()

    old = _find_current_project()
    if old:
        p, e, s = old["project_id"], old["environment_id"], old["service_id"]
        vars_raw = run_rw(["variable", "list", "--project", p, "--environment", e, "--service", s, "--json"])
        v = json.loads(vars_raw)
        if not bootstrap:
            ep = (v.get("PUBLISH_ENDPOINT_URL") or "").strip()
            sec = (v.get("PUBLISH_SECRET") or "").strip()
            if v.get("BOOTSTRAP_CONFIG"):
                bootstrap = v["BOOTSTRAP_CONFIG"].strip()
            elif ep and sec:
                bootstrap = f"{ep}|{sec}"
        if not secret_key:
            secret_key = (v.get("SECRET_KEY") or "").strip()

        # یافتن دامنه سرور قدیم برای تریگر کردن cloud-backup و pause-local
        old_domain = (v.get("RAILWAY_PUBLIC_DOMAIN") or "").strip()
        admin_pw = (v.get("ADMIN_PASSWORD") or "").strip()
        if old_domain and admin_pw:
            base = f"https://{old_domain}"
            try:
                cj = http.cookiejar.CookieJar()
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
                opener.open(base + "/admin/login",
                            data=urllib.parse.urlencode({"password": admin_pw}).encode(),
                            timeout=15)
                req_b = urllib.request.Request(base + "/admin/cloud-backup", data=b"{}", method="POST")
                with opener.open(req_b, timeout=30) as r:
                    bres = json.loads(r.read().decode("utf-8"))
                print(f"  ✓ بکاپ کامل سرور قدیم روی stlkala.com ذخیره شد ({bres.get('bytes', 0)} بایت).")

                req_p = urllib.request.Request(
                    base + "/admin/pause-local",
                    data=json.dumps({"paused": True}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                opener.open(req_p, timeout=15)
                print("  ✓ ورکر سرور قدیم متوقف شد (جلوگیری از تداخل).")
            except Exception as exc:
                print(f"  ! هشدار: دسترسی به پنل سرور قدیم ممکن نبود ({exc}) — ادامه می‌دهیم...")
        # خاموش کردن WORKER_ENABLED روی سرور قدیم برای اطمینان قطعی
        try:
            run_rw(["variable", "set", "WORKER_ENABLED=0", "--project", p, "--environment", e, "--service", s, "--skip-deploys"], check=False)
        except Exception:
            pass
    else:
        print("  ! پروژه فعلی روی اکانت Railway کنونی پیدا نشد (احتمالاً قبلاً خارج شده‌اید).")

    if not bootstrap:
        print("\nمتغیر BOOTSTRAP_CONFIG به‌صورت خودکار پیدا نشد.")
        bootstrap = input("مقدار BOOTSTRAP_CONFIG (از پنل ادمین → تب انتقال سرور) را پیست کنید: ").strip()
    if "|" not in bootstrap:
        raise RuntimeError("فرمت BOOTSTRAP_CONFIG نامعتبر است (باید به شکل URL|SECRET باشد).")
    if not secret_key:
        secret_key = secrets.token_urlsafe(32)
    return {"bootstrap": bootstrap, "secret_key": secret_key}


def _switch_account():
    print("\n[2/6] خروج از اکانت قدیم و ورود به اکانت جدید Railway...")
    print("  مرورگر باز می‌شود؛ لطفاً با اکانت جدید Railway وارد شوید (یا ثبت‌نام کنید).")
    run_rw(["logout"], check=False, capture=False)
    run_rw(["login"], check=True, capture=False)
    who = json.loads(run_rw(["whoami", "--json"]))
    print(f"  ✓ متصل به اکانت جدید: {who.get('name') or who.get('email')} ({who.get('email')})")
    return who


def _create_and_deploy(bundle: dict) -> dict:
    print("\n[3/6] ساخت پروژه و سرویس جدید روی اکانت جدید Railway...")
    init_out = run_rw(["init", "--name", DEFAULT_PROJECT_NAME, "--json"])
    init_data = json.loads(init_out)
    project_id = init_data.get("id") or init_data.get("projectId")
    if not project_id:
        # fallback: خواندن از project list
        pl = json.loads(run_rw(["project", "list", "--json"]))
        project_id = pl[0]["id"]

    # پیدا کردن environmentId (معمولاً production)
    pl = json.loads(run_rw(["project", "list", "--json"]))
    proj = next(p for p in pl if p["id"] == project_id)
    env_id = proj["environments"]["edges"][0]["node"]["id"]

    svc_out = run_rw(["add", "--service", "web", "--project", project_id, "--environment", env_id, "--json"])
    svc_data = json.loads(svc_out)
    service_id = svc_data.get("id") or svc_data.get("serviceId")
    if not service_id:
        pl2 = json.loads(run_rw(["project", "list", "--json"]))
        proj2 = next(p for p in pl2 if p["id"] == project_id)
        service_id = proj2["services"]["edges"][0]["node"]["id"]

    print(f"  ✓ پروژه ساخته شد: {project_id} | سرویس web: {service_id}")

    print("\n[4/6] تنظیم متغیرهای حداقلی (فقط BOOTSTRAP_CONFIG + SECRET_KEY + DATA_DIR)...")
    run_rw([
        "variable", "set",
        f"BOOTSTRAP_CONFIG={bundle['bootstrap']}",
        f"SECRET_KEY={bundle['secret_key']}",
        "DATA_DIR=/tmp/tg-data",
        "WORKER_ENABLED=1",
        "--project", project_id,
        "--environment", env_id,
        "--service", service_id,
        "--skip-deploys",
    ])
    print("  ✓ متغیرها تنظیم شدند.")

    print("\n[5/6] دیپلوی کد و ساخت دامنه عمومی...")
    run_rw([
        "up", "--detach",
        "--project", project_id,
        "--environment", env_id,
        "--service", service_id,
        "-m", "1-click Railway server migration",
    ], capture=False)

    # ساخت دامنه عمومی روی سرویس جدید
    dom_out = run_rw([
        "domain", "--project", project_id, "--environment", env_id, "--service", service_id, "--json"
    ], check=False)
    domain = ""
    try:
        dj = json.loads(dom_out)
        domain = dj.get("domain") or ""
    except Exception:
        pass
    if not domain:
        try:
            dl = json.loads(run_rw(["domain", "list", "--project", project_id, "--environment", env_id, "--service", service_id, "--json"]))
            doms = dl.get("domains") or []
            if doms:
                domain = doms[0].get("domain") or ""
        except Exception:
            pass

    # صبر تا رسیدن دیپلوی به SUCCESS
    print("  ⏳ در انتظار تکمیل بیلد و راه‌اندازی سرور جدید...")
    for _ in range(45):
        deps = json.loads(run_rw(["deployment", "list", "--project", project_id, "--environment", env_id, "--service", service_id, "--limit", "1", "--json"]))
        if deps:
            st = deps[0].get("status")
            print(f"     وضعیت دیپلوی: {st}")
            if st == "SUCCESS":
                break
            if st in ("FAILED", "CRASHED"):
                raise RuntimeError(f"دیپلوی ناموفق شد (وضعیت: {st}). لاگ‌ها را بررسی کنید.")
        time.sleep(6)

    return {"project_id": project_id, "environment_id": env_id, "service_id": service_id, "domain": domain}


def _verify_new_server(domain: str):
    print("\n[6/6] بررسی سلامت و بازیابی خودکار سرور جدید...")
    if not domain:
        print("  ! دامنه عمومی پیدا نشد؛ از پنل Railway بخش Networking یک دامنه بسازید.")
        return
    url = f"https://{domain}/health"
    for attempt in range(10):
        try:
            with urllib.request.urlopen(url, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8"))
            print(f"  ✓ سرور جدید آنلاین است: https://{domain}")
            print(f"    - سشن تلگرام: {'فعال ✓' if data.get('has_session') else 'ناموجود'}")
            print(f"    - بازیابی از سایت: {'بله ✓' if data.get('hydrated_from_cloud') else 'محلی'}")
            print(f"    - پیام‌ها: {data.get('total_messages')} | محصولات: {data.get('total_products')}")
            print(f"    - پنل مدیریت: https://{domain}/admin")
            return
        except Exception as e:
            if attempt == 9:
                print(f"  ! پاسخ از {url} گرفته نشد ({e}) — چند ثانیه دیگر در مرورگر باز کنید.")
            time.sleep(4)


def main():
    print("======================================================")
    print("  🚀 انتقال ۱-کلیک سرور Railway — آرشیو هوشمند تلگرام")
    print("======================================================")
    try:
        bundle = _backup_and_pause_old_server()
        _switch_account()
        info = _create_and_deploy(bundle)
        _verify_new_server(info["domain"])
        print("\n✅ انتقال سرور با موفقیت کامل شد!")
    except KeyboardInterrupt:
        print("\nلغو شد.")
        sys.exit(1)
    except Exception as e:
        print(f"\n❌ خطا: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()

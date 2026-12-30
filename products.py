"""گروه‌بندی محصولات کانال — الگوریتم v5 (دو مرحله‌ای، مبتنی بر تحلیل داده).

الگوی واقعی کانال (۱۴۶ پیام تحلیل شد):
- هر محصول در یک «بسته ارسال» پست می‌شود: کپشن معرفی (ویدئو/عکس) + عکس‌های
  آلبوم + فایل zip/stl — همه هم‌ثانیه یا فاصله چند ثانیه (p90 gap = 1 دقیقه).
- گاهی چند محصول پشت‌سرهم در یک بسته ارسال می‌شوند (gap=0 بین‌شان).
- فایل‌های دورهای اولیه media_name ندارند؛ mime=application/zip.

الگوریتم:
 مرحله ۱ (قطعی، محاسباتی): خوشه زمانی با gap > GAP_SECONDS بین پست‌های
   متوالی = مرز بسته.
 مرحله ۲ (AI، فقط در صورت نیاز): اگر بسته بیش از یک کپشن یا بیش از یک فایل
   دارد، AI کپشن‌ها را به فایل‌ها می‌چسباند (matching) و نام پوشه می‌سازد.
   بسته‌های تک‌محصولی مستقیم نام‌گذاری می‌شوند.
"""
import json
import os
import re
from datetime import datetime

FILE_EXTS = (".zip", ".rar", ".7z", ".stl", ".3mf", ".obj", ".step", ".stp",
             ".gcode", ".amf", ".ply")
ZIP_MIMES = ("application/zip", "application/x-rar-compressed",
             "application/x-7z-compressed")
AI_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                 "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def _default_fallback_models() -> list:
    raw = (os.environ.get("AI_FALLBACK_MODELS") or "").strip()
    if raw:
        return [m.strip() for m in raw.split(",") if m.strip()]
    return []


def extract_json(content: str) -> dict:
    """استخراج امن JSON از پاسخ مدل (حتی اگر در مارک‌داون یا متن اضافه باشد)."""
    text = (content or "").strip()
    if not text:
        raise ValueError("پاسخ خالی از مدل هوش مصنوعی")
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    # جستجوی اولین آبجکت JSON معتبر داخل متن
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        data = json.loads(text[start:end + 1])
        if isinstance(data, dict):
            return data
    raise ValueError(f"خروجی JSON معتبر نیست: {text[:120]}")


def is_file_post(m: dict) -> bool:
    name = (m.get("media_name") or "").lower()
    if any(name.endswith(e) for e in FILE_EXTS):
        return True
    return (m.get("media_mime") or "").lower() in ZIP_MIMES


def has_caption(m: dict) -> bool:
    return len((m.get("text") or "").strip()) >= 10


def _dt(m: dict):
    try:
        return datetime.fromisoformat((m.get("date") or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def _slug(text: str, fallback: str) -> str:
    text = (text or "").lower()
    # حذف پسوندهای تبلیغاتی و پسوند فایل چسبیده مثل zip-stlkala-com
    text = re.sub(r"(?:[-_.\s]*stlkala[-.]?com)+$", "", text)
    text = re.sub(r"(?:[-_.]*(?:zip|rar|7z|stl|3mf))+$", "", text)
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    text = re.sub(r"-{2,}", "-", text)[:60].strip("-")
    return text or fallback


def slug_from_caption(caption: str, fallback: str) -> str:
    first_line = caption.strip().splitlines()[0] if caption.strip() else ""
    cleaned = re.sub(r"[^\w\s-]", "", first_line, flags=re.UNICODE)
    return _slug(cleaned, fallback)


RETAIL_CATEGORIES = (
    "دکوراسیون",
    "لوازم دیجیتال",
    "خودرو",
    "ابزار و قطعات",
    "هدیه",
    "اسباب‌بازی و فیگور",
    "آشپزخانه",
    "گلدان و اکسسوری",
    "قطعات کاربردی",
    "صنعتی",
)

RETAIL_SYSTEM_PROMPT = (
    "تو نویسنده حرفه‌ای محتوای فروشگاه آنلاین کالاهای فیزیکی (مانند دیجی‌کالا) به زبان فارسی هستی. "
    "فقط JSON معتبر برگردان و هیچ متن اضافه‌ای خارج از JSON ننویس."
)


def build_retail_product_prompt(caption: str = "", filename: str = "",
                                include_folder: bool = True) -> str:
    """پرامپت استاندارد تولید عنوان و توضیحات کامل فروشگاهی (محصول فیزیکی آماده فروش، بدون هیچ پارامتر پرینت/ساخت)."""
    cats = " | ".join(RETAIL_CATEGORIES)
    folder_field = '"folder_name": "short-english-slug", ' if include_folder else ""
    rules = (
        "بر اساس عنوان/نام فایل/متن ورودی (که ممکن است روسی، انگلیسی یا فارسی باشد)، "
        "محتوای کامل و جذاب برای یک «محصول فیزیکی آماده فروش» در فروشگاه اینترنتی تولید کن.\n"
        "قوانین بسیار مهم (الزامی):\n"
        "1. لحن متن باید کاملاً شبیه یک کالای فیزیکی آماده خرید و ارسال باشد.\n"
        "2. مطلقاً هیچ اشاره‌ای به پرینتر سه‌بعدی، چاپ سه‌بعدی، مدل سه‌بعدی، فایل STL/ZIP/3MF، دانلود فایل، "
        "پارامترهای ساخت و پرینت (مانند نازل، ضخامت لایه، اینفیل، infill، ساپورت، supports، فیلامنت، PLA/PETG/ABS، "
        "دما، بستر، اسلایسر، زمان چاپ) نکن! اگر در متن ورودی چنین اطلاعات فنی ساخت وجود داشت، آن‌ها را کاملاً حذف و نادیده بگیر.\n"
        "3. عنوان (title): فارسی، طبیعی، کوتاه، دقیق و مناسب فروشگاه (۴ تا ۹ کلمه) — بدون پسوند فایل، بدون کلمات «مدل/فایل/پرینت»، بدون نام کانال.\n"
        "4. توضیحات (description): کامل، روان، حرفه‌ای و فروشگاهی (۳ تا ۵ جمله در دو پاراگراف کوتاه یا شامل معرفی محصول، "
        "ظاهر و طراحی، کاربردهای روزمره، مزایا و مناسب بودن برای استفاده شخصی یا هدیه؛ حدود ۳۵۰ تا ۷۵۰ کاراکتر).\n"
        f"5. دسته‌بندی (category): دقیقاً یکی از این گزینه‌ها باشد: {cats}\n"
        "6. تگ‌ها (tags): آرایه‌ای از ۴ تا ۶ تگ فارسی فروشگاهی و مرتبط با خود کالا (بدون تگ‌های فنی ساخت یا پرینت).\n"
        f"فقط JSON معتبر با این ساختار برگردان: {{{folder_field}"
        '"title": "...", "description": "...", "category": "...", "tags": ["..."]}\n'
        "اطلاعات ورودی:\n"
    )
    payload = {"caption": (caption or "")[:700], "filename": filename or None}
    return rules + json.dumps(payload, ensure_ascii=False)


VISION_PROMPT = (
    "این تصویر مربوط به یک کالای فیزیکی آماده فروش در فروشگاه اینترنتی است. "
    "با تحلیل دقیق ظاهر کالا در تصویر، عنوان و توضیحات کامل فروشگاهی به زبان فارسی بنویس.\n"
    "قوانین الزامی:\n"
    "1. کالا را طوری معرفی کن که یک محصول فیزیکی آماده خرید و ارسال است.\n"
    "2. مطلقاً هیچ اشاره‌ای به پرینتر سه‌بعدی، چاپ سه‌بعدی، مدل سه‌بعدی، فایل STL/ZIP، فیلامنت یا روش ساخت نکن.\n"
    "3. عنوان (title): فارسی، جذاب و فروشگاهی (۴ تا ۹ کلمه).\n"
    "4. توضیحات (description): کامل و فروشگاهی (۳ تا ۵ جمله درباره ظاهر، طراحی، کاربرد در خانه/میز کار و مزایای محصول؛ ۳۵۰ تا ۷۵۰ کاراکتر).\n"
    "5. دسته‌بندی (category): دقیقاً یکی از: " + " | ".join(RETAIL_CATEGORIES) + "\n"
    "6. تگ‌ها (tags): ۴ تا ۶ تگ فارسی مرتبط با خود کالا.\n"
    'فقط JSON معتبر برگردان: {"title": "...", "description": "...", "category": "...", "tags": ["..."]}.'
)


def ai_vision_describe(image_bytes: bytes, mime: str, base_url: str,
                       api_key: str, model: str,
                       fallback_models: list | None = None,
                       caption: str = "", filename: str = "",
                       include_folder: bool = False) -> dict:
    """تحلیل بینایی عکس محصول: عنوان/توضیح/تگ فارسی از خود تصویر.
    b64 data-URL می‌فرستد؛ در خطای مدل، مدل بعدی را امتحان می‌کند."""
    import requests
    import base64
    b64 = base64.b64encode(image_bytes).decode()
    data_url = f"data:{mime or 'image/jpeg'};base64,{b64}"
    prompt_text = VISION_PROMPT
    if include_folder:
        prompt_text += (
            '\nهمچنین فیلد "folder_name" (نام کوتاه انگلیسی lowercase با خط‌تیره، حداکثر ۴ کلمه، مثلاً dragon-desk-lamp) '
            "را هم در JSON برگردان."
        )
    hints = []
    if caption and caption.strip():
        hints.append(f"توضیح/کپشن تلگرام: {caption.strip()[:300]}")
    if filename and filename.strip():
        hints.append(f"نام فایل: {filename.strip()[:120]}")
    if hints:
        prompt_text += "\nاطلاعات کمکی (اولویت تحلیل با ظاهر واقعی کالا در تصویر است):\n" + "\n".join(hints)

    extras = fallback_models if fallback_models is not None else _default_fallback_models()
    models = [m for m in ([model] + [x for x in extras if x != model]) if m]
    if not models:
        raise ValueError("مدل هوش مصنوعی تنظیم نشده است")
    last_err = None
    for mdl in models:
        try:
            r = requests.post(base_url.rstrip("/") + "/chat/completions",
                              headers={"Authorization": "Bearer " + api_key,
                                       "Content-Type": "application/json",
                                       "User-Agent": AI_USER_AGENT},
                              json={"model": mdl, "temperature": 0.2,
                                    "messages": [{"role": "user", "content": [
                                        {"type": "text", "text": prompt_text},
                                        {"type": "image_url",
                                         "image_url": {"url": data_url}}]}]},
                              timeout=120)
            if r.status_code in (401, 403):
                r.raise_for_status()
            r.raise_for_status()
            content = r.json()["choices"][0]["message"]["content"]
            return extract_json(content)
        except requests.HTTPError as e:
            last_err = e
            status = getattr(e.response, "status_code", None)
            if status in (401, 403):
                raise
            if status in (400, 404):
                continue
        except (requests.Timeout, requests.ConnectionError, ValueError, KeyError, IndexError) as e:
            last_err = e
    raise last_err or RuntimeError("تحلیل بینایی هوش مصنوعی ناموفق بود")


def zip_boundary_groups(msgs: list) -> list:
    """قاعده طلایی کاربر (تأییدشده روی ۱۴۶ پیام):
    «از هر فایل zip تا فایل zip قبلی = همه رسانه‌ها متعلق به یک محصول».
    msgs مرتب جدید→قدیم. هر zip/stl شروع گروه است و رسانه‌های بین آن و
    zip بعدی (قدیمی‌تر) اعضای همان محصول‌اند.
    خروجی: [{zip: msg|None, members: [msg...]}] به ترتیب جدید→قدیم."""
    groups = []
    cur = None
    for m in msgs:
        if not m.get("has_media"):
            continue
        if is_file_post(m):
            if cur:
                groups.append(cur)
            cur = {"zip": m, "members": [m]}
        else:
            if cur is None:
                cur = {"zip": None, "members": []}
            cur["members"].append(m)
    if cur:
        groups.append(cur)
    return groups


def time_batches(msgs: list, gap_seconds: float = 120) -> list:
    """مرحله ۱: خوشه زمانی. msgs مرتب جدید→قدیم.
    خروجی: بسته‌ها به ترتیب جدید→قدیم، هر بسته خودش مرتب جدید→قدیم."""
    batches = []
    cur = []
    prev = None
    for m in msgs:
        d = _dt(m)
        if prev is not None and d and prev:
            if (prev - d).total_seconds() > gap_seconds:
                batches.append(cur)
                cur = []
        cur.append(m)
        prev = d
    if cur:
        batches.append(cur)
    return batches


MATCH_PROMPT = (
    "A Telegram channel posted this batch: product captions and archive files (zip/stl). "
    "Match each file to its product caption by similarity. Announcements with no matching file become their own group. "
    "Write Persian e-commerce title and full retail product description (3-5 sentences) AS IF EACH ITEM IS A READY-TO-SELL PHYSICAL PRODUCT. "
    "NEVER mention 3D printing, STL/ZIP files, infill, layer height, supports, nozzle, filament, PLA/PETG, or manufacturing parameters. "
    "Category must be strictly one of: " + " | ".join(RETAIL_CATEGORIES) + ". "
    "Return ONLY valid JSON: {\"groups\": [{\"caption_id\": int|null, "
    "\"caption_text\": str, \"file_ids\": [int], \"folder_name\": \"english-slug\", "
    "\"title\": \"عنوان فروشگاهی فارسی\", \"description\": \"توضیحات کامل فروشگاهی فارسی بدون اصطلاحات ساخت\", "
    "\"tags\": [\"تگ فارسی\"], \"category\": \"...\"}]}. "
    "Every file id and every caption id must appear exactly once. Batch JSON:\n{payload}\n"
)


def _call_ai(prompt: str, base_url: str, api_key: str, model: str,
             fallback_models: list | None = None,
             temperature: float = 0.35) -> dict:
    import requests
    extras = fallback_models if fallback_models is not None else _default_fallback_models()
    models = [m for m in ([model] + [x for x in extras if x != model]) if m]
    if not models:
        raise ValueError("مدل هوش مصنوعی تنظیم نشده است")
    last_err = None
    for mdl in models:
        try:
            r = requests.post(base_url.rstrip("/") + "/chat/completions",
                              headers={"Authorization": "Bearer " + api_key,
                                       "Content-Type": "application/json",
                                       "User-Agent": AI_USER_AGENT},
                              json={"model": mdl, "temperature": temperature,
                                    "messages": [{"role": "system",
                                                  "content": RETAIL_SYSTEM_PROMPT},
                                                 {"role": "user", "content": prompt}]},
                              timeout=90)
            if r.status_code in (401, 403):
                r.raise_for_status()
            r.raise_for_status()
            content = r.json()["choices"][0]["message"]["content"]
            return extract_json(content)
        except requests.HTTPError as e:
            last_err = e
            status = getattr(e.response, "status_code", None)
            if status in (401, 403):
                raise
            if status in (400, 404):
                continue
        except (requests.Timeout, requests.ConnectionError, ValueError, KeyError, IndexError) as e:
            last_err = e
    raise last_err or RuntimeError("فراخوانی هوش مصنوعی ناموفق بود")


def split_batch_with_ai(batch: list, base_url: str, api_key: str, model: str,
                        fallback_models: list | None = None) -> list:
    """مرحله ۲: تفکیک بسته چندمحصولی با AI. خروجی: لیست گروه‌های محصول:
    [{caption: msg|None, members: [msg...], folder_name, title, description,
      tags, category, ai_used: True}]"""
    payload = []
    for m in batch:
        entry = {"id": int(m["id"]), "type": m.get("has_media"),
                 "is_file": is_file_post(m),
                 "filename": m.get("media_name")}
        if has_caption(m):
            entry["caption"] = (m.get("text") or "")[:500]
        payload.append(entry)
    prompt = MATCH_PROMPT.replace("{payload}", json.dumps(payload, ensure_ascii=False))
    try:
        data = _call_ai(prompt, base_url, api_key, model, fallback_models)
    except Exception as ai_err:
        # AI در دسترس نیست: هر فایل یک گروه با نام فایل + رسانه‌های بین فایل‌ها
        print(f"[ai-split] AI unavailable ({str(ai_err)[:60]}) → filename fallback",
              flush=True)
        return _filename_fallback_groups(batch)
    byid = {int(m["id"]): m for m in batch}
    used = set()
    groups = []
    for g in data.get("groups", []):
        members = []
        cap = None
        cap_id = g.get("caption_id")
        if cap_id and int(cap_id) in byid and int(cap_id) not in used:
            cap = byid[int(cap_id)]
            members.append(cap)
            used.add(int(cap_id))
        for fid in g.get("file_ids") or []:
            fid = int(fid)
            if fid in byid and fid not in used:
                members.append(byid[fid])
                used.add(fid)
        if not members:
            continue
        folder = _slug(str(g.get("folder_name") or ""),
                       f"product-{members[0]['id']}")
        groups.append({"caption": cap, "members": members,
                       "folder_name": folder, "title": g.get("title"),
                       "description": g.get("description"),
                       "tags": g.get("tags") or [],
                       "category": g.get("category"), "ai_used": True})
    # رسانه‌های بی‌گروه (AI جا انداخته) → گروه جدا با slug کپشن/نام فایل
    for m in batch:
        if int(m["id"]) not in used:
            slug = slug_from_caption((m.get("text") or ""),
                                     f"product-{m['id']}")
            groups.append({"caption": m if has_caption(m) else None,
                           "members": [m], "folder_name": slug,
                           "ai_used": False})
    return groups


def _filename_fallback_groups(batch: list) -> list:
    """بدون AI: فایل‌ها مرز هستند — رسانه‌های بین دو فایل به فایل قدیمی‌تر
    می‌چسبند (الگوی کانال: کپشن و رسانه‌ها قبل/هم‌زمان فایل خودشان)."""
    groups = []
    cur_members = []
    cur_slug = None
    for m in batch:  # جدید → قدیم
        if is_file_post(m):
            # فایل جدید: گروه قبلی (رسانه‌های جلویش) را ببند
            stem = (m.get("media_name") or m.get("media_mime") or "").rsplit(".", 1)[0]
            slug = _slug(stem, f"product-{m['id']}")
            if cur_members:
                groups.append({"caption": None, "members": cur_members,
                               "folder_name": cur_slug or slug, "ai_used": False})
            cur_members = [m]
            cur_slug = slug
        else:
            cur_members.append(m)
    if cur_members:
        groups.append({"caption": None, "members": cur_members,
                       "folder_name": cur_slug or "media", "ai_used": False})
    return groups


def name_batch(batch: list, base_url: str, api_key: str, model: str,
               fallback_models: list | None = None) -> list:
    """نام‌گذاری بسته: تک‌محصولی مستقیم؛ چندمحصولی با AI split.
    خروجی مثل split_batch_with_ai ولی ai_used ممکن است False باشد."""
    caps = [m for m in batch if has_caption(m)]
    files = [m for m in batch if is_file_post(m)]
    if len(files) <= 1 and len(caps) <= 1:
        # تک‌محصولی: نام از کپشن
        cap = caps[0] if caps else None
        cap_text = (cap.get("text") or "") if cap else ""
        first_file = files[0] if files else None
        fallback = slug_from_caption(cap_text,
                                     f"product-{batch[0]['id']}")
        groups = [{"caption": cap, "members": list(batch),
                   "folder_name": fallback, "ai_used": False}]
        if cap_text and (base_url and api_key and model):
            try:
                meta = _call_ai(
                    build_retail_product_prompt(
                        caption=cap_text[:700],
                        filename=first_file.get("media_name") if first_file else "",
                        include_folder=True,
                    ),
                    base_url, api_key, model, fallback_models)
                groups[0].update({
                    "folder_name": _slug(str(meta.get("folder_name") or ""), fallback),
                    "title": meta.get("title"),
                    "description": meta.get("description"),
                    "tags": meta.get("tags") or [],
                    "category": meta.get("category"),
                    "ai_used": True})
            except Exception:
                pass
        return groups
    # چندمحصولی → AI matching
    return split_batch_with_ai(batch, base_url, api_key, model, fallback_models)

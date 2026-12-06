"""پاک‌سازی و زیپ مجدد فایل‌های آرشیو محصولات:
- حذف فایل‌های تبلیغاتی داخل زیپ (logo.jpeg، logo.jpg، README.txt در هر عمقی)
- تولید نام انگلیسی تمیز (اول از AI در صورت فعال بودن، بعد از نام انگلیسی فایل‌های داخل زیپ،
  بعد از پوشه محصول، و در نهایت نویسه‌گردانی کامل سیریلیک/فارسی به لاتین)
- زیپ مجدد با نام `<english-slug>-stlkala.com.zip` به‌صورت استریم (مصرف رم بسیار پایین)
- تبدیل فایل‌های تکی مدل سه‌بعدی (.stl/.3mf/.obj/...) به زیپ با همان الگوی نام‌گذاری
"""
import os
import re
import shutil
import zipfile

BRAND_SUFFIX = "stlkala.com"
DEFAULT_STRIP_NAMES = {"logo.jpeg", "logo.jpg", "readme.txt"}
MODEL_EXTS = (".stl", ".3mf", ".obj", ".step", ".stp", ".gcode", ".amf", ".ply")

# جدول نویسه‌گردانی سیریلیک (روسی) و فارسی به حروف لاتین انگلیسی
_TRANSLIT_MAP = {
    # Russian Cyrillic
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    # Persian / Arabic fallback
    "ا": "a", "آ": "a", "أ": "a", "إ": "e", "ب": "b", "پ": "p", "ت": "t",
    "ث": "s", "ج": "j", "چ": "ch", "ح": "h", "خ": "kh", "د": "d", "ذ": "z",
    "ر": "r", "ز": "z", "ژ": "zh", "س": "s", "ش": "sh", "ص": "s", "ض": "z",
    "ط": "t", "ظ": "z", "ع": "a", "غ": "gh", "ف": "f", "ق": "gh", "ک": "k",
    "ك": "k", "گ": "g", "ل": "l", "م": "m", "ن": "n", "و": "v", "ه": "h",
    "ة": "h", "ی": "y", "ي": "y", "ئ": "y", "ء": "",
}


def strip_names_set() -> set:
    raw = (os.environ.get("ZIP_STRIP_FILES") or "").strip()
    if raw:
        return {x.strip().lower() for x in raw.split(",") if x.strip()}
    return set(DEFAULT_STRIP_NAMES)


def transliterate_to_ascii(text: str) -> str:
    out = []
    for ch in (text or "").lower():
        if ch in _TRANSLIT_MAP:
            out.append(_TRANSLIT_MAP[ch])
        else:
            out.append(ch)
    return "".join(out)


def clean_english_slug(text: str, fallback: str = "model", max_len: int = 62) -> str:
    """تبدیل رشته (روسی/فارسی/انگلیسی) به اسلاگ تمیز انگلیسی بدون پسوندهای تکراری."""
    s = transliterate_to_ascii(text)
    # حذف پسوند فایل و پسوندهای قدیمی stlkala.com و شناسه عددی ابتدای نام
    s = re.sub(r"^\d{3,8}[_-]+", "", s)
    s = re.sub(r"(?:[-_.\s]*stlkala[-.]?com)+$", "", s)
    s = re.sub(r"(?:[-_.\s]*(?:zip|rar|7z|stl|3mf|obj|step|stp|gcode))+$", "", s)
    s = re.sub(r"(?:[-_.\s]*stlkala[-.]?com)+$", "", s)
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    s = re.sub(r"-{2,}", "-", s)[:max_len].strip("-")
    return s or fallback


def _english_name_from_zip_entries(zip_path: str, strip_names: set) -> str:
    """اگر داخل فایل زیپ، فایل مدل سه‌بعدی با نام انگلیسی واقعی وجود دارد، از آن استفاده کن."""
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            candidates = []
            for info in zf.infolist():
                if info.is_dir():
                    continue
                base = os.path.basename(info.filename.replace("\\", "/")).strip()
                if not base or base.lower() in strip_names:
                    continue
                stem, ext = os.path.splitext(base)
                if ext.lower() not in MODEL_EXTS:
                    continue
                # فقط اگر بخش عمده نام فایل، حروف لاتین انگلیسی (نه سیریلیک) باشد
                ascii_letters = sum(1 for c in stem if "a" <= c.lower() <= "z")
                non_ascii = sum(1 for c in stem if ord(c) > 127)
                if ascii_letters >= 4 and non_ascii == 0:
                    slug = clean_english_slug(stem, fallback="")
                    # حذف نام‌های خیلی عمومی مثل model / file / part1
                    if slug and slug not in ("model", "file", "part", "part-1", "stl", "main", "base", "body"):
                        candidates.append((len(slug), slug))
            if candidates:
                candidates.sort(reverse=True)
                return candidates[0][1]
    except Exception:
        pass
    return ""


def _should_strip(zip_entry_name: str, strip_names: set) -> bool:
    norm = (zip_entry_name or "").replace("\\", "/")
    if norm.startswith("__MACOSX/") or "/__MACOSX/" in norm:
        return True
    base = os.path.basename(norm).strip().lower()
    return base in strip_names


def choose_english_slug(original_name: str, local_path: str = "",
                        product_folder: str = "", msg_id: str | int = "",
                        caption: str = "", ai_slug: str = "") -> str:
    """انتخاب بهترین نام انگلیسی تمیز برای فایل زیپ خروجی."""
    fallback = f"model-{msg_id}" if msg_id else "model"
    # ۱) اگر AI اسلاگ انگلیسی داده
    if ai_slug:
        s = clean_english_slug(ai_slug, fallback="")
        if s and not re.fullmatch(r"product-\d+", s):
            return s
    # ۲) اگر داخل زیپ یک فایل مدل با نام انگلیسی واقعی است (مثل toothbrush_organizer.STL)
    if local_path and os.path.isfile(local_path) and zipfile.is_zipfile(local_path):
        inner = _english_name_from_zip_entries(local_path, strip_names_set())
        if inner:
            return inner
    # ۳) اگر پوشه محصول غیرعمومی و انگلیسی است
    if product_folder and not re.fullmatch(r"product-\d+", product_folder.strip().lower()):
        s = clean_english_slug(product_folder, fallback="")
        if s:
            return s
    # ۴) نام فایل اصلی (با نویسه‌گردانی کامل روسی/فارسی → انگلیسی)
    if original_name:
        stem = os.path.splitext(os.path.basename(original_name))[0]
        s = clean_english_slug(stem, fallback="")
        if s and not s.isdigit():
            return s
    # ۵) خط اول کپشن
    if caption:
        first_line = caption.strip().splitlines()[0]
        s = clean_english_slug(first_line, fallback="")
        if s:
            return s
    return fallback


def target_zip_filename(slug: str) -> str:
    clean = clean_english_slug(slug, fallback="model")
    return f"{clean}-{BRAND_SUFFIX}.zip"


def is_already_branded_zip(filename: str) -> bool:
    low = (filename or "").strip().lower()
    return low.endswith(f"-{BRAND_SUFFIX}.zip") and not low.endswith(f"zip-{BRAND_SUFFIX}.zip")


def clean_and_rezip(local_path: str, original_name: str = "",
                    product_folder: str = "", msg_id: str | int = "",
                    caption: str = "", ai_slug: str = "") -> dict:
    """فایل زیپ (یا فایل مدل سه‌بعدی تکی) را تمیز و با نام انگلیسی و پسوند stlkala.com زیپ مجدد می‌کند.
    خروجی: {
        "ok": bool,
        "path": str,          # مسیر فایل زیپ نهایی روی دیسک
        "name": str,          # نام فایل نهایی مثل toothbrush-organizer-stlkala.com.zip
        "removed": [str...],  # فایل‌های حذف‌شده داخل زیپ
        "kept": int,          # تعداد فایل‌های حفظ‌شده
        "changed": bool,      # آیا فایل بازسازی/تغییرنام یافت
        "error": str | None
    }"""
    if not local_path or not os.path.isfile(local_path):
        return {"ok": False, "path": local_path, "name": original_name,
                "removed": [], "kept": 0, "changed": False, "error": "فایل یافت نشد"}

    ext = os.path.splitext(local_path)[1].lower()
    orig_ext = os.path.splitext(original_name or local_path)[1].lower()
    is_zip = ext == ".zip" or orig_ext == ".zip" or zipfile.is_zipfile(local_path)
    is_model = ext in MODEL_EXTS or orig_ext in MODEL_EXTS

    if not is_zip and not is_model:
        return {"ok": True, "path": local_path, "name": original_name or os.path.basename(local_path),
                "removed": [], "kept": 1, "changed": False, "error": None}

    strip_names = strip_names_set()
    slug = choose_english_slug(
        original_name=original_name or os.path.basename(local_path),
        local_path=local_path,
        product_folder=product_folder,
        msg_id=msg_id,
        caption=caption,
        ai_slug=ai_slug,
    )
    new_name = target_zip_filename(slug)
    out_dir = os.path.dirname(os.path.abspath(local_path))
    final_path = os.path.join(out_dir, new_name)
    tmp_out = final_path + ".cleaning.tmp"

    removed = []
    kept = 0

    try:
        if is_zip and zipfile.is_zipfile(local_path):
            with zipfile.ZipFile(local_path, "r") as zin, \
                 zipfile.ZipFile(tmp_out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zout:
                for info in zin.infolist():
                    if _should_strip(info.filename, strip_names):
                        removed.append(info.filename)
                        continue
                    if info.is_dir():
                        zout.writestr(info, b"")
                        continue
                    # کپی استریم (۶۴ کیلوبایت در هر مرحله) برای جلوگیری از پر شدن رم
                    new_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                    new_info.compress_type = zipfile.ZIP_DEFLATED
                    new_info.external_attr = info.external_attr
                    with zin.open(info, "r") as src_f, zout.open(new_info, "w") as dst_f:
                        shutil.copyfileobj(src_f, dst_f, length=65536)
                    kept += 1
        elif is_model:
            # فایل تکی مدل سه‌بعدی (.stl / .3mf / ...) → زیپ با نام تمیز انگلیسی
            inner_ext = orig_ext or ext
            inner_name = f"{slug}{inner_ext}"
            with zipfile.ZipFile(tmp_out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zout:
                zout.write(local_path, arcname=inner_name)
                kept = 1
        else:
            # مثلاً پسوند .zip دارد ولی ساختار زیپ معتبر نیست — فقط تغییر نام سالم
            shutil.copy2(local_path, tmp_out)
            kept = 1

        # اگر هیچ فایلی باقی نماند (خطای نادر)، فایل اصلی را خراب نکن
        if kept == 0:
            try:
                os.remove(tmp_out)
            except OSError:
                pass
            return {"ok": False, "path": local_path, "name": original_name,
                    "removed": removed, "kept": 0, "changed": False,
                    "error": "پس از حذف فایل‌های تبلیغاتی، فایلی باقی نماند"}

        os.replace(tmp_out, final_path)
        if os.path.abspath(local_path) != os.path.abspath(final_path):
            try:
                os.remove(local_path)
            except OSError:
                pass

        return {
            "ok": True,
            "path": final_path,
            "name": new_name,
            "removed": removed,
            "kept": kept,
            "changed": True,
            "error": None,
        }
    except Exception as e:
        try:
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
        except OSError:
            pass
        return {
            "ok": False,
            "path": local_path,
            "name": original_name or os.path.basename(local_path),
            "removed": removed,
            "kept": kept,
            "changed": False,
            "error": str(e)[:200],
        }

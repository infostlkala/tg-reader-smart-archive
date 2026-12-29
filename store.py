"""لایه ذخیره‌سازی: تنظیمات و پیام‌ها در فایل‌های JSON داخل DATA_DIR (دیسک لیارا)."""
import json
import os
import threading
import sqlite3

DEFAULT_SETTINGS = {
    "engine": "telethon",          # telethon (روش اول) | web (بدون نیاز به api)
    "channels": ["telegram"],      # نام کانال‌های عمومی، بدون @
    "history_limit": 100,          # تعداد پیام تاریخچه برای دریافت (0 = کل تاریخچه)
    "web_max_pages": 5,            # فقط موتور web: حداکثر صفحات (هر صفحه ~20 پیام)
    "refresh_interval": 60,        # فواصل بررسی پیام‌های جدید (ثانیه)
    "live_listen": True,           # دریافت زنده پیام جدید (موتور telethon)
    "idle_history_backfill": True, # تکمیل خودکار تاریخچه کانال در زمان بیکاری (اولویت با پست جدید)
    "idle_backfill_batch": 20,     # تعداد پیام در هر نوبت تکمیل تاریخچه
    "backfill_exhausted": {},      # وضعیت اتمام تاریخچه به ازای هر کانال
    "max_stored": 2000,            # سقف تعداد پیام ذخیره‌شده برای هر کانال
    "display_limit": 50,           # تعداد پیام نمایش‌داده‌شده در صفحه عمومی
    "relay_mode": "none",          # none (مستقیم) | proxy | base_url
    "relay_proxy": "",             # نمونه: socks5://user:pass@1.2.3.4:1080
    "relay_base_url": "",          # نمونه: https://my-worker.example.workers.dev
    "force_ipv4": False,           # اجبار اتصال روی IPv4 (وقتی مسیر IPv6 خراب است)
    "tg_session": "",              # سشن دائمی تلگرام؛ در settings.json ذخیره می‌شود
    "api_id": "",                  # API ID برای استفاده پس از راه‌اندازی مجدد
    "api_hash": "",                # API Hash برای استفاده پس از راه‌اندازی مجدد
    # هوش مصنوعی (از پنل قابل تنظیم؛ اگر خالی باشد از متغیر محیطی استفاده می‌شود)
    "ai_base_url": "",             # مثل https://api.gapgpt.app/v1
    "ai_api_key": "",              # کلید API
    "ai_model": "",                # نام مدل مثل gpt-6-luna
    "ai_vision": True,             # تحلیل بینایی عکس (روشن/خاموش)
    # برای انتقال ۱-کلیک سرور Railway (جایگزین خودکار متغیرهای محیطی هنگام بازیابی از سایت)
    "runtime_env": {},
    "last_cloud_backup": "",
}


class Store:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.msg_dir = os.path.join(data_dir, "messages")
        os.makedirs(self.msg_dir, exist_ok=True)
        self.settings_path = os.path.join(data_dir, "settings.json")
        self.db_path = os.path.join(data_dir, "archive.sqlite3")
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        os.makedirs(self.data_dir, exist_ok=True)
        with self._connect() as conn:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
            except sqlite3.Error:
                pass
            conn.execute("""
                CREATE TABLE IF NOT EXISTS messages (
                    channel TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    date TEXT,
                    title TEXT,
                    description TEXT,
                    category TEXT,
                    media_type TEXT,
                    media_name TEXT,
                    media_path TEXT,
                    source_link TEXT,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(channel, message_id)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_category ON messages(category)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_date ON messages(date)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_channel ON messages(channel)")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS deleted_folders (
                    channel TEXT NOT NULL,
                    product_folder TEXT NOT NULL,
                    deleted_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(channel, product_folder)
                )
            """)
        # مهاجرت یک‌باره پیام‌های JSON نسخه قبلی به SQLite، بدون حذف فایل‌های قدیمی.
        try:
            for filename in os.listdir(self.msg_dir):
                if not filename.endswith(".json"):
                    continue
                channel = filename[:-5]
                try:
                    with open(os.path.join(self.msg_dir, filename), encoding="utf-8") as f:
                        items = json.load(f)
                    with self._connect() as conn:
                        for m in items if isinstance(items, list) else []:
                            conn.execute("""
                                INSERT OR IGNORE INTO messages
                                (channel, message_id, date, title, description, category,
                                 media_type, media_name, media_path, source_link, payload_json)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """, (channel, str(m.get("id")), m.get("date"), m.get("title"),
                                  m.get("description") or m.get("text"), m.get("category"),
                                  m.get("has_media") if isinstance(m.get("has_media"), str) else None,
                                  m.get("media_name"), m.get("media_path"), m.get("link"),
                                  json.dumps(m, ensure_ascii=False)))
                except Exception:
                    continue
        except OSError:
            pass

    # ---------- تنظیمات ----------
    def get_settings(self) -> dict:
        with self._lock:
            s = dict(DEFAULT_SETTINGS)
            if os.path.exists(self.settings_path):
                try:
                    with open(self.settings_path, encoding="utf-8") as f:
                        saved = json.load(f)
                    if isinstance(saved, dict):
                        s.update(saved)
                except Exception:
                    pass
            return s

    def save_settings(self, s: dict) -> dict:
        with self._lock:
            merged = dict(DEFAULT_SETTINGS)
            merged.update(self.get_settings())
            merged.update({k: s[k] for k in DEFAULT_SETTINGS if k in s})
            with open(self.settings_path, "w", encoding="utf-8") as f:
                json.dump(merged, f, ensure_ascii=False, indent=2)
            return merged

    # ---------- پیام‌ها ----------
    def _msg_path(self, channel: str) -> str:
        safe = "".join(c for c in channel if c.isalnum() or c in "-_.")
        return os.path.join(self.msg_dir, f"{safe}.json")

    def upsert_messages(self, channel: str, msgs: list, sync_json: bool = False) -> int:
        """افزودن/به‌روزرسانی پیام‌ها (بدون تکرار) و برگرداندن تعداد پیام‌های جدید."""
        if not msgs:
            return 0
        with self._lock:
            ch = str(channel)
            new_count = 0
            with self._connect() as conn:
                ids = [str(m.get("id")) for m in msgs if m.get("id") is not None]
                existing_ids = set()
                if ids:
                    # بررسی تعداد پیام‌های واقعاً جدید در SQLite
                    for i in range(0, len(ids), 400):
                        chunk = ids[i:i + 400]
                        placeholders = ",".join("?" for _ in chunk)
                        rows = conn.execute(
                            f"SELECT message_id FROM messages WHERE channel=? AND message_id IN ({placeholders})",
                            [ch] + chunk,
                        ).fetchall()
                        existing_ids.update(r["message_id"] for r in rows)
                deleted_folders = set()
                try:
                    d_rows = conn.execute(
                        "SELECT product_folder FROM deleted_folders WHERE channel=?", (ch,)
                    ).fetchall()
                    deleted_folders = {str(r["product_folder"]) for r in d_rows if r["product_folder"]}
                except Exception:
                    deleted_folders = set()
                for m in msgs:
                    mid = str(m.get("id")) if m.get("id") is not None else ""
                    if not mid:
                        continue
                    pf = str(m.get("product_folder") or "").strip()
                    if pf and pf in deleted_folders:
                        continue
                    if mid not in existing_ids:
                        new_count += 1
                        existing_ids.add(mid)
                    conn.execute("""
                        INSERT INTO messages
                        (channel, message_id, date, title, description, category,
                         media_type, media_name, media_path, source_link, payload_json, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(channel, message_id) DO UPDATE SET
                          date=excluded.date, title=excluded.title, description=excluded.description,
                          category=excluded.category, media_type=excluded.media_type,
                          media_name=excluded.media_name, media_path=excluded.media_path,
                          source_link=excluded.source_link, payload_json=excluded.payload_json,
                          updated_at=CURRENT_TIMESTAMP
                    """, (ch, mid, m.get("date"), m.get("title"),
                          m.get("description") or m.get("text"), m.get("category"),
                          m.get("has_media") if isinstance(m.get("has_media"), str) else None,
                          m.get("media_name"), m.get("media_path"), m.get("link"),
                          json.dumps(m, ensure_ascii=False)))
            # بازنویسی فایل JSON فقط وقتی صراحتاً درخواست شود (جلوگیری از I/O سنگین در حلقه‌ها)
            if sync_json:
                try:
                    max_stored = max(1, int(self.get_settings().get("max_stored", 2000)))
                    recent = self.get_messages(ch, limit=max_stored)
                    with open(self._msg_path(ch), "w", encoding="utf-8") as f:
                        json.dump(recent, f, ensure_ascii=False)
                except Exception:
                    pass
            return new_count

    def get_messages(self, channel: str, limit: int = 50) -> list:
        with self._lock:
            try:
                with self._connect() as conn:
                    rows = conn.execute(
                        "SELECT payload_json FROM messages WHERE channel=? "
                        "ORDER BY CAST(message_id AS INTEGER) DESC LIMIT ?",
                        (str(channel), max(1, int(limit)))).fetchall()
                if rows:
                    return [json.loads(row["payload_json"]) for row in rows]
            except Exception:
                pass
            path = self._msg_path(channel)
            if not os.path.exists(path):
                return []
            try:
                with open(path, encoding="utf-8") as f:
                    msgs = json.load(f)
                return msgs[: max(1, int(limit))]
            except Exception:
                return []

    def get_recent_activity_messages(self, channel: str, limit: int = 50) -> list:
        """برگرداندن پیام‌ها بر اساس جدیدترین زمان ثبت/به‌روزرسانی (نمایش محصولات تاریخچه در نمای عمومی)."""
        with self._lock:
            try:
                with self._connect() as conn:
                    rows = conn.execute(
                        "SELECT payload_json FROM messages WHERE channel=? "
                        "ORDER BY updated_at DESC, CAST(message_id AS INTEGER) DESC LIMIT ?",
                        (str(channel), max(1, int(limit))),
                    ).fetchall()
                if rows:
                    return [json.loads(row["payload_json"]) for row in rows]
            except Exception:
                pass
        return self.get_messages(channel, limit=limit)

    def total_count(self) -> int:
        with self._lock:
            try:
                with self._connect() as conn:
                    row = conn.execute("SELECT COUNT(*) AS cnt FROM messages").fetchone()
                    return int(row["cnt"]) if row else 0
            except Exception:
                return 0

    def count(self, channel: str) -> int:
        with self._lock:
            try:
                with self._connect() as conn:
                    row = conn.execute(
                        "SELECT COUNT(*) AS cnt FROM messages WHERE channel=?",
                        (str(channel),),
                    ).fetchone()
                    return int(row["cnt"]) if row else 0
            except Exception:
                return len(self.get_messages(channel, limit=10**9))

    def product_count(self, channel: str) -> int:
        """تعداد محصولات یکتای گروه‌بندی‌شده (product_folder متمایز)."""
        with self._lock:
            try:
                with self._connect() as conn:
                    row = conn.execute(
                        "SELECT COUNT(DISTINCT json_extract(payload_json, '$.product_folder')) AS cnt "
                        "FROM messages WHERE channel=? "
                        "AND json_extract(payload_json, '$.product_folder') IS NOT NULL "
                        "AND json_extract(payload_json, '$.product_folder') != ''",
                        (str(channel),),
                    ).fetchone()
                    return int(row["cnt"]) if row else 0
            except Exception:
                folders = {m.get("product_folder") for m in self.get_messages(channel, 10**9)
                           if m.get("product_folder")}
                return len(folders)

    def oldest_id(self, channel: str):
        with self._lock:
            try:
                with self._connect() as conn:
                    row = conn.execute(
                        "SELECT MIN(CAST(message_id AS INTEGER)) AS mid FROM messages WHERE channel=?",
                        (str(channel),),
                    ).fetchone()
                    return int(row["mid"]) if row and row["mid"] is not None else None
            except Exception:
                msgs = self.get_messages(channel, limit=10**9)
                return min((int(m["id"]) for m in msgs), default=None)

    def existing_message_ids(self, channel: str, ids: list) -> set:
        """برگرداندن مجموعه شناسه‌هایی که از قبل در SQLite این کانال ثبت شده‌اند."""
        clean = [str(i) for i in ids if i is not None]
        if not clean:
            return set()
        found = set()
        with self._lock:
            try:
                with self._connect() as conn:
                    ch = str(channel)
                    for i in range(0, len(clean), 400):
                        chunk = clean[i:i + 400]
                        ph = ",".join("?" for _ in chunk)
                        rows = conn.execute(
                            f"SELECT message_id FROM messages WHERE channel=? AND message_id IN ({ph})",
                            [ch] + chunk,
                        ).fetchall()
                        found.update(str(r["message_id"]) for r in rows)
            except Exception:
                pass
        return found

    def latest_id(self, channel: str):
        with self._lock:
            try:
                with self._connect() as conn:
                    row = conn.execute(
                        "SELECT MAX(CAST(message_id AS INTEGER)) AS mid FROM messages WHERE channel=?",
                        (str(channel),),
                    ).fetchone()
                    return int(row["mid"]) if row and row["mid"] is not None else None
            except Exception:
                msgs = self.get_messages(channel, limit=1)
                return int(msgs[0]["id"]) if msgs else None

    def update_product_folder(
        self,
        channel: str,
        product_folder: str,
        title: str = "",
        description: str = "",
        category: str = "",
        tags: list | None = None,
    ) -> int:
        """به‌روزرسانی عنوان/توضیحات/دسته/تگ تمام پیام‌های یک محصول هنگام ویرایش از پنل فروشگاه."""
        ch = str(channel).strip().lstrip("@")
        pf = str(product_folder).strip()
        if not ch or not pf:
            return 0
        with self._lock:
            affected = 0
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT message_id, payload_json FROM messages "
                    "WHERE channel=? AND json_extract(payload_json, '$.product_folder')=?",
                    (ch, pf),
                ).fetchall()
                for row in rows:
                    try:
                        payload = json.loads(row["payload_json"])
                    except Exception:
                        payload = {}
                    if not isinstance(payload, dict):
                        continue
                    if title:
                        payload["title"] = title
                    if description:
                        payload["description"] = description
                    if category:
                        payload["category"] = category
                    if isinstance(tags, list):
                        payload["tags"] = tags
                    payload["ai_status"] = "generated"
                    conn.execute(
                        "UPDATE messages SET title=?, description=?, category=?, payload_json=?, updated_at=CURRENT_TIMESTAMP "
                        "WHERE channel=? AND message_id=?",
                        (
                            payload.get("title") or title,
                            payload.get("description") or description,
                            payload.get("category") or category,
                            json.dumps(payload, ensure_ascii=False),
                            ch,
                            row["message_id"],
                        ),
                    )
                    affected += 1
            return affected

    def delete_product_folder(self, channel: str, product_folder: str) -> int:
        """حذف کامل تمام پیام‌های یک محصول و ثبت در لیست سیاه تا در همگام‌سازی مجدد برنگردد."""
        ch = str(channel).strip().lstrip("@")
        pf = str(product_folder).strip()
        if not ch or not pf:
            return 0
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO deleted_folders (channel, product_folder) VALUES (?, ?)",
                    (ch, pf),
                )
                cur = conn.execute(
                    "DELETE FROM messages WHERE channel=? AND json_extract(payload_json, '$.product_folder')=?",
                    (ch, pf),
                )
                return cur.rowcount or 0

    def get_deleted_folders(self) -> list:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT channel, product_folder FROM deleted_folders"
                ).fetchall()
                return [{"channel": str(r["channel"]), "product_folder": str(r["product_folder"])} for r in rows]

    def restore_deleted_folders(self, items: list) -> int:
        if not items:
            return 0
        count = 0
        with self._lock:
            with self._connect() as conn:
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    ch = str(it.get("channel") or "").strip().lstrip("@")
                    pf = str(it.get("product_folder") or "").strip()
                    if ch and pf:
                        conn.execute(
                            "INSERT OR IGNORE INTO deleted_folders (channel, product_folder) VALUES (?, ?)",
                            (ch, pf),
                        )
                        count += 1
        return count
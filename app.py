# -*- coding: utf-8 -*-
"""
共用冰箱管家 - 後端（Flask + SQLite）

跑法：
    python app.py
然後打開 http://localhost:8000

這支程式負責：
  1. 存食物資料（誰的、放幾號、幾號到期）
  2. 每次有人打開頁面時，重新算每樣東西還剩幾天，該提醒就產生提醒
  3. 收感測器狀態（示範時用網頁按鈕模擬門磁與溫度）
  4. 產生「給本人」與「給群組」兩種通知
"""
import math
import os
import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Taipei")  # 時間一律用台灣時間，不管主機設在哪

from flask import Flask, Response, g, jsonify, request, send_from_directory

try:
    import segno  # 產生標籤用的 QR code（pip install segno）
except ImportError:  # 沒裝也能跑，只是標籤頁會提示
    segno = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "fridge.db")
STATIC_DIR = os.path.join(BASE_DIR, "static")

app = Flask(__name__, static_folder=None)
app.json.sort_keys = False  # 分類順序照程式裡寫的來
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024  # 公開 Demo：不收超過 16KB 的請求


def body():
    """安全地拿 JSON 物件；不是物件就當空的。"""
    d = request.get_json(force=True, silent=True)
    return d if isinstance(d, dict) else {}


def clean_text(v, limit):
    """去掉前後空白和 <>，並限制長度。畫面上另外有跳脫，這裡是第二層。"""
    t = str(v if v is not None else "").replace("<", "").replace(">", "").strip()
    return t[:limit]

# ---- 規則設定 ------------------------------------------------------------
# 預設值。可以在網頁的「設定」頁改，改了存在 settings 表裡。
RULE_DEFAULTS = {
    "remind_days": 3,        # 到期前幾天開始提醒本人
    "temp_max": 7.0,         # 冷藏安全上限（°C）。食藥署建議冷藏 7°C 以下
    "freezer_max": -15.0,    # 冷凍警戒線（°C）。食藥署建議冷凍 -18°C 以下，回溫超過 -15°C 就提醒
    "door_open_limit": 60,   # 門開超過幾秒算異常
}
RULE_RANGE = {  # 設定頁能填的範圍，免得填到怪值
    "remind_days": (1, 14), "temp_max": (2.0, 12.0), "freezer_max": (-20.0, -5.0), "door_open_limit": (15, 600),
}


def get_rules(db):
    rules = dict(RULE_DEFAULTS)
    for r in db.execute("SELECT key, value FROM settings WHERE key LIKE 'rule:%'"):
        k = r["key"][5:]
        if k in rules:
            rules[k] = type(RULE_DEFAULTS[k])(float(r["value"]))
    return rules

# 分類 → 建議冷藏天數（參考 USDA FoodKeeper 與食藥署建議，有標示效期以標示為準）
CATEGORY_DAYS = {
    "熟食／便當": 3,     # 煮熟的剩菜、便當：3–4 天
    "飲品（開封）": 3,   # 開封後的果汁、茶飲：2–3 天
    "乳製品": 7,         # 開封牛奶、優酪乳：約 1 週
    "蛋": 21,            # 帶殼生蛋冷藏：3–5 週
    "葉菜類": 4,         # 青菜：3–5 天
    "水果": 5,           # 一般水果：約 1 週內
    "生肉／海鮮": 2,     # 生肉、海鮮冷藏：1–2 天
    "豆腐／豆製品": 3,   # 開封後 2–3 天
    "冷凍食品": 60,      # 冷凍水餃等：1–3 個月
    "其他": 5,
}
# 放冷凍的話可以放多久（同樣參考 FoodKeeper：熟食 2–6 個月、絞肉 3–4 個月、水果 8–12 個月、冷凍食品 3–4 個月）
FREEZER_DAYS = {
    "熟食／便當": 60,
    "飲品（開封）": 90,
    "乳製品": 60,        # 起司、奶油可冷凍；鮮奶冷凍後口感會變
    "蛋": 365,           # 要打散再冷凍，帶殼不行
    "葉菜類": 240,       # 要先汆燙
    "水果": 240,
    "生肉／海鮮": 120,
    "豆腐／豆製品": 150,
    "冷凍食品": 90,
    "其他": 90,
}


# ---- 資料庫 --------------------------------------------------------------
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS foods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    put_in TEXT NOT NULL,      -- YYYY-MM-DD
    expires TEXT NOT NULL,     -- YYYY-MM-DD
    status TEXT NOT NULL DEFAULT 'in',   -- in / done
    zone TEXT NOT NULL DEFAULT 'fridge', -- fridge 冷藏 / freezer 冷凍
    FOREIGN KEY(owner_id) REFERENCES members(id)
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target TEXT NOT NULL,      -- 'member' 或 'group'
    member_id INTEGER,         -- target=member 時是誰
    kind TEXT NOT NULL,        -- soon / expired / door / temp / recovered / info
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    food_id INTEGER,
    dedupe_key TEXT UNIQUE,    -- 同一件事同一天只發一次
    created_at TEXT NOT NULL,
    read INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS group_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sender TEXT NOT NULL,      -- 'bot' 或成員名字
    text TEXT NOT NULL,
    tag TEXT,                  -- soon / expired / door / temp / recovered
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sensor (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    door TEXT NOT NULL,            -- open / closed
    door_changed_at TEXT NOT NULL, -- ISO 時間
    temp REAL NOT NULL,
    updated_at TEXT NOT NULL,
    alert_door INTEGER NOT NULL DEFAULT 0,   -- 這次開門已經警告過了沒
    alert_temp INTEGER NOT NULL DEFAULT 0,
    temp_freezer REAL NOT NULL DEFAULT -18.0,
    alert_freezer INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sensor_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    event TEXT NOT NULL,
    level TEXT NOT NULL        -- ok / warn / bad
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now():
    return datetime.now(TZ).replace(tzinfo=None)


def real_today():
    return now().date()


def sim_today(db):
    """示範用：可以把『今天』往後撥幾天，看提醒怎麼跑。"""
    row = db.execute("SELECT value FROM settings WHERE key='day_offset'").fetchone()
    offset = int(row["value"]) if row else 0
    return real_today() + timedelta(days=offset), offset


# ---- 場域 ----------------------------------------------------------------
# 這個系統針對的是「共用一台冰箱的多人空間」。主要客群是校外合租的學生，
# 但宿舍、系辦、社辦、實驗室一樣是多人共用一台冰箱，所以 Demo 可以切換場域看看。
# 每個場域：空間名稱、成員（第一個是「我」）、「在現場」怎麼講、開頭公告。
SCENES = {
    "rent": {
        "label": "校外合租", "space": "合租公寓 301 室", "here": "在家",
        "members": ["小明", "小華", "小美", "阿傑"],
        "intro": "這是 301 室的冰箱群組。東西放進去前先在 App 登記一下，快到期我會提醒，過期沒處理會在這邊講。",
    },
    "dorm": {
        "label": "學生宿舍", "space": "宿舍 B512 寢", "here": "在寢室",
        "members": ["小明", "阿凱", "柏翰", "宇軒"],
        "intro": "B512 的小冰箱群組。四個人共用一台很容易塞爆，放進去先登記，快到期我會提醒。",
    },
    "office": {
        "label": "系辦公室", "space": "資管系辦公室", "here": "在系辦",
        "members": ["小明", "林助教", "陳助教", "王老師"],
        "intro": "系辦冰箱群組。工讀生、助教、老師都會用這台，放進去請登記，過期的我會提醒，免得週一開門嚇到。",
    },
    "club": {
        "label": "社團辦公室", "space": "吉他社社辦", "here": "在社辦",
        "members": ["小明", "阿哲", "小婷", "宇翔"],
        "intro": "社辦冰箱群組。社課剩的東西常常放到忘記，大家放進去先登記，我會提醒。",
    },
    "lab": {
        "label": "實驗室", "space": "資工所 305 實驗室", "here": "在實驗室",
        "members": ["小明", "阿豪學長", "佳穎學姊", "冠宇"],
        "intro": "305 實驗室冰箱群組。這台是放食物的，不是放試劑的。放進去先登記，快到期我會提醒。",
    },
}
DEFAULT_SCENE = "rent"


def current_scene(db):
    row = db.execute("SELECT value FROM settings WHERE key='scene'").fetchone()
    key = row["value"] if row and row["value"] in SCENES else DEFAULT_SCENE
    return key, SCENES[key]


def seed(db, scene_key=None):
    """第一次跑或按『重設資料』時用。日期都用相對今天算，所以任何一天打開都合理。"""
    if scene_key is None:
        scene_key, _ = current_scene(db)
    scene = SCENES.get(scene_key, SCENES[DEFAULT_SCENE])
    for t in ["group_messages", "notifications", "sensor_log", "foods", "members", "sensor", "settings"]:
        db.execute(f"DELETE FROM {t}")
    db.execute("INSERT INTO settings(key, value) VALUES('day_offset', '0')")
    db.execute("INSERT INTO settings(key, value) VALUES('scene', ?)", (scene_key,))

    m = scene["members"]  # m[0] 是「我」
    ids = {}
    for n in m:
        cur = db.execute("INSERT INTO members(name) VALUES(?)", (n,))
        ids[n] = cur.lastrowid

    t = real_today()

    def d(n):
        return (t + timedelta(days=n)).isoformat()

    # (擁有者, 名稱, 分類, 放入日, 到期日)  到期日依分類建議天數或包裝標示
    # (擁有者, 名稱, 分類, 放入日, 到期日, 冷藏或冷凍)
    foods = [
        (m[0], "優酪乳 400ml", "乳製品", d(0), d(3), "fridge"),
        (m[1], "滷肉便當", "熟食／便當", d(-2), d(1), "fridge"),
        (m[2], "青江菜", "葉菜類", d(-7), d(-2), "fridge"),
        (m[3], "雞蛋 10 入", "蛋", d(-3), d(12), "fridge"),
        (m[0], "柳橙汁（開封）", "飲品（開封）", d(-2), d(1), "fridge"),
        (m[2], "起司片", "乳製品", d(-1), d(20), "fridge"),
        (m[3], "冷凍水餃", "冷凍食品", d(-10), d(48), "freezer"),
        (m[1], "蘋果 4 顆", "水果", d(-1), d(6), "fridge"),
        (m[0], "雞胸肉 2 片", "生肉／海鮮", d(-20), d(100), "freezer"),
        (m[2], "冰淇淋", "冷凍食品", d(-30), d(2), "freezer"),
    ]
    if scene_key == "office":
        foods[2] = (m[2], "會議剩的蛋糕", "熟食／便當", d(-5), d(-2), "fridge")
        foods[7] = (m[1], "鮮奶（泡咖啡用）", "乳製品", d(-1), d(6), "fridge")
    elif scene_key == "club":
        foods[2] = (m[2], "社課剩的披薩", "熟食／便當", d(-5), d(-2), "fridge")
    elif scene_key == "lab":
        foods[7] = (m[1], "能量飲料 6 罐", "飲品（開封）", d(-1), d(30), "fridge")
    for owner, name, cat, p, e, zone in foods:
        db.execute(
            "INSERT INTO foods(owner_id, name, category, put_in, expires, zone) VALUES(?,?,?,?,?,?)",
            (ids[owner], name, cat, p, e, zone),
        )

    ts = now().isoformat(timespec="seconds")
    db.execute(
        "INSERT INTO sensor(id, door, door_changed_at, temp, updated_at, temp_freezer) VALUES(1,'closed',?,4.0,?,-18.0)",
        (ts, ts),
    )
    db.execute("INSERT INTO sensor_log(at, event, level) VALUES(?,?,?)", (ts, "開始記錄，冷藏 4.0°C／冷凍 -18.0°C", "ok"))

    # 前幾天的對話，讓群組看起來有人在用
    def at(days_ago, hhmm):
        h, mi = hhmm.split(":")
        return (now() - timedelta(days=days_ago)).replace(hour=int(h), minute=int(mi), second=0).isoformat(timespec="seconds")

    f_expired = foods[2][1]
    history = [
        ("bot", scene["intro"], "info", at(7, "20:10")),
        (m[3], f"{foods[6][1]}是我的，誰想吃可以自己煮，記得跟我講一聲", None, at(7, "20:14")),
        (m[2], "好～", None, at(7, "20:15")),
        (m[1], f"{foods[1][1]}放第二層，是我明天的午餐，不要拿錯", None, at(2, "22:31")),
        (m[0], f"{foods[4][1]}開了，我喝不完，大家可以喝", None, at(2, "22:40")),
        (m[3], "讚", None, at(2, "22:41")),
        ("bot", f"有 1 樣東西快到期了：\n・{m[2]}的{f_expired}（明天）\n是誰的自己記得處理喔。", "soon", at(3, "09:00")),
        (m[2], "我知道，這兩天處理", None, at(3, "12:05")),
        (m[1], "欸誰昨天拿了我的蛋", None, at(1, "19:20")),
        (m[3], "那個是我的蛋啦，你的在門邊那盒", None, at(1, "19:22")),
        (m[1], "喔喔抱歉", None, at(1, "19:22")),
        (m[0], "所以才要登記啊", None, at(1, "19:25")),
    ]
    db.executemany("INSERT INTO group_messages(sender, text, tag, created_at) VALUES(?,?,?,?)", history)
    db.commit()


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.executescript(SCHEMA)
    # 舊版資料庫補欄位（第一版沒有冷凍）
    cols = {r[1] for r in db.execute("PRAGMA table_info(foods)")}
    if "zone" not in cols:
        db.execute("ALTER TABLE foods ADD COLUMN zone TEXT NOT NULL DEFAULT 'fridge'")
    scols = {r[1] for r in db.execute("PRAGMA table_info(sensor)")}
    if "temp_freezer" not in scols:
        db.execute("ALTER TABLE sensor ADD COLUMN temp_freezer REAL NOT NULL DEFAULT -18.0")
        db.execute("ALTER TABLE sensor ADD COLUMN alert_freezer INTEGER NOT NULL DEFAULT 0")
    has = db.execute("SELECT COUNT(*) FROM members").fetchone()[0]
    if not has:
        db.row_factory = sqlite3.Row
        seed(db)
    db.commit()
    db.close()


# ---- 核心判斷 ------------------------------------------------------------
def days_left(expires: str, today: date) -> int:
    return (date.fromisoformat(expires) - today).days


def food_status(dl: int, remind_days: int = RULE_DEFAULTS["remind_days"]) -> str:
    if dl < 0:
        return "expired"
    if dl <= remind_days:
        return "soon"
    return "ok"


def add_notification(db, target, kind, title, body, member_id=None, food_id=None, dedupe_key=None):
    ts = now().isoformat(timespec="seconds")
    try:
        db.execute(
            "INSERT INTO notifications(target, member_id, kind, title, body, food_id, dedupe_key, created_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (target, member_id, kind, title, body, food_id, dedupe_key, ts),
        )
        return True
    except sqlite3.IntegrityError:
        return False  # 今天已經發過


def post_group(db, text, tag=None, sender="bot", delay=0):
    """delay 秒後才會出現在群組，用來模擬室友過幾秒才回話。"""
    db.execute(
        "INSERT INTO group_messages(sender, text, tag, created_at) VALUES(?,?,?,?)",
        (sender, text, tag, (now() + timedelta(seconds=delay)).isoformat(timespec="seconds")),
    )


def run_checks(db):
    """每次讀資料前跑一次：算到期、檢查感測器，該提醒的就提醒。"""
    _, scene = current_scene(db)
    here = scene["here"]
    members = scene["members"]
    today, _ = sim_today(db)
    rules = get_rules(db)
    rows = db.execute(
        "SELECT f.*, m.name AS owner FROM foods f JOIN members m ON m.id=f.owner_id WHERE f.status='in'"
    ).fetchall()

    soon_list, expired_list = [], []
    for f in rows:
        dl = days_left(f["expires"], today)
        st = food_status(dl, rules["remind_days"])
        if st == "soon":
            when = "今天" if dl == 0 else ("明天" if dl == 1 else f"{dl} 天後")
            add_notification(
                db, "member", "soon",
                f"{f['name']} {when}到期",
                f"{f['owner']}，你 {f['put_in'][5:].replace('-', '/')} 放的{f['name']} {f['expires'][5:].replace('-', '/')} 到期，記得吃掉。",
                member_id=f["owner_id"], food_id=f["id"],
                dedupe_key=f"soon:{f['id']}:{today.isoformat()}",
            )
            soon_list.append(f)
        elif st == "expired":
            add_notification(
                db, "member", "expired",
                f"{f['name']}已經過期 {-dl} 天",
                f"{f['owner']}，{f['name']}過期了，有空處理一下，放著會有味道。",
                member_id=f["owner_id"], food_id=f["id"],
                dedupe_key=f"expired:{f['id']}:{today.isoformat()}",
            )
            expired_list.append((f, -dl))

    # 群組：一天只彙整一次
    if soon_list:
        key = f"gsoon:{today.isoformat()}"
        lines = "\n".join(f"・{f['owner']}的{f['name']}（{'今天' if days_left(f['expires'], today)==0 else '明天' if days_left(f['expires'], today)==1 else str(days_left(f['expires'], today))+' 天後'}）" for f in soon_list)
        if add_notification(db, "group", "soon", f"有 {len(soon_list)} 樣東西快到期", lines, dedupe_key=key):
            post_group(db, f"有 {len(soon_list)} 樣東西快到期了：\n{lines}\n是誰的自己記得處理喔。", "soon")
    if expired_list:
        key = f"gexp:{today.isoformat()}"
        lines = "\n".join(f"・{f['owner']}的{f['name']}（過期 {n} 天）" for f, n in expired_list)
        if add_notification(db, "group", "expired", f"有 {len(expired_list)} 樣東西過期沒處理", lines, dedupe_key=key):
            post_group(db, f"冰箱裡有 {len(expired_list)} 樣東西已經過期：\n{lines}\n主人不在的話，看到的人幫忙看一下要不要丟。", "expired")
            # Demo 用：讓東西的主人接一句話，群組才不會只有機器人在講
            for f, _ in expired_list[:1]:
                post_group(db, "看到了，今天回去處理", sender=f["owner"], delay=3)

    # 感測器
    s = db.execute("SELECT * FROM sensor WHERE id=1").fetchone()
    if s:
        ts = now().isoformat(timespec="seconds")
        if s["door"] == "open":
            opened = datetime.fromisoformat(s["door_changed_at"])
            secs = int((now() - opened).total_seconds())
            if secs > rules["door_open_limit"] and not s["alert_door"]:
                mins = max(1, secs // 60)
                add_notification(db, "group", "door", "冰箱門沒關好", f"門開了超過 {mins} 分鐘，{here}的人去看一下。",
                                 dedupe_key=f"door:{s['door_changed_at']}")
                post_group(db, f"冰箱門開超過 {mins} 分鐘了，現在 {s['temp']:.1f}°C。誰{here}幫忙關一下。", "door")
                post_group(db, f"我{here}，去看", sender=members[3], delay=3)
                db.execute("INSERT INTO sensor_log(at, event, level) VALUES(?,?,?)", (ts, f"門開超過 {mins} 分鐘", "bad"))
                db.execute("UPDATE sensor SET alert_door=1 WHERE id=1")
        if s["temp"] > rules["temp_max"] and not s["alert_temp"]:
            add_notification(db, "group", "temp", "冷藏溫度偏高", f"冷藏現在 {s['temp']:.1f}°C，超過 {rules['temp_max']:.0f}°C 了，這樣東西會壞。",
                             dedupe_key=f"temp:{s['updated_at']}")
            post_group(db, f"冷藏現在 {s['temp']:.1f}°C，超過 {rules['temp_max']:.0f}°C 了。看一下是門沒關好還是冰箱壞了。", "temp")
            db.execute("INSERT INTO sensor_log(at, event, level) VALUES(?,?,?)", (ts, f"冷藏 {s['temp']:.1f}°C 超標", "bad"))
            db.execute("UPDATE sensor SET alert_temp=1 WHERE id=1")
        if s["temp_freezer"] > rules["freezer_max"] and not s["alert_freezer"]:
            add_notification(db, "group", "temp", "冷凍庫溫度回升", f"冷凍現在 {s['temp_freezer']:.1f}°C，應該要在 -18°C 以下，冷凍的東西會開始退冰。",
                             dedupe_key=f"ftemp:{s['updated_at']}")
            post_group(db, f"冷凍庫現在 {s['temp_freezer']:.1f}°C，正常要 -18°C 以下。水餃、肉會退冰，{here}的人看一下冷凍門有沒有關好。", "temp")
            db.execute("INSERT INTO sensor_log(at, event, level) VALUES(?,?,?)", (ts, f"冷凍 {s['temp_freezer']:.1f}°C 回升", "bad"))
            db.execute("UPDATE sensor SET alert_freezer=1 WHERE id=1")
    db.commit()


# ---- API -----------------------------------------------------------------
def food_row(f, today, rules=None):
    rules = rules or RULE_DEFAULTS
    dl = days_left(f["expires"], today)
    return {
        "id": f["id"], "owner_id": f["owner_id"], "owner": f["owner"],
        "name": f["name"], "category": f["category"], "zone": f["zone"],
        "put_in": f["put_in"], "expires": f["expires"],
        "days_left": dl, "status": food_status(dl, rules["remind_days"]),
    }


@app.get("/api/state")
def api_state():
    db = get_db()
    run_checks(db)
    today, offset = sim_today(db)
    rules = get_rules(db)
    members = [dict(r) for r in db.execute("SELECT * FROM members ORDER BY id")]
    foods = [food_row(f, today, rules) for f in db.execute(
        "SELECT f.*, m.name AS owner FROM foods f JOIN members m ON m.id=f.owner_id WHERE f.status='in' ORDER BY f.expires"
    )]
    notes = [dict(r) for r in db.execute("SELECT * FROM notifications ORDER BY id DESC LIMIT 60")]
    nowts = now().isoformat(timespec="seconds")
    msgs = [dict(r) for r in db.execute(
        "SELECT * FROM group_messages WHERE created_at <= ? ORDER BY created_at DESC, id DESC LIMIT 40", (nowts,))][::-1]
    pending = db.execute("SELECT COUNT(*) FROM group_messages WHERE created_at > ?", (nowts,)).fetchone()[0]
    scene_key, scene = current_scene(db)
    s = dict(db.execute("SELECT * FROM sensor WHERE id=1").fetchone())
    s["door_open_secs"] = int((now() - datetime.fromisoformat(s["door_changed_at"])).total_seconds()) if s["door"] == "open" else 0
    log = [dict(r) for r in db.execute("SELECT * FROM sensor_log ORDER BY id DESC LIMIT 8")]
    counts = {"ok": 0, "soon": 0, "expired": 0}
    for f in foods:
        counts[f["status"]] += 1
    return jsonify({
        "today": today.isoformat(), "real_today": real_today().isoformat(), "day_offset": offset,
        "members": members, "foods": foods, "counts": counts,
        "notifications": notes, "group_messages": msgs, "pending_messages": pending,
        "scene": {"key": scene_key, "label": scene["label"], "space": scene["space"], "here": scene["here"]},
        "scenes": [{"key": k, "label": v["label"], "space": v["space"]} for k, v in SCENES.items()],
        "sensor": s, "sensor_log": log,
        "rules": rules, "rule_defaults": RULE_DEFAULTS, "rule_range": RULE_RANGE, "qr_ready": segno is not None,
        "category_days": CATEGORY_DAYS, "freezer_days": FREEZER_DAYS,
    })


@app.post("/api/foods")
def api_add_food():
    db = get_db()
    data = body()
    try:
        owner_id = int(data["owner_id"])
        name = clean_text(data["name"], 40)
        category = str(data.get("category") or "其他")
        if category not in CATEGORY_DAYS:
            category = "其他"
        zone = "freezer" if data.get("zone") == "freezer" else "fridge"
        put_in = date.fromisoformat(data["put_in"])
        expires = date.fromisoformat(data["expires"])
    except (KeyError, ValueError, TypeError, OverflowError):
        return jsonify({"error": "名稱和日期要填齊。"}), 400
    if not name:
        return jsonify({"error": "沒打名稱。"}), 400
    if expires < put_in:
        return jsonify({"error": "到期日比放入日還早，日期是不是選錯了？"}), 400
    owner_row = db.execute("SELECT name FROM members WHERE id=?", (owner_id,)).fetchone()
    if not owner_row:
        return jsonify({"error": "這個空間沒有這個人。"}), 400
    cur = db.execute(
        "INSERT INTO foods(owner_id, name, category, put_in, expires, zone) VALUES(?,?,?,?,?,?)",
        (owner_id, name, category, put_in.isoformat(), expires.isoformat(), zone),
    )
    owner = owner_row["name"]
    add_notification(db, "member", "info", f"{name}登記好了",
                     f"{expires.strftime('%m/%d')} 到期，前 {get_rules(db)['remind_days']} 天會提醒你。",
                     member_id=owner_id, food_id=cur.lastrowid)
    db.commit()
    return jsonify({"ok": True, "id": cur.lastrowid, "owner": owner})


@app.post("/api/foods/<int:fid>/done")
def api_food_done(fid):
    db = get_db()
    f = db.execute("SELECT f.*, m.name AS owner FROM foods f JOIN members m ON m.id=f.owner_id WHERE f.id=?", (fid,)).fetchone()
    if not f:
        return jsonify({"error": "找不到這筆"}), 404
    action = body().get("action", "eaten")
    db.execute("UPDATE foods SET status='done' WHERE id=?", (fid,))
    today, _ = sim_today(db)
    if days_left(f["expires"], today) < 0:
        post_group(db, f"{f['owner']}把過期的{f['name']}清掉了。", "recovered")
    db.commit()
    return jsonify({"ok": True, "action": action})


@app.post("/api/foods/<int:fid>/snooze")
def api_food_snooze(fid):
    db = get_db()
    f = db.execute("SELECT * FROM foods WHERE id=?", (fid,)).fetchone()
    if not f:
        return jsonify({"error": "找不到這筆"}), 404
    new_exp = (date.fromisoformat(f["expires"]) + timedelta(days=1)).isoformat()
    db.execute("UPDATE foods SET expires=? WHERE id=?", (new_exp, fid))
    db.commit()
    return jsonify({"ok": True, "expires": new_exp})


@app.post("/api/notifications/read")
def api_notes_read():
    db = get_db()
    data = body()
    try:
        mid = int(data.get("member_id") or 0)
    except (TypeError, ValueError, OverflowError):
        mid = 0
    if mid:
        db.execute("UPDATE notifications SET read=1 WHERE target='member' AND member_id=?", (mid,))
    db.commit()
    return jsonify({"ok": True})


@app.post("/api/sensor")
def api_sensor():
    """實際版本由 ESP32 定時 POST；示範時由網頁按鈕送同樣格式。"""
    db = get_db()
    data = body()
    s = db.execute("SELECT * FROM sensor WHERE id=1").fetchone()
    rules = get_rules(db)
    TEMP_MAX, FREEZER_MAX = rules["temp_max"], rules["freezer_max"]
    ts = now().isoformat(timespec="seconds")
    door = data.get("door", s["door"])
    if door not in ("open", "closed"):
        return jsonify({"error": "door 只能是 open 或 closed"}), 400

    def num(key, cur, lo, hi):
        try:
            v = float(data.get(key, cur))
        except (TypeError, ValueError, OverflowError):
            return None
        return v if math.isfinite(v) and lo <= v <= hi else None

    temp = num("temp", s["temp"], -40, 60)
    tf = num("temp_freezer", s["temp_freezer"], -40, 60)
    opened_for = num("opened_for", 0, 0, 86400)
    if temp is None or tf is None or opened_for is None:
        return jsonify({"error": "溫度要在 -40 到 60 之間，opened_for 要在 0 到 86400 秒之間"}), 400
    opened_for = int(opened_for)  # 示範用：直接假裝門已經開了 N 秒

    door_changed_at = s["door_changed_at"]
    alert_door = s["alert_door"]
    if door != s["door"] or opened_for:
        door_changed_at = (now() - timedelta(seconds=opened_for)).isoformat(timespec="seconds")
        alert_door = 0
        if door == "closed":
            db.execute("INSERT INTO sensor_log(at, event, level) VALUES(?,?,?)", (ts, "門已關上", "ok"))
            if s["door"] == "open" and s["alert_door"]:
                post_group(db, f"門關好了，冷藏 {temp:.1f}°C，沒事了。", "recovered")
        else:
            db.execute("INSERT INTO sensor_log(at, event, level) VALUES(?,?,?)", (ts, "門打開", "warn" if opened_for else "ok"))

    alert_temp = s["alert_temp"]
    if temp <= TEMP_MAX and s["temp"] > TEMP_MAX:
        alert_temp = 0
        db.execute("INSERT INTO sensor_log(at, event, level) VALUES(?,?,?)", (ts, f"冷藏回到 {temp:.1f}°C", "ok"))
        if s["alert_temp"]:
            post_group(db, f"冷藏回到 {temp:.1f}°C 了。", "recovered")
    elif temp != s["temp"] and temp <= TEMP_MAX:
        db.execute("INSERT INTO sensor_log(at, event, level) VALUES(?,?,?)", (ts, f"冷藏 {temp:.1f}°C", "ok"))

    alert_freezer = s["alert_freezer"]
    if tf <= FREEZER_MAX and s["temp_freezer"] > FREEZER_MAX:
        alert_freezer = 0
        db.execute("INSERT INTO sensor_log(at, event, level) VALUES(?,?,?)", (ts, f"冷凍回到 {tf:.1f}°C", "ok"))
        if s["alert_freezer"]:
            post_group(db, f"冷凍回到 {tf:.1f}°C 了。", "recovered")
    elif tf != s["temp_freezer"] and tf <= FREEZER_MAX:
        db.execute("INSERT INTO sensor_log(at, event, level) VALUES(?,?,?)", (ts, f"冷凍 {tf:.1f}°C", "ok"))

    db.execute(
        "UPDATE sensor SET door=?, door_changed_at=?, temp=?, temp_freezer=?, updated_at=?, alert_door=?, alert_temp=?, alert_freezer=? WHERE id=1",
        (door, door_changed_at, temp, tf, ts, alert_door, alert_temp, alert_freezer),
    )
    db.commit()
    run_checks(db)
    return jsonify({"ok": True})


def pick(seq, text, k=1):
    """用文字內容決定選誰，同一句話每次都同樣的人回，比較像真的。"""
    i = sum(ord(c) for c in text)
    out = []
    for n in range(k):
        out.append(seq[(i + n) % len(seq)])
    return out


# 常見食物說法 → 分類。訊息裡提到「牛奶」但冰箱裡沒有牛奶時，用這個判斷在講哪類東西
FOOD_WORDS = {
    "牛奶": "乳製品", "鮮奶": "乳製品", "優格": "乳製品", "優酪乳": "乳製品", "起司": "乳製品", "奶": "乳製品",
    "便當": "熟食／便當", "剩菜": "熟食／便當", "滷味": "熟食／便當", "披薩": "熟食／便當", "蛋糕": "熟食／便當",
    "飲料": "飲品（開封）", "果汁": "飲品（開封）", "可樂": "飲品（開封）", "茶": "飲品（開封）", "啤酒": "飲品（開封）",
    "蛋": "蛋", "青菜": "葉菜類", "菜": "葉菜類", "水果": "水果", "蘋果": "水果", "香蕉": "水果",
    "肉": "生肉／海鮮", "魚": "生肉／海鮮", "豆腐": "豆腐／豆製品", "水餃": "冷凍食品", "冰淇淋": "冷凍食品",
}


def has(text, *words):
    return any(w in text for w in words)


def roommate_replies(db, sender, text, scene):
    """Demo 用：看訊息內容和冰箱現況，讓其他成員回幾句。回傳 [(誰, 說什麼, 幾秒後)]。
    不是 AI，是關鍵字規則；會看冰箱裡實際有什麼、誰的、過期沒，所以回的話會對得上。"""
    others = [n for n in scene["members"] if n != sender]
    here = scene["here"]
    replies = []
    rules = get_rules(db)
    today, _ = sim_today(db)

    # 合租、宿舍講「回去」，系辦、社辦、實驗室講「過去」
    back = "回去" if scene["label"] in ("校外合租", "學生宿舍") else "過去"

    def say(who, what, delay):
        # 講到自己的東西說「我的」，講到發話人的說「你的」
        what = what.replace(f"{who}的", "我的").replace(f"{sender}的", "你的").replace("回去", back)
        replies.append((who, what, delay))

    def short(name):
        return name.split("（")[0].split(" ")[0]

    # ---- 冰箱現況 ----
    foods = [dict(r) for r in db.execute(
        "SELECT f.*, m.name AS owner FROM foods f JOIN members m ON m.id=f.owner_id WHERE f.status='in' ORDER BY f.expires")]
    for f in foods:
        f["dl"] = days_left(f["expires"], today)
    expired = [f for f in foods if f["dl"] < 0]
    soon = [f for f in foods if 0 <= f["dl"] <= rules["remind_days"]]
    sensor = db.execute("SELECT * FROM sensor WHERE id=1").fetchone()
    door_open = sensor and sensor["door"] == "open"

    # ---- 這句話在對誰講、在講哪樣東西 ----
    target = next((n for n in others if n in text), None)          # 點名某個室友
    first = [target] + [n for n in others if n != target] if target else list(others)
    if len(first) == 1:
        first = first * 2

    buying = has(text, "團購", "買", "訂", "外送")
    hit = next((f for f in foods if short(f["name"]) and short(f["name"]) in text), None)
    if buying and not has(text, "誰的", "可以吃", "可以喝"):
        hit = None  # 在講要買東西，不是在講冰箱裡那個
    elif hit is None:  # 沒直接講到名字，看有沒有講到某類東西（牛奶 → 乳製品）
        for w, cat in sorted(FOOD_WORDS.items(), key=lambda kv: -len(kv[0])):
            if w in text:
                named = [f for f in foods if w in f["name"]]
                if named:  # 「便當」其實就是在講「滷肉便當」
                    hit = named[0]
                    break
                same = [f for f in foods if f["category"] == cat]
                if same:
                    f = same[0]
                    whose = "你的" if f["owner"] == sender else f"{f['owner']}的"
                    dl = f["dl"]
                    when = "今天到期" if dl == 0 else ("明天到期" if dl == 1 else (f"過期 {-dl} 天了" if dl < 0 else f"還有 {dl} 天"))
                    if has(text, "有沒有", "還有", "有嗎", "嗎", "?", "？"):
                        say(first[0], f"{w}沒有欸，只有{whose}{f['name']}，{when}", 2)
                    else:
                        say(first[0], f"{w}喔，冰箱裡只有{whose}{f['name']}，{when}", 2)
                    if f["owner"] in others and f["owner"] != first[0]:
                        say(f["owner"], "要的話跟我說一聲", 5)
                    return replies
                else:
                    # 冰箱裡沒這類東西
                    if has(text, "有沒有", "還有", "有嗎", "剩", "嗎"):
                        say(first[0], f"冰箱沒{w}了欸，上次那個喝完了", 2)
                        say(first[1], "要買的話我可以去，順便買我的", 5)
                    else:
                        say(first[0], f"冰箱裡現在沒有{w}喔，要買嗎？", 2)
                    return replies
                break

    asking = has(text, "?", "？", "嗎", "誰", "有沒有", "多久", "幾天", "哪")
    is_mine = hit is not None and hit["owner"] == sender
    owner = hit["owner"] if hit else None
    others_not_owner = [n for n in first if n != owner]

    # ---- 1) 講到某樣東西 ----
    if hit:
        n = hit["name"]
        dl = hit["dl"]
        when = "今天到期" if dl == 0 else ("明天到期" if dl == 1 else (f"過期 {-dl} 天了" if dl < 0 else f"還有 {dl} 天"))
        if is_mine:
            if has(text, "不要動", "別動", "不要吃", "不要喝", "別吃", "別喝", "不准"):
                say(first[0], f"好啦，不會動你的{short(n)}", 2)
                say(first[1], "有登記名字就不會拿錯了啦", 5)
            elif has(text, "吃掉了", "喝完了", "吃完了", "喝掉了", "丟了", "丟掉了", "處理了", "清掉了"):
                say(first[0], "讚，記得在 App 按一下，清單才會少一樣", 2)
            elif has(text, "可以吃", "可以喝", "大家", "分", "拿去", "要不要", "有人要", "送", "給"):
                say(first[0], f"要！{n}我晚點拿一點", 2)
                say(first[1], "我也要，留我一份", 5)
            elif has(text, "誰", "不見", "少", "被", "偷"):
                say(first[0], "不是我，我沒碰", 2)
                say(first[1], f"我昨天拿了一點{short(n)}，以為是公用的，抱歉，我補給你", 5)
            elif dl < 0:
                say(first[0], f"對，{n}{when}，快處理一下，有點味道", 2)
            elif has(text, "多久", "幾天", "還能", "還可以", "到期", "過期", "壞"):
                zone = "冷凍" if hit["zone"] == "freezer" else "冷藏"
                say(first[0], f"App 上寫{n}放{zone}，{when}", 2)
                if dl > rules["remind_days"]:
                    say(first[1], "還久啦，快到期它會提醒" if zone == "冷藏" else "冷凍的本來就放比較久，不用急", 5)
                else:
                    say(first[1], "差不多該吃了", 5)
            elif has(text, "忘", "沒吃", "還沒"):
                say(first[0], f"{n}{when}，不然週末一起吃掉", 2)
            else:
                say(first[0], "好喔", 2)
        else:
            if has(text, "幫你丟", "我幫", "我丟", "丟了", "丟掉了", "幫忙丟", "清掉了"):
                say(owner, f"好，謝啦，{short(n)}那個我一直忘記，欠你一杯飲料", 2)
            elif has(text, "借", "拿一", "用一", "吃一", "喝一", "給我", "分我") or (has(text, "可以", "能", "能不能") and has(text, "吃", "喝", "煮", "用", "拿")):
                if dl < 0:
                    say(owner, f"那個{when}，不要吃！我今天回去丟", 2)
                elif dl <= rules["remind_days"]:
                    say(owner, f"可以啊，{n}{when}，幫我解決剛好", 2)
                else:
                    say(owner, f"可以，留一點給我就好", 2)
            elif has(text, "誰的", "誰放", "是誰", "哪位"):
                say(owner, f"{n}我的", 2)
                if dl < 0:
                    say(owner, "過期了齁，抱歉，今天回去丟", 4)
                    say(others_not_owner[0], "快點，已經有味道了", 6)
                elif dl <= rules["remind_days"]:
                    say(owner, f"{when}，這兩天會吃掉", 4)
                else:
                    say(owner, f"{when}，還沒壞啦", 4)
            elif has(text, "丟", "清", "過期", "壞"):
                if dl < 0:
                    say(owner, f"抱歉抱歉，{n}是我的，今天回去丟", 2)
                    say(others_not_owner[0], f"{sender}你{here}的話順手丟也行，我回去請你喝飲料", 5)
                else:
                    say(owner, f"{n}{when}，還沒過期，先別丟", 2)
            elif has(text, "吃掉", "喝掉", "吃完", "喝完", "處理", "要吃", "快吃", "記得", "到期", "提醒"):
                say(owner, "過期了喔？抱歉，今天回去丟" if dl < 0 else "知道了，今天就吃掉，謝謝提醒", 2)
            elif asking:
                say(owner, f"{n}是我的，{when}", 2)
            else:
                say(owner, f"{short(n)}那個是我的，{when}，有需要跟我說", 2)
        return replies

    # ---- 2) 沒講到特定東西，但跟冰箱裡的東西有關 ----
    offer = [f for f in soon if f["owner"] in others]          # 別人快到期的，可以請我吃
    if has(text, "幫你丟", "幫忙丟", "我丟了", "我丟掉", "我清掉", "丟掉了") and not has(text, "嗎", "?", "？"):
        if expired and expired[0]["owner"] in others:
            say(expired[0]["owner"], f"是我的{expired[0]['name']}嗎？謝啦，下次我請", 2)
        else:
            say(first[0], "讚，謝謝", 2)
    elif has(text, "餓", "有什麼可以吃", "有什麼吃的", "吃什麼", "有東西吃", "可以吃什麼"):
        if offer:
            f = offer[0]
            say(f["owner"], f"我的{f['name']}" + ("今天" if f["dl"] == 0 else "明天" if f["dl"] == 1 else f"再 {f['dl']} 天") + "到期，你吃掉吧", 2)
            say([x for x in first if x != f["owner"]][0], "其他的先問主人，App 上都有寫誰的", 5)
        else:
            say(first[0], "冰箱裡的都還沒要到期，先問主人；不然一起叫外送？", 2)
    elif has(text, "冰箱裡有什麼", "冰箱有什麼", "有哪些", "還有什麼", "剩什麼", "幾樣"):
        say(first[0], f"現在 {len(foods)} 樣，{len(soon)} 樣快到期、{len(expired)} 樣過期了，App 清單都有", 2)
        if expired:
            ex = expired[0]
            say(first[1], f"過期的是{ex['owner']}的{ex['name']}" + ("，今天回去丟" if ex["owner"] == first[1] else ""), 5)
    elif has(text, "我買了", "買了", "我放了", "放進", "放冰箱", "剛放", "放了"):
        say(first[0], "有登記嗎？沒登記到時候不知道是誰的", 2)
        say(first[1], "記得選冷藏還是冷凍，天數差很多", 5)
    elif has(text, "吃掉了", "喝完了", "吃完了", "清掉了", "處理好了", "弄好了", "關好了", "關了", "丟了"):
        say(first[0], "讚，謝啦", 2)
    elif has(text, "幾點", "什麼時候") and has(text, "回", "來", "到"):
        say(first[0], "我大概九點回去", 2)
        say(first[1], "我今天比較晚，不用等我", 5)

    # ---- 3) 冰箱狀態 ----
    elif has(text, "冰箱") and has(text, "壞", "故障", "怪怪", "有問題", "正常", "還好嗎"):
        bad_t = sensor and (sensor["temp"] > rules["temp_max"] or sensor["temp_freezer"] > rules["freezer_max"])
        if door_open:
            say(first[0], "App 顯示門還開著，應該是沒關好，不是壞掉", 2)
            say(first[1], f"我{here}，去關", 5)
        elif bad_t:
            say(first[0], f"App 上冷藏 {sensor['temp']:.1f}°C、冷凍 {sensor['temp_freezer']:.1f}°C，真的偏高", 2)
            say(first[1], "先不要一直開門，等一下沒降再報修", 5)
        else:
            say(first[0], f"看 App 是正常的，冷藏 {sensor['temp']:.1f}°C、冷凍 {sensor['temp_freezer']:.1f}°C，門也關著", 2)
    elif has(text, "門") and has(text, "關", "開", "沒"):
        if door_open:
            say(first[0], f"剛剛是我拿東西，可能沒關緊，抱歉", 2)
            say(first[1], f"我{here}，去關", 4)
        else:
            say(first[0], "現在 App 上顯示關著的，應該是剛剛有人關了", 2)
            say(first[1], "下次拿完確認一下，門磁會叫", 5)
    elif has(text, "溫度", "不冷", "不夠冷", "沒在冰", "退冰", "融", "太熱", "變溫"):
        hot = sensor and (sensor["temp"] > rules["temp_max"] or sensor["temp_freezer"] > rules["freezer_max"])
        if hot:
            say(first[0], f"對，App 顯示冷藏 {sensor['temp']:.1f}°C，是不是門沒關好？", 2)
            say(first[1], f"我等等{here}看，不行就報修", 5)
        else:
            say(first[0], f"現在冷藏 {sensor['temp']:.1f}°C，正常啊，你是不是剛拿出來的", 2)
    elif has(text, "聲音", "吵", "漏水", "報修", "結冰", "結霜", "一直響", "怪聲"):
        say(first[0], "之前也有一次，拔插頭重開就好了", 2)
        say(first[1], "再不行我問房東" if scene["label"] == "校外合租" else "再不行我去報修", 5)
    elif has(text, "味道", "臭", "酸掉", "發霉", "怪怪的"):
        if expired:
            f = expired[0]
            say(first[0], f"應該是{f['owner']}的{f['name']}，App 寫過期 {-f['dl']} 天了", 2)
            if f["owner"] in others:
                say(f["owner"], "……是我的，今天回去丟，抱歉", 5)
            else:
                say(first[1], f"{sender}那是你的欸，快處理", 5)
        else:
            say(first[0], "App 上沒有過期的，可能是誰沒包好", 2)
            say(first[1], "我回去聞一下", 4)

    # ---- 3) 一起做事 ----
    elif has(text, "清冰箱", "大掃除", "整理", "清一下", "清一清", "清理"):
        if expired:
            say(first[0], f"好啊，順便把{expired[0]['owner']}的{expired[0]['name']}丟了", 2)
        else:
            say(first[0], "好啊，週末一起？", 2)
        say(first[1], "週六下午我可以", 5)
    elif has(text, "團購", "一起買", "要不要買", "買", "+1", "＋1", "訂", "叫外送", "外送"):
        say(first[0], "我 +1", 2)
        want = "牛奶" if not any(f["category"] == "乳製品" for f in foods) else "雞蛋"
        say(first[1], f"幫我帶{want}，記得回來登記", 4)
    elif has(text, "滿", "沒位置", "塞", "放不下", "空間"):
        mine_soon = [f for f in soon + expired if f["owner"] in others]
        if mine_soon:
            f = mine_soon[0]
            say(f["owner"], f"我的{f['name']}今天會吃掉，先把空間讓出來", 2)
        else:
            say(first[0], "我的便當今天會吃掉", 2)
        say(first[1], "冷凍還有位置，可以先塞那邊", 5)
    elif has(text, "煮", "一起吃", "晚餐", "宵夜", "火鍋"):
        say(first[0], "好欸，幾點？", 2)
        if soon:
            s0 = soon[0]
            say(first[1], f"把{s0['owner']}的{s0['name']}一起用掉，" + ("今天到期" if s0["dl"] == 0 else "明天到期" if s0["dl"] == 1 else f"再 {s0['dl']} 天到期"), 5)
        else:
            say(first[1], "我帶飲料", 5)

    # ---- 4) 關於這個 App / 提醒 ----
    elif has(text, "登記", "App", "app", "APP", "網頁", "掃", "QR", "標籤"):
        say(first[0], "我都有登記啦，掃我的貼紙就好", 2)
        say(first[1], "我有時候會忘，還好它會提醒", 5)
    elif has(text, "提醒", "通知", "到期", "快過期", "過期"):
        if has(text, "誰") and expired:
            say(first[0], "過期的是" + "、".join(f"{f['owner']}的{f['name']}" for f in expired[:2]), 2)
        elif expired or soon:
            names_ = "、".join(f"{f['owner']}的{f['name']}" for f in (expired + soon)[:2])
            say(first[0], f"對，現在清單上 {names_} 要處理", 2)
        else:
            say(first[0], "現在都沒有快到期的，不錯", 2)

    # ---- 5) 社交 ----
    elif has(text, "謝", "感謝", "辛苦", "太好了", "讚"):
        say(first[0], "不會～", 2)
    elif has(text, "抱歉", "對不起", "不好意思", "sorry"):
        say(first[0], "沒事啦，下次記得就好", 2)
    elif has(text, "早安", "早", "晚安", "哈囉", "hi", "Hi", "嗨", "安安"):
        say(first[0], f"早～" if has(text, "早") else "嗨", 2)
        if soon:
            s0 = soon[0]
            who2 = next(x for x in first[::-1] if x != s0["owner"])
            call = "你" if s0["owner"] == sender else s0["owner"]
            say(who2, f"對了，{call}那個{s0['name']}{'今天' if s0['dl'] == 0 else '快'}到期囉", 5)
    elif has(text, "哈哈", "XD", "笑死", "哈"):
        say(first[0], "哈哈哈", 2)
    elif has(text, "在嗎", "在家", "在不在", "有人在", "回來"):
        say(first[0], f"我{here}", 2)
        say(first[1], "我晚點回去", 4)
    elif has(text, "好熱", "熱死", "天氣"):
        drinks = [f for f in foods if f["category"] == "飲品（開封）" and f["dl"] >= 0]
        say(first[0], "超熱，冰箱有冰的嗎", 2)
        if drinks:
            d = drinks[0]
            if d["owner"] in others:
                say(d["owner"], f"我的{d['name']}可以喝，{'今天' if d['dl'] == 0 else '快'}到期了，幫我解決" if d["dl"] <= rules["remind_days"] else f"有我的{d['name']}，喝一點沒關係", 5)
            else:
                say(first[1], f"{sender}你的{d['name']}還在吧，分我一口", 5)
    elif has(text, "累", "考試", "報告", "期中", "期末", "熬夜", "趕"):
        say(first[0], "辛苦了，加油", 2)
        treat = [f for f in foods if f["dl"] >= 0 and f["owner"] in others
                 and has(f["name"], "汁", "奶", "茶", "咖啡", "可樂", "冰淇淋", "布丁", "蛋糕")]
        if treat:
            verb = "吃" if has(treat[0]["name"], "冰淇淋", "布丁", "蛋糕") else "喝"
            say(treat[0]["owner"], f"冰箱有我的{treat[0]['name']}，想{verb}自己拿", 5)
    elif has(text, "幹嘛", "在幹嘛", "做什麼"):
        say(first[0], "剛回來，正在翻冰箱找吃的", 2)

    # ---- 6) 其他問句與閒聊 ----
    elif has(text, "誰喝", "誰吃", "誰拿", "不見", "少了"):
        say(first[0], "不是我", 2)
        say(first[1], "我也沒拿，看一下 App 是誰登記的，沒登記的就是公用的齁", 5)
    elif has(text, "垃圾", "打掃", "洗碗", "拖地", "掃地", "輪到", "值日"):
        say(first[0], "上次是我，這次換人了吧", 2)
        say(first[1], "好啦我來，順便把冰箱過期的一起清掉" if expired else "好啦我來", 5)
    elif has(text, "房租", "電費", "水費", "網路費", "分攤", "多少錢"):
        say(first[0], "我晚點算一下再貼上來", 2)
        say(first[1], "OK，算好跟我說", 5)
    elif has(text, "要不要", "好不好", "可以嗎", "行嗎", "好嗎", "OK嗎", "ok嗎", "一起"):
        say(first[0], "好啊", 2)
        say(first[1], "我都可以", 5)
    elif asking and has(text, "冰箱", "東西", "食物"):
        say(first[0], f"冰箱現在 {len(foods)} 樣東西，{len(expired)} 樣過期、{len(soon)} 樣快到期，詳細看 App 清單", 2)
    elif asking:
        say(first[0], "這個我不確定欸", 2)
        say(first[1], "我也不知道，晚點當面講？", 5)
    else:
        a = pick(["收到", "好喔", "OK", "了解", "好", "嗯嗯", "可以"], text)[0]
        say(first[0], a, 2)
        if expired and pick([0, 1, 2], text)[0] == 0:
            f = expired[0]
            say(first[1], f"對了，{f['owner']}的{f['name']}過期了，記得處理", 5)
    return replies


@app.post("/api/group/messages")
def api_group_post():
    db = get_db()
    data = body()
    text = clean_text(data.get("text", ""), 300)
    sender = clean_text(data.get("sender", ""), 20) or "匿名"
    names = {r["name"] for r in db.execute("SELECT name FROM members")}
    if sender not in names:
        return jsonify({"error": "這個空間沒有這個人"}), 400
    if not text:
        return jsonify({"error": "沒打字"}), 400
    post_group(db, text, None, sender)
    _, scene = current_scene(db)
    replies = roommate_replies(db, sender, text, scene)
    for who, what, delay in replies:
        post_group(db, what, None, who, delay=delay)
    db.commit()
    return jsonify({"ok": True, "replies": len(replies), "wait": max([d for _, _, d in replies], default=0)})


@app.post("/api/settings")
def api_settings():
    """設定頁：改提醒天數、門開多久算異常、冷藏／冷凍的溫度上限。"""
    db = get_db()
    data = body()
    rules = get_rules(db)
    for k, (lo, hi) in RULE_RANGE.items():
        if k not in data:
            continue
        try:
            v = type(RULE_DEFAULTS[k])(float(data[k]))
        except (TypeError, ValueError, OverflowError):
            return jsonify({"error": f"{k} 要填數字。"}), 400
        if not (lo <= v <= hi):
            return jsonify({"error": f"{k} 要在 {lo} 到 {hi} 之間。"}), 400
        rules[k] = v
        db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", ("rule:" + k, str(v)))
    # 規則變了，感測器的「已經警告過」要重算
    db.execute("UPDATE sensor SET alert_door=0, alert_temp=0, alert_freezer=0 WHERE id=1")
    db.commit()
    run_checks(db)
    return jsonify({"rules": rules})


@app.get("/api/qr.svg")
def api_qr():
    """標籤頁用：把網址做成 QR code，貼在冰箱或個人的收納盒上，掃了直接進登記頁。"""
    text = (request.args.get("text") or "").strip()
    if not text or len(text) > 500:
        return jsonify({"error": "text 要給，且不能太長。"}), 400
    if segno is None:
        return jsonify({"error": "後端沒裝 segno，請先 pip install segno。"}), 503
    import io
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="svg", scale=6, border=1, dark="#2b3a2e", light=None, xmldecl=False)
    return Response(buf.getvalue(), mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})


@app.post("/api/scene")
def api_scene():
    """切換場域（合租／宿舍／系辦／社辦／實驗室），資料會重建。"""
    db = get_db()
    data = body()
    key = str(data.get("scene", DEFAULT_SCENE))
    if key not in SCENES:
        return jsonify({"error": "沒有這個場域"}), 400
    seed(db, key)
    return jsonify({"ok": True, "scene": key})


@app.post("/api/sim/day")
def api_sim_day():
    """示範用：把『今天』往後撥 N 天（或歸零），看提醒怎麼變。"""
    db = get_db()
    data = body()
    _, offset = sim_today(db)
    if data.get("reset"):
        offset = 0
    else:
        try:
            step = int(data.get("days", 1))
        except (TypeError, ValueError, OverflowError):
            step = 1
        offset = min(365, max(0, offset + max(-365, min(365, step))))  # 最多快轉一年
    db.execute("UPDATE settings SET value=? WHERE key='day_offset'", (str(offset),))
    db.commit()
    run_checks(db)
    return jsonify({"ok": True, "day_offset": offset})


@app.post("/api/reset")
def api_reset():
    db = get_db()
    seed(db)
    return jsonify({"ok": True})


# ---- 本機直接跑時，順便把前端也端出來 -------------------------------------
@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/<path:path>")
def static_files(path):
    return send_from_directory(STATIC_DIR, path)


@app.after_request
def cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


@app.route("/api/<path:_p>", methods=["OPTIONS"])
def preflight(_p):
    return ("", 204)


def lan_ip():
    """印出同一個 Wi-Fi 下手機可以連的位址，標籤頁的 QR 要填這個。"""
    import socket
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.connect(("8.8.8.8", 80))
        ip = sk.getsockname()[0]
        sk.close()
        return ip
    except OSError:
        return "127.0.0.1"


if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", "8000"))
    print(f"\n這台電腦開：http://localhost:{port}\n同一個 Wi-Fi 的手機開：http://{lan_ip()}:{port}  （標籤頁的網址填這個）\n")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=False)

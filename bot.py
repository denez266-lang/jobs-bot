import os, json, time, asyncio, logging, hashlib, html, io, re, threading
import httpx
from telegram import Update, InlineKeyboardButton as B, InlineKeyboardMarkup as M
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (Application, CommandHandler, CallbackQueryHandler, MessageHandler,
                          ContextTypes, filters, BusinessConnectionHandler)

logging.basicConfig(level=logging.INFO)
for _n in ("httpx", "httpcore", "telegram", "tornado.access"):
    logging.getLogger(_n).setLevel(logging.WARNING)
log = logging.getLogger("autoreply")

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()}
DATA_FILE = os.environ.get("DATA_FILE", "autoreply.json")
BACKUP_NAME = "autoreply-backup.json"
H = ParseMode.HTML
e = lambda s: html.escape(str(s or ""))

DEFAULT = {"admins": [], "on": True, "first": [], "rules": [], "next_rule": 1, "people": {}, "conns": {}}
lock = threading.Lock()
DB = json.loads(json.dumps(DEFAULT))
dirty = {"v": False, "last": 0.0}
SENT = set()          # (chat_id, message_id) sent by this bot through business connections
LASTSEND = {}         # chat_id -> time of last bot send (echo guard)
STATS = {"biz": 0, "sent": 0, "last_biz": 0.0, "boot": time.time()}
DROPLOG = {}          # cid -> last time we logged a dropped message

KIND = {"text": "📝 نص", "voice": "🎤 صوتية", "audio": "🎵 صوت", "photo": "🖼️ صورة", "video": "🎬 فيديو",
        "document": "📎 ملف", "video_note": "⭕ فيديو دائري", "animation": "🎞️ GIF"}


# ---------- storage ----------
def load_local():
    global DB
    if os.path.exists(DATA_FILE):
        try:
            d = json.load(open(DATA_FILE, encoding="utf-8"))
            for k, v in DEFAULT.items():
                d.setdefault(k, json.loads(json.dumps(v)))
            DB = d
        except Exception:
            log.exception("load failed")

def save():
    with lock:
        tmp = DATA_FILE + ".tmp"
        json.dump(DB, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
        os.replace(tmp, DATA_FILE)
    dirty["v"] = True

def is_owner(uid): return uid in ADMIN_IDS
def is_admin(uid): return uid in ADMIN_IDS or uid in DB.get("admins", [])

async def restore_from_admin(app):
    for aid in ADMIN_IDS:
        try:
            pm = (await app.bot.get_chat(aid)).pinned_message
            if pm and pm.document and pm.document.file_name == BACKUP_NAME:
                f = await app.bot.get_file(pm.document.file_id)
                b = await f.download_as_bytearray()
                open(DATA_FILE, "wb").write(bytes(b))
                load_local()
                dirty["last"] = pm.date.timestamp()
                log.info("restored backup")
                return True
        except TelegramError as ex:
            log.warning("restore failed %s", ex)
    return False

async def do_backup(app, force=False):
    if (not dirty["v"] and not force) or not ADMIN_IDS: return False
    aid = sorted(ADMIN_IDS)[0]
    try:
        bio = io.BytesIO(json.dumps(DB, ensure_ascii=False).encode()); bio.name = BACKUP_NAME
        old = None
        try: old = (await app.bot.get_chat(aid)).pinned_message
        except TelegramError: pass
        msg = await app.bot.send_document(aid, bio, caption="🗂️ نسخة البيانات", disable_notification=True)
        await app.bot.pin_chat_message(aid, msg.message_id, disable_notification=True)
        if old and old.document and old.document.file_name == BACKUP_NAME:
            try: await app.bot.delete_message(aid, old.message_id)
            except TelegramError: pass
        dirty["v"] = False; dirty["last"] = time.time()
        return True
    except TelegramError as ex:
        log.warning("backup failed %s", ex)
        return False

async def backup_loop(app):
    while True:
        await asyncio.sleep(300)
        if dirty["v"] and time.time() - dirty["last"] >= 600:
            await do_backup(app)

async def del_pin_notice(update: Update, ctx):
    try: await update.message.delete()
    except TelegramError: pass


# ---------- helpers ----------
def norm(s):
    s = (s or "").lower()
    s = re.sub(r"[\u064b-\u065f\u0640]", "", s)
    return s.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"}))

def fmt_delay(sec):
    sec = int(sec)
    if sec == 0: return "فوراً"
    if sec % 3600 == 0: return f"{sec // 3600} ساعة"
    if sec % 60 == 0: return f"{sec // 60} دقيقة"
    if sec > 60: return f"{sec // 60} دقيقة و{sec % 60} ثانية"
    return f"{sec} ثانية"

UNITS = [("ساعه", 3600), ("ساعة", 3600), ("ساعات", 3600), ("دقيقه", 60), ("دقيقة", 60), ("دقايق", 60), ("دقائق", 60),
         ("ثانيه", 1), ("ثانية", 1), ("ثواني", 1), ("h", 3600), ("m", 60), ("s", 1), ("د", 60), ("ث", 1), ("س", 3600)]

def parse_delay(t):
    t = (t or "").strip().lower().translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([^\d\s]*)$", t)
    if not m: return None
    n, u = float(m.group(1)), m.group(2)
    if not u: return int(n)  # plain number = seconds
    for name, mult in UNITS:
        if u == name: return int(n * mult)
    return None

def msg_to_step(m):
    cap = m.caption_html if hasattr(m, "caption_html") else None
    if m.text: return {"k": "text", "v": m.text_html}
    if m.voice: return {"k": "voice", "v": m.voice.file_id, "cap": cap}
    if m.audio: return {"k": "audio", "v": m.audio.file_id, "cap": cap}
    if m.video_note: return {"k": "video_note", "v": m.video_note.file_id}
    if m.animation: return {"k": "animation", "v": m.animation.file_id, "cap": cap}
    if m.photo: return {"k": "photo", "v": m.photo[-1].file_id, "cap": cap}
    if m.video: return {"k": "video", "v": m.video.file_id, "cap": cap}
    if m.document: return {"k": "document", "v": m.document.file_id, "cap": cap}
    return None

async def send_step(bot, chat_id, st, conn=None):
    """Send one step. conn = business connection id (None = normal chat). Returns the sent message."""
    k, v, cap = st["k"], st["v"], st.get("cap")
    extra = {"business_connection_id": conn} if conn else {}
    if k == "text": return await bot.send_message(chat_id, v, parse_mode=H, disable_web_page_preview=True, **extra)
    if k == "voice": return await bot.send_voice(chat_id, v, caption=cap, parse_mode=H, **extra)
    if k == "audio": return await bot.send_audio(chat_id, v, caption=cap, parse_mode=H, **extra)
    if k == "video_note": return await bot.send_video_note(chat_id, v, **extra)
    if k == "animation": return await bot.send_animation(chat_id, v, caption=cap, parse_mode=H, **extra)
    if k == "photo": return await bot.send_photo(chat_id, v, caption=cap, parse_mode=H, **extra)
    if k == "video": return await bot.send_video(chat_id, v, caption=cap, parse_mode=H, **extra)
    if k == "document": return await bot.send_document(chat_id, v, caption=cap, parse_mode=H, **extra)


# ---------- targets: "f" = first-message sequence, "r<id>" = keyword rule ----------
def get_rule(rid):
    return next((r for r in DB["rules"] if r["id"] == rid), None)

def steps_of(tg):
    if tg == "f": return DB["first"]
    r = get_rule(int(tg[1:]))
    return r["steps"] if r else None

def title_of(tg):
    if tg == "f": return "🥇 ردود أول رسالة"
    r = get_rule(int(tg[1:]))
    return "🔑 " + ("، ".join(r["kw"]) if r else "؟")


# ---------- admin UI ----------
def main_kb(uid=None):
    return M([
        [B(f"🥇 ردود أول رسالة ({len(DB['first'])})", callback_data="t:f")],
        [B(f"🔑 ردود حسب الكلمات ({len(DB['rules'])})", callback_data="rl")],
        [B("⏯️ الرد التلقائي: " + ("شغال ✅" if DB["on"] else "موقوف ❌"), callback_data="tg")],
        [B(f"👥 المحادثات ({len(DB['people'])})", callback_data="pl")],
        [B("💾 نسخة احتياطية الآن", callback_data="bk")],
    ] + ([[B(f"👮 الأدمنز ({len(DB['admins']) + len(ADMIN_IDS)})", callback_data="ad")]] if (uid is None or is_owner(uid)) else []))

MAIN_TXT = ("⚙️ <b>لوحة الرد التلقائي</b>\n"
            "أول رسالة من أي شخص: يجيه ردود (🥇) بوقتها.\n"
            "بعدها: اذا رسالته تحتوي كلمة من قاعدة (🔑) يجيه ردها. اذا ماكو تطابق، البوت يسكت.\n"
            "اذا انت كتبت بالمحادثة، البوت يوقف لهذا الشخص.")

async def admin_cmd(update: Update, ctx):
    if not is_admin(update.effective_user.id): return
    ctx.user_data.pop("st", None)
    await update.message.reply_text(MAIN_TXT, parse_mode=H, reply_markup=main_kb(update.effective_user.id))

async def start(update: Update, ctx):
    if is_admin(update.effective_user.id):
        await admin_cmd(update, ctx)
    else:
        await update.message.reply_text("هذا بوت خاص.")

async def myid(update: Update, ctx):
    await update.message.reply_text(f"🆔 {update.effective_user.id}")

async def show_target(q, tg):
    st = steps_of(tg)
    if st is None:
        await q.edit_message_text("❌ غير موجودة.", reply_markup=M([[B("🔙", callback_data="m")]])); return
    lines = [f"<b>{e(title_of(tg))}</b>"]
    if tg == "f":
        lines.append("تنرسل لأول رسالة من أي شخص. الوقت = الانتظار بعد الخطوة السابقة (الأولى: بعد رسالته).")
    else:
        lines.append("تنرسل لما رسالة الشخص تحتوي أي كلمة من هذي الكلمات. الوقت = الانتظار بعد الخطوة السابقة.")
    lines.append("")
    rows = []
    for n, s in enumerate(st):
        prev = e((s["v"] if s["k"] == "text" else (s.get("cap") or ""))[:35]).replace("\n", " ")
        lines.append(f"{n+1}. ⏱️ {fmt_delay(s['delay'])} ← {KIND.get(s['k'], s['k'])} {prev}")
        row = [B(f"🗑️ {n+1}", callback_data=f"sd:{tg}:{n}"), B(f"⏱️ {n+1}", callback_data=f"sx:{tg}:{n}")]
        if n > 0: row.append(B(f"⬆️ {n+1}", callback_data=f"su:{tg}:{n}"))
        rows.append(row)
    if not st: lines.append("ماكو خطوات بعد.")
    rows.insert(0, [B("➕ إضافة خطوة", callback_data=f"sa:{tg}")])
    if st: rows.insert(1, [B("🧪 تجربة (تنرسل لك هنا)", callback_data=f"sp:{tg}")])
    if tg != "f":
        rows.append([B("✏️ تعديل الكلمات", callback_data=f"rk:{tg[1:]}"), B("🗑️ حذف القاعدة", callback_data=f"rd:{tg[1:]}")])
        rows.append([B("🔙 القواعد", callback_data="rl")])
    else:
        rows.append([B("🔙", callback_data="m")])
    await q.edit_message_text("\n".join(lines), parse_mode=H, reply_markup=M(rows))

async def show_rules(q):
    rows = [[B(f"🔑 {'، '.join(r['kw'])[:40]} ({len(r['steps'])})", callback_data=f"t:r{r['id']}")] for r in DB["rules"]]
    rows.insert(0, [B("➕ قاعدة جديدة", callback_data="nr")])
    rows.append([B("🔙", callback_data="m")])
    txt = "🔑 <b>ردود حسب الكلمات</b>\n" + ("اختر قاعدة:" if DB["rules"] else "ماكو قواعد بعد.")
    await q.edit_message_text(txt, parse_mode=H, reply_markup=M(rows))

async def show_people(q):
    items = sorted(DB["people"].items(), key=lambda kv: -kv[1].get("last", 0))[:15]
    lines = ["👥 <b>آخر المحادثات</b>"]
    rows = []
    for cid, p in items:
        state = "⏸️ موقوف" if p.get("stop") else ("⏳ ينتظر" if p.get("queue") else "✅")
        lines.append(f"• {e(p.get('name') or cid)} {state}")
        if p.get("stop"):
            rows.append([B(f"▶️ إعادة تفعيل {(p.get('name') or cid)[:20]}", callback_data=f"pr:{cid}")])
    if not items: lines.append("ماكو بعد.")
    rows.append([B("🔙", callback_data="m")])
    await q.edit_message_text("\n".join(lines), parse_mode=H, reply_markup=M(rows))

async def show_admins(q):
    lines = ["👮 <b>الأدمنز</b>", "الأدمن يتحكم بكل شي بالبوت. بس انت (المالك) تضيف وتحذف.", ""]
    rows = []
    for a in sorted(ADMIN_IDS):
        lines.append(f"• <code>{a}</code> (المالك)")
    for a in DB["admins"]:
        lines.append(f"• <code>{a}</code>")
        rows.append([B(f"🗑️ حذف {a}", callback_data=f"ar:{a}")])
    rows.insert(0, [B("➕ إضافة أدمن", callback_data="aa")])
    rows.append([B("🔙", callback_data="m")])
    await q.edit_message_text("\n".join(lines), parse_mode=H, reply_markup=M(rows))

async def cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(q.from_user.id):
        await q.answer(); return
    d = q.data
    await q.answer()
    ud = ctx.user_data
    if d == "m":
        ud.pop("st", None)
        await q.edit_message_text(MAIN_TXT, parse_mode=H, reply_markup=main_kb(q.from_user.id)); return
    if d in ("ad", "aa") or d.startswith("ar:"):
        if not is_owner(q.from_user.id):
            await q.answer("للمالك فقط", show_alert=True); return
        if d == "aa":
            ud["st"] = ("addadmin",)
            await q.edit_message_text("➕ ارسل الآيدي الرقمي للأدمن الجديد، أو حوّل رسالة منه، أو شارك جهة الاتصال تبعه.\n(الآيدي يطلع من @userinfobot)",
                                      reply_markup=M([[B("🔙", callback_data="ad")]])); return
        if d.startswith("ar:"):
            try: DB["admins"].remove(int(d[3:])); save()
            except ValueError: pass
        await show_admins(q); return
    if d == "tg":
        DB["on"] = not DB["on"]; save()
        await q.edit_message_text(MAIN_TXT, parse_mode=H, reply_markup=main_kb(q.from_user.id)); return
    if d == "bk":
        ok = await do_backup(ctx.application, force=True)
        await q.message.reply_text("✅ انحفظت النسخة." if ok else "❌ فشل الحفظ."); return
    if d == "pl":
        await show_people(q); return
    if d.startswith("pr:"):
        p = DB["people"].get(d[3:])
        if p: p["stop"] = False; save()
        await show_people(q); return
    if d == "rl":
        ud.pop("st", None); await show_rules(q); return
    if d == "nr":
        ud["st"] = ("newrule",)
        await q.edit_message_text("🔑 اكتب الكلمات اللي تفعّل هذي القاعدة، مفصولة بفاصلة.\nمثال: السعر، كم السعر، بكم",
                                  reply_markup=M([[B("🔙", callback_data="rl")]])); return
    if d.startswith("t:"):
        ud.pop("st", None); await show_target(q, d[2:]); return
    if d.startswith("rk:"):
        ud["st"] = ("kw", int(d[3:]))
        await q.edit_message_text("✏️ اكتب الكلمات الجديدة مفصولة بفاصلة.", reply_markup=M([[B("🔙", callback_data=f"t:r{d[3:]}")]])); return
    if d.startswith("rd:"):
        DB["rules"] = [r for r in DB["rules"] if r["id"] != int(d[3:])]; save()
        await show_rules(q); return
    parts = d.split(":")
    op, tg = parts[0], parts[1] if len(parts) > 1 else ""
    if op in ("sa", "sd", "su", "sx", "sp"):
        st = steps_of(tg)
        if st is None: return
        if op == "sa":
            ud["st"] = ("addc", tg)
            await q.edit_message_text("📥 ارسل المحتوى: نص أو صوتية أو صورة أو فيديو أو ملف.",
                                      reply_markup=M([[B("🔙", callback_data=f"t:{tg}")]])); return
        n = int(parts[2]) if len(parts) > 2 else 0
        if op == "sd" and n < len(st): st.pop(n); save()
        if op == "su" and 0 < n < len(st): st[n - 1], st[n] = st[n], st[n - 1]; save()
        if op == "sx" and n < len(st):
            ud["st"] = ("setd", tg, n)
            await q.edit_message_text(f"⏱️ اكتب الوقت الجديد للخطوة {n+1}.\nأمثلة: 30 (ثانية) ، 1m ، 5m ، 2h ، 0 (فوراً)",
                                      reply_markup=M([[B("🔙", callback_data=f"t:{tg}")]])); return
        if op == "sp":
            for s in st:
                try: await send_step(ctx.bot, q.message.chat_id, s)
                except TelegramError as ex: await q.message.reply_text(f"❌ {ex}")
                await asyncio.sleep(0.4)
        await show_target(q, tg)

async def admin_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Admin private chat: collects content / delays / keywords for the pending action."""
    m = update.message
    if not m or not is_admin(m.from_user.id): return
    st = ctx.user_data.get("st")
    if not st:
        await m.reply_text("اكتب /admin لفتح اللوحة."); return
    kind = st[0]
    if kind == "addadmin":
        if not is_owner(m.from_user.id):
            ctx.user_data.pop("st", None); return
        uid = None
        fo = getattr(m, "forward_origin", None)
        if fo is not None and getattr(fo, "sender_user", None): uid = fo.sender_user.id
        elif m.contact and m.contact.user_id: uid = m.contact.user_id
        elif m.text and m.text.strip().lstrip("-").isdigit(): uid = int(m.text.strip())
        if not uid:
            await m.reply_text("ما قدرت أحدد الآيدي. ارسل رقم الآيدي (أرقام فقط). اذا حوّلت رسالة وحسابه مخفي ما يطلع، استخدم الرقم."); return
        if is_admin(uid):
            await m.reply_text("هذا أدمن أصلاً.")
        else:
            DB["admins"].append(uid); save()
            await m.reply_text(f"✅ انضاف أدمن: {uid}\nلازم هو يفتح البوت ويضغط Start مرة، بعدين يكتب /admin.")
        ctx.user_data.pop("st", None); return
    if kind in ("newrule", "kw"):
        kws = [norm(x).strip() for x in re.split(r"[,،\n]", m.text or "") if x.strip()]
        if not kws:
            await m.reply_text("اكتب كلمة وحدة على الأقل."); return
        if kind == "newrule":
            rid = DB["next_rule"]; DB["next_rule"] += 1
            DB["rules"].append({"id": rid, "kw": kws, "steps": []}); save()
            ctx.user_data.pop("st", None)
            await m.reply_text(f"✅ انسوت القاعدة: {'، '.join(kws)}\nافتحها من لوحة القواعد وضيف الخطوات.",
                               reply_markup=M([[B("➕ إضافة خطوات", callback_data=f"t:r{rid}")]])); return
        r = get_rule(st[1])
        if r: r["kw"] = kws; save()
        ctx.user_data.pop("st", None)
        await m.reply_text("✅ تم.", reply_markup=M([[B("🔙", callback_data=f"t:r{st[1]}")]])); return
    if kind == "addc":
        step = msg_to_step(m)
        if not step:
            await m.reply_text("هذا النوع مو مدعوم. ارسل نص أو صوتية أو صورة أو فيديو أو ملف."); return
        ctx.user_data["st"] = ("addd", st[1], step)
        await m.reply_text("⏱️ كم ينتظر قبل ما يرسلها؟ (بعد الخطوة السابقة)\nأمثلة: 30 (ثانية) ، 1m ، 5m ، 2h ، 0 (فوراً)"); return
    if kind in ("addd", "setd"):
        sec = parse_delay(m.text or "")
        if sec is None or sec < 0 or sec > 7 * 86400:
            await m.reply_text("ما فهمت الوقت. اكتب مثل: 30 أو 1m أو 2h."); return
        tg = st[1]; arr = steps_of(tg)
        if arr is None:
            ctx.user_data.pop("st", None); return
        if kind == "addd":
            step = dict(st[2]); step["delay"] = sec; arr.append(step)
        elif st[2] < len(arr):
            arr[st[2]]["delay"] = sec
        save(); ctx.user_data.pop("st", None)
        await m.reply_text(f"✅ تم (الوقت: {fmt_delay(sec)}).", reply_markup=M([
            [B("➕ خطوة ثانية", callback_data=f"sa:{tg}")], [B("📋 عرض الخطوات", callback_data=f"t:{tg}")]])); return


# ---------- business side ----------
async def biz_conn(update: Update, ctx):
    bc = update.business_connection
    if not bc: return
    DB["conns"][bc.id] = {"uid": bc.user.id, "chat": bc.user_chat_id, "en": bc.is_enabled}; save()
    log.info("business connection %s user=%s enabled=%s", bc.id[-6:], bc.user.id, bc.is_enabled)
    if bc.user.id in ADMIN_IDS:
        try: await ctx.bot.send_message(bc.user_chat_id, "✅ تم ربط البوت بحسابك." if bc.is_enabled else "⏸️ انفصل البوت عن حسابك.")
        except TelegramError: pass

async def owner_of(bot, conn):
    c = DB["conns"].get(conn)
    if c: return c["uid"]
    try:
        bc = await bot.get_business_connection(conn)
        DB["conns"][conn] = {"uid": bc.user.id, "chat": bc.user_chat_id, "en": bc.is_enabled}; save()
        return bc.user.id
    except TelegramError as ex:
        log.warning("connection lookup failed %s", ex)
        return None

READ_WARNED = {"v": False}

async def mark_read(app, conn, chat_id, message_id):
    """Mark the person's message as read on the business account (Bot API readBusinessMessage, needs can_read_messages)."""
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(f"https://api.telegram.org/bot{TOKEN}/readBusinessMessage",
                             json={"business_connection_id": conn, "chat_id": chat_id, "message_id": message_id})
        d = r.json()
        if not d.get("ok"):
            log.warning("mark read failed: %s", d.get("description"))
            if not READ_WARNED["v"]:
                READ_WARNED["v"] = True
                for aid in ADMIN_IDS:
                    try: await app.bot.send_message(aid, "⚠️ ما قدرت أعلّم الرسائل مقروءة: " + str(d.get("description")) +
                                                    "\nتأكد بإعدادات Telegram Business > Chatbots أنك مفعّل \"قراءة الرسائل\" للبوت.")
                    except TelegramError: pass
    except Exception as ex:
        log.warning("mark read error %s", type(ex).__name__)

def enqueue(person, steps, conn, read_mid=None):
    base = max([time.time()] + [x["due"] for x in person.get("queue", [])])
    q = person.setdefault("queue", [])
    for i, s in enumerate(steps):
        base += s.get("delay", 0)
        it = {"due": base, "step": s, "conn": conn}
        if i == 0 and read_mid: it["read"] = read_mid
        q.append(it)

async def biz_msg(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = update.business_message
    if not m or not m.from_user or m.chat.type != "private": return
    conn = m.business_connection_id
    owner = await owner_of(ctx.bot, conn)
    if owner is None or m.from_user.is_bot: return
    cid = str(m.chat.id)
    now = time.time()
    STATS["biz"] += 1; STATS["last_biz"] = now
    kind = next((k for k in ("text","voice","audio","video_note","animation","photo","video","document","sticker") if getattr(m, k, None)), "other")
    log.info("biz msg: chat=%s from=%s kind=%s mid=%s", cid, m.from_user.id, kind, m.message_id)
    if m.from_user.id == owner:
        # the owner wrote here: ignore the bot's own echoes, otherwise stop the bot for this person
        if (m.chat.id, m.message_id) in SENT or now - LASTSEND.get(m.chat.id, 0) < 6: return
        p = DB["people"].get(cid)
        if p and not p.get("stop"):
            p["stop"] = True; p["queue"] = []; save()
            log.info("owner wrote in chat %s: bot stopped for this person", cid)
        elif not p:
            DB["people"][cid] = {"name": m.chat.first_name or "", "first": now, "last": now, "stop": True, "queue": []}; save()
            log.info("owner wrote in chat %s: new person recorded as stopped", cid)
        return
    c = DB["conns"].get(conn)
    if c and not c.get("en", True):
        # a delivered business message proves the connection is live: heal the stale flag
        c["en"] = True; save()
        log.info("connection %s was stored disabled but delivered a message: re-enabled", conn[-6:])
    if not DB["on"]:
        if now - DROPLOG.get(cid, 0) > 600:
            DROPLOG[cid] = now
            log.info("biz msg dropped: bot is switched OFF in the admin panel")
        return
    p = DB["people"].get(cid)
    name = ((m.from_user.first_name or "") + (" @" + m.from_user.username if m.from_user.username else "")).strip()
    if p is None:
        p = DB["people"][cid] = {"name": name, "first": now, "last": now, "stop": False, "queue": []}
        enqueue(p, DB["first"], conn, m.message_id)
        save(); return
    p["last"] = now
    if p.get("stop"):
        if now - DROPLOG.get(cid, 0) > 600:
            DROPLOG[cid] = now
            log.info("biz msg dropped: chat %s is stopped (owner replied earlier)", cid)
        save(); return
    text = norm(m.text or m.caption or "")
    if text:
        for r in DB["rules"]:
            if any(k and k in text for k in r["kw"]):
                enqueue(p, r["steps"], conn, m.message_id); break
    save()

async def sender_loop(app):
    while True:
        await asyncio.sleep(3)
        now = time.time()
        for cid, p in list(DB["people"].items()):
            qd = p.get("queue")
            if not qd or p.get("stop"): continue
            while qd and qd[0]["due"] <= now and not p.get("stop"):
                it = qd.pop(0)
                if it.get("read"):
                    await mark_read(app, it["conn"], int(cid), it["read"])
                try:
                    msg = await send_step(app.bot, int(cid), it["step"], it["conn"])
                    SENT.add((int(cid), msg.message_id)); LASTSEND[int(cid)] = time.time()
                    STATS["sent"] += 1
                    log.info("sent step to chat %s kind=%s", cid, it["step"].get("k"))
                except TelegramError as ex:
                    log.warning("send failed %s", ex)
                    for aid in ADMIN_IDS:
                        try: await app.bot.send_message(aid, f"❌ فشل الإرسال لـ {p.get('name') or cid}: {ex}")
                        except TelegramError: pass
                save()
                await asyncio.sleep(0.4)
                now = time.time()
        if len(SENT) > 5000: SENT.clear()


# ---------- app ----------
async def ping_loop():
    base = os.environ.get("RENDER_EXTERNAL_URL")
    if not base: return
    async with httpx.AsyncClient(timeout=20) as c:
        while True:
            await asyncio.sleep(540)
            try: await c.get(base + "/health")
            except Exception: pass

async def status_text(app):
    try:
        wh = await app.bot.get_webhook_info()
        whs = (f"{'مضبوط' if wh.url else 'غير مضبوط!'} | معلّق: {wh.pending_update_count}"
               + (f" | آخر خطأ: {wh.last_error_message}" if wh.last_error_message else ""))
    except TelegramError as ex:
        whs = f"تعذر جلب حالة الويب هوك: {ex}"
    conns = "، ".join(("فعّال" if v.get("en", True) else "معطّل") for v in DB["conns"].values()) or "لا يوجد"
    ppl = DB["people"]
    stopped = sum(1 for p in ppl.values() if p.get("stop"))
    queued = sum(len(p.get("queue", [])) for p in ppl.values())
    return ("📊 <b>حالة البوت</b>\n"
            f"الرد التلقائي: {'يعمل ✅' if DB['on'] else 'مطفي ⛔ (من لوحة الأدمن)'}\n"
            f"خطوات أول رسالة: {len(DB['first'])} | قواعد الكلمات: {len(DB['rules'])}\n"
            f"أشخاص: {len(ppl)} (موقوفين {stopped}) | رسائل بالطابور: {queued}\n"
            f"اتصال Business: {conns}\n"
            f"رسائل وصلتني منذ التشغيل: {STATS['biz']} | ردود أرسلتها: {STATS['sent']}\n"
            f"الويب هوك: {whs}")

async def status_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if u and is_admin(u.id) and update.effective_chat and update.effective_chat.type == "private":
        await update.message.reply_text(await status_text(ctx.application), parse_mode=H)

async def on_error(update, ctx):
    log.error("handler error: %s", ctx.error)

async def post_init(app):
    if not os.path.exists(DATA_FILE):
        await restore_from_admin(app)
    else:
        load_local()
    asyncio.create_task(backup_loop(app))
    asyncio.create_task(sender_loop(app))
    asyncio.create_task(ping_loop())
    log.info("autoreply started: first=%d rules=%d people=%d on=%s", len(DB["first"]), len(DB["rules"]), len(DB["people"]), DB["on"])
    try:
        st = await status_text(app)
        log.info("status: %s", st.replace("\n", " | "))
        for aid in ADMIN_IDS:
            try: await app.bot.send_message(aid, st, parse_mode=H)
            except TelegramError: pass
    except Exception as ex:
        log.warning("startup status failed %s", type(ex).__name__)

async def post_stop(app):
    try: await asyncio.wait_for(do_backup(app, force=True), 20)
    except Exception as ex: log.warning("shutdown backup failed %s", type(ex).__name__)

def main():
    load_local()
    app = Application.builder().token(TOKEN).concurrent_updates(False).post_init(post_init).post_stop(post_stop).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("myid", myid))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(BusinessConnectionHandler(biz_conn))
    app.add_handler(MessageHandler(filters.UpdateType.BUSINESS_MESSAGE, biz_msg))
    app.add_error_handler(on_error)
    app.add_handler(MessageHandler(filters.StatusUpdate.PINNED_MESSAGE, del_pin_notice))
    app.add_handler(CallbackQueryHandler(cb))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE & ~filters.COMMAND, admin_input))
    port = int(os.environ.get("PORT", "10000"))
    base = os.environ.get("RENDER_EXTERNAL_URL")
    if base:
        secret = hashlib.sha256(TOKEN.encode()).hexdigest()[:32]
        app.run_webhook(listen="0.0.0.0", port=port, url_path=secret,
                        webhook_url=f"{base}/{secret}", drop_pending_updates=False,
                        allowed_updates=Update.ALL_TYPES)
    else:
        app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()

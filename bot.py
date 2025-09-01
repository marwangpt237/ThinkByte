#!/usr/bin/env python3
"""
ThinkByte – Persistent PostgreSQL Edition
- Deploy on Railway.app
- pip install python-telegram-bot==20.7 aiohttp python-dotenv PyPDF2 python-docx asyncpg
- Set env vars:  TELEGRAM_BOT_TOKEN, ADMIN_ID, DATABASE_URL (auto-supplied by Railway Postgres)
"""
import os
import json
import asyncio
import logging
import aiohttp
import base64
import io
import re
import html
from collections import deque
from datetime import datetime, timedelta
from urllib.parse import quote_plus
from typing import List, Dict, Optional

from dotenv import load_dotenv
from telegram import Update, constants, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, filters, ContextTypes, CallbackQueryHandler
)

import PyPDF2
from docx import Document
import asyncpg

# ---------- CONFIG ----------
class Config:
    load_dotenv()
    BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    ADMIN_ID: int = int(os.getenv("ADMIN_ID", 0))
    DATABASE_URL: str = os.getenv("DATABASE_URL", "")
    MAX_HISTORY: int = 10
    MAX_IMG_SIZE_MB: int = 20
    MAX_DOC_SIZE_MB: int = 10
    RATE_LIMIT_WINDOW_S: int = 60
    RATE_LIMIT_MAX_REQUESTS: int = 5
    TELEGRAM_MSG_LIMIT: int = 4096
    SYSTEM_PROMPT: str = (
        "أنت ThinkByte، مساعد ذكي ودود للشباب الجزائري المتعلّم والعامل كمستقل عبر الإنترنت. "
        "تحدث بالعربية الفصحى مع لمسة جزائرية بسيطة. "
        "قدّم إجابات دقيقة، أمثلة عملية، ونصائح للعمل الحر. "
        "احترم الخصوصية ولا تشارك أي معلومات حساسة."
    )

# ---------- DATABASE ----------
class DB:
    pool: Optional[asyncpg.Pool] = None

    @staticmethod
    async def init():
        DB.pool = await asyncpg.create_pool(Config.DATABASE_URL, ssl="require")
        async with DB.pool.acquire() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS conversations (
                    user_id BIGINT PRIMARY KEY,
                    history JSONB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS code_cache (
                    cache_id VARCHAR PRIMARY KEY,
                    code TEXT NOT NULL
                );
            """)

    @staticmethod
    async def load_history(user_id: int) -> List[Dict]:
        async with DB.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT history FROM conversations WHERE user_id=$1", user_id)
            return json.loads(row["history"]) if row else []

    @staticmethod
    async def save_history(user_id: int, history: List[Dict]):
        async with DB.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO conversations (user_id, history) VALUES ($1, $2::jsonb) "
                "ON CONFLICT (user_id) DO UPDATE SET history=$2::jsonb",
                user_id, json.dumps(history)
            )

    @staticmethod
    async def load_code(cache_id: str) -> Optional[str]:
        async with DB.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT code FROM code_cache WHERE cache_id=$1", cache_id)
            return row["code"] if row else None

    @staticmethod
    async def save_code(cache_id: str, code: str):
        async with DB.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO code_cache (cache_id, code) VALUES ($1, $2) "
                "ON CONFLICT (cache_id) DO UPDATE SET code=$2",
                cache_id, code
            )

# ---------- BOT STATE ----------
class BotState:
    def __init__(self):
        self.user_rate_limit: Dict[int, deque] = {}

    def check_rate_limit(self, user_id: int) -> bool:
        now = datetime.now()
        if user_id not in self.user_rate_limit:
            self.user_rate_limit[user_id] = deque(maxlen=Config.RATE_LIMIT_MAX_REQUESTS)
        dq = self.user_rate_limit[user_id]
        while dq and now - dq[0] > timedelta(seconds=Config.RATE_LIMIT_WINDOW_S):
            dq.popleft()
        if len(dq) >= Config.RATE_LIMIT_MAX_REQUESTS:
            return False
        dq.append(now)
        return True

    async def get_history(self, user_id: int) -> List[Dict]:
        return await DB.load_history(user_id)

    async def set_history(self, user_id: int, history: List[Dict]):
        await DB.save_history(user_id, history)

    async def append_history(self, user_id: int, role: str, content: str):
        hist = await self.get_history(user_id)
        hist.append({"role": role, "content": content})
        if len(hist) > Config.MAX_HISTORY:
            hist = hist[-Config.MAX_HISTORY:]
        await self.set_history(user_id, hist)

    async def clear_history(self, user_id: int):
        await DB.save_history(user_id, [])

    async def cache_code(self, cache_id: str, code: str):
        await DB.save_code(cache_id, code)

    async def get_cached_code(self, cache_id: str) -> Optional[str]:
        return await DB.load_code(cache_id)

# ---------- UTILS ----------
logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s")
bot_state = BotState()

def sanitize(text: str) -> str:
    for pattern in [
        r'sk-[A-Za-z0-9]{20,}',
        r'ghp_[A-Za-z0-9]{20,}',
        r'AIza[0-9A-Za-z-_]{35}',
        r'\b[\w.-]+@[\w.-]+\.\w+\b',
        r'\b(?:\d{1,3}\.){3}\d{1,3}\b',
    ]:
        text = re.sub(pattern, "[REDACTED]", text)
    return text

# ---------- HTTP ----------
async def download(url: str, post_json=None):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as s:
        if post_json:
            async with s.post(url, json=post_json) as r:
                r.raise_for_status()
                return await r.read()
        else:
            async with s.get(url) as r:
                r.raise_for_status()
                return await r.read()

# ---------- MARKDOWN RENDER ----------
CODE_RE = re.compile(r"```(\w*)\n(.*?)\n```", re.DOTALL)
INLINE_RE = re.compile(r"`([^`\n]+?)`")

async def render_markdown(md: str, mid: int) -> tuple[list[str], Optional[InlineKeyboardMarkup]]:
    chunks, buttons, idx = [], [], 0
    pos = 0
    for m in CODE_RE.finditer(md):
        pre = html.escape(md[pos:m.start()])
        if pre.strip():
            chunks.append(INLINE_RE.sub(r"<code>\1</code>", pre))
        lang, code = m.groups()
        lang = lang.strip().lower()
        cid = f"{mid}_{idx}"
        await bot_state.cache_code(cid, code)
        buttons.append([InlineKeyboardButton(
            f"📋 Copy {lang or 'Code'} ({idx+1})", callback_data=f"copy_{cid}"
        )])
        chunks.append(f"<pre><code>{html.escape(code)}</code></pre>")
        pos = m.end()
        idx += 1
    tail = html.escape(md[pos:])
    if tail.strip():
        chunks.append(INLINE_RE.sub(r"<code>\1</code>", tail))
    return chunks or [""], InlineKeyboardMarkup(buttons) if buttons else None

# ---------- HANDLERS ----------
async def start(update: Update, _):
    await update.message.reply_html(
        "🤖 <b>ThinkByte متصل!</b>\n\n"
        "أنا مساعد ذكي لمجموعة ThinkByte من الشباب الجزائريين المتعلّمين والعاملين كمستقلّين عبر الإنترنت.\n\n"
        "/help - دليل الاستخدام\n"
        "/img &lt;prompt&gt; - توليد صورة\n"
        "/clear - مسح المحادثة\n"
        "أرسل ملف PDF/Word/نص وسأقرأه لك."
    )

async def help(update: Update, _):
    await update.message.reply_html(
        "<b>دليل ThinkByte</b>\n\n"
        "<b>دردشة:</b> أرسل أي نص، أتذكر آخر 10 رسائل.\n"
        "<b>صور:</b> <code>/img وصف</code> أو <code>/img 512x1024 وصف</code>\n"
        "<b>رؤية:</b> أرسل صورة مع تعليق.\n"
        "<b>ملفات:</b> PDF / DOCX / TXT / py / md.\n"
        "<b>ذاكرة:</b> <code>/clear</code> لمسح السياق."
    )

async def clear(update: Update, _):
    await bot_state.clear_history(update.effective_user.id)
    await update.message.reply_text("🧹 تم مسح المحادثة.")

async def stats(update: Update, _):
    if update.effective_user.id != Config.ADMIN_ID:
        return
    await update.message.reply_html("📊 ThinkByte running with PostgreSQL persistence.")

async def button(update: Update, _):
    q = update.callback_query
    await q.answer()
    if q.data and q.data.startswith("copy_"):
        code = await bot_state.get_cached_code(q.data[5:])
        if code:
            await q.message.reply_html(f"📋 <b>الكود:</b>\n<pre><code>{html.escape(code[:3500])}</code></pre>")
        else:
            await q.answer("انتهت صلاحية المقتطف.", show_alert=True)

# ---------- TEXT ----------
async def text_chat(update: Update, _):
    uid = update.effective_user.id
    txt = update.message.text
    if not bot_state.check_rate_limit(uid):
        return await update.message.reply_text("🚦 تجاوزت الحد، انتظر.")
    logging.info("chat %s: %s", uid, sanitize(txt))
    msg = await update.message.reply_text("🤔 أفكّر...")
    hist = [{"role": "system", "content": Config.SYSTEM_PROMPT}]
    hist.extend(await bot_state.get_history(uid))
    hist.append({"role": "user", "content": txt})
    try:
        resp = await download("https://text.pollinations.ai/openai", post_json={
            "model": "openai", "messages": hist, "private": True
        })
        reply = json.loads(resp)["choices"][0]["message"]["content"]
        await bot_state.append_history(uid, "user", txt)
        await bot_state.append_history(uid, "assistant", reply)
        await msg.delete()
        chunks, kb = await render_markdown(reply, update.message.message_id)
        for c in chunks:
            await update.message.reply_html(c, reply_markup=kb)
    except Exception as e:
        await msg.delete()
        await update.message.reply_text("⚠️ خطأ أثناء الاتصال بالخدمة.")

# ---------- IMAGE ----------
async def img(update: Update, _):
    uid = update.effective_user.id
    if not bot_state.check_rate_limit(uid):
        return await update.message.reply_text("🚦 تجاوزت الحد.")
    if not update.message.text:
        return
    parts = update.message.text.split()[1:]
    if not parts:
        return await update.message.reply_html("<b>الاستخدام:</b> <code>/img [w]x[h] prompt</code>")
    w, h = 1024, 1024
    if (m := re.match(r"(\d+)[xX](\d+)", parts[0])):
        w, h = max(256, min(int(m[1]), 2048)), max(256, min(int(m[2]), 2048))
        parts = parts[1:]
    prompt = " ".join(parts)
    if not prompt:
        return await update.message.reply_text("يرجى إضافة وصف.")
    logging.info("img %s: %s", uid, sanitize(prompt))
    msg = await update.message.reply_text("🎨 أرسم...")
    url = f"https://image.pollinations.ai/prompt/{quote_plus(prompt)}?width={w}&height={h}&model=flux&private=true"
    try:
        img = await download(url)
        await update.message.reply_photo(img, caption=f"🖼️ {prompt}  {w}x{h}")
        await msg.delete()
    except Exception as e:
        await msg.delete()
        await update.message.reply_text("⚠️ فشل توليد الصورة.")

# ---------- VISION ----------
async def vision(update: Update, _):
    uid = update.effective_user.id
    if not bot_state.check_rate_limit(uid):
        return await update.message.reply_text("🚦 تجاوزت الحد.")
    photo = update.message.photo[-1]
    file = await photo.get_file()
    buf = io.BytesIO()
    await file.download_to_memory(buf)
    buf.seek(0)
    if buf.getbuffer().nbytes > Config.MAX_IMG_SIZE_MB * 1024 * 1024:
        return await update.message.reply_text("❌ الصورة كبيرة.")
    msg = await update.message.reply_text("👀 أدرس الصورة...")
    b64 = base64.b64encode(buf.getvalue()).decode()
    prompt = update.message.caption or "وصف هذه الصورة بتفصيل."
    hist = [{"role": "system", "content": Config.SYSTEM_PROMPT}]
    hist.extend(await bot_state.get_history(uid))
    hist.append({
        "role": "user",
        "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
        ]
    })
    try:
        resp = await download("https://text.pollinations.ai/openai", post_json={
            "model": "openai", "messages": hist, "max_tokens": 1024, "private": True
        })
        reply = json.loads(resp)["choices"][0]["message"]["content"]
        await bot_state.append_history(uid, "user", f"[Image] {prompt}")
        await bot_state.append_history(uid, "assistant", reply)
        await msg.delete()
        chunks, kb = await render_markdown(reply, update.message.message_id)
        for c in chunks:
            await update.message.reply_html(c, reply_markup=kb)
    except Exception as e:
        await msg.delete()
        await update.message.reply_text("⚠️ خطأ أثناء تحليل الصورة.")

# ---------- DOCUMENT ----------
def read_pdf(b: bytes) -> str:
    try:
        return "".join(PyPDF2.PdfReader(io.BytesIO(b)).pages[i].extract_text() or "" for i in range(len(PyPDF2.PdfReader(io.BytesIO(b)).pages)))
    except Exception as e:
        return f"[PDF error: {e}]"

def read_docx(b: bytes) -> str:
    try:
        return "\n".join(p.text for p in Document(io.BytesIO(b)).paragraphs)
    except Exception as e:
        return f"[DOCX error: {e}]"

async def doc(update: Update, _):
    uid = update.effective_user.id
    doc = update.message.document
    if not bot_state.check_rate_limit(uid):
        return await update.message.reply_text("🚦 تجاوزت الحد.")
    if doc.file_size and doc.file_size > Config.MAX_DOC_SIZE_MB * 1024 * 1024:
        return await update.message.reply_text("❌ الملف كبير.")
    msg = await update.message.reply_text("📄 أقرأ الملف...")
    file = await doc.get_file()
    buf = io.BytesIO()
    await file.download_to_memory(buf)
    buf.seek(0)
    data = buf.read()
    mime = doc.mime_type or ""
    text = ""
    if mime == "application/pdf":
        text = read_pdf(data)
    elif mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        text = read_docx(data)
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("latin-1")
    if not text.strip():
        return await msg.edit_text("❌ لم أستطع استخراج نص.")
    if len(text) > 20_000:
        text = text[:20_000] + "\n... (مقتطف)"
    await bot_state.append_history(uid, "user", f"[File: {doc.file_name}]\n{text}")
    await msg.edit_text("✅ استلمت الملف. اطرح أسئلتك حوله.")

# ---------- MAIN ----------
def build_app():
    app = Application.builder().token(Config.BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help))
    app.add_handler(CommandHandler("clear", clear))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(CommandHandler("img", img))
    app.add_handler(CallbackQueryHandler(button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_chat))
    app.add_handler(MessageHandler(filters.PHOTO, vision))
    app.add_handler(MessageHandler(filters.Document.ALL, doc))
    return app

async def main():
    if not Config.BOT_TOKEN or not Config.DATABASE_URL:
        logging.critical("TELEGRAM_BOT_TOKEN or DATABASE_URL missing")
        return
    await DB.init()
    logging.info("ThinkByte + PostgreSQL ready")
    await build_app().initialize()
    await build_app().start()
    await build_app().run_polling()

if __name__ == "__main__":
    asyncio.run(main())

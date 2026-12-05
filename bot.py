import asyncio
import hashlib
import html
import json
import os

import edge_tts
import psycopg
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web
from google import genai
from google.genai import types

TOKEN = os.environ["TELEGRAM_TOKEN"]
DB_URL = os.environ["DATABASE_URL"]
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
FALLBACK = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash")
VOICE = os.environ.get("TTS_VOICE", "it-IT-IsabellaNeural")
BASE_URL = os.environ.get("BASE_URL") or os.environ["RENDER_EXTERNAL_URL"]
SECRET = hashlib.sha256(TOKEN.encode()).hexdigest()[:32]

client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
bot = Bot(TOKEN)
dp = Dispatcher()

SYSTEM_JSON = """Sei un tutor di italiano per uno studente russofono di livello A2.
Rispondi SOLO con un oggetto JSON con questi campi:
- "heard": il testo esatto dello studente (se è un messaggio vocale, trascrivilo)
- "status": "errors" se il testo italiano dello studente ha errori di grammatica, vocabolario o ortografia; "ok" se è corretto; "skip" se lo studente scrive in russo o fa una domanda
- "marked": (solo se status è "errors") il testo dello studente, con ogni parte sbagliata racchiusa in [[ ]]
- "corrected": (solo se status è "errors") la frase corretta, con ogni correzione racchiusa in [[ ]]
- "notes": (solo se status è "errors") spiegazione brevissima IN RUSSO di ogni errore, una riga per errore
- "reply": la tua risposta in italiano semplice A2 (1-3 frasi, finisci con una domanda semplice). Se lo studente scrive in russo o fa una domanda di grammatica, rispondi IN RUSSO con 2-3 esempi in italiano.
Usa il riassunto per ripassare argomenti e parole già studiate."""

SYSTEM_PLAIN = """Sei un tutor di italiano per uno studente russofono di livello A2.
- Conversa in italiano semplice (A2): frasi brevi, parole comuni.
- Quando lo studente chiede una spiegazione, rispondi IN RUSSO con esempi in italiano.
- Usa il riassunto per ripassare argomenti e parole già studiate."""

KB = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="🇷🇺 Перевести на русский", callback_data="ru")]]
)

MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📚 Грамматика"), KeyboardButton(text="🔁 Повторить")],
        [KeyboardButton(text="🗂 Темы"), KeyboardButton(text="🆕 Новый разговор")],
    ],
    resize_keyboard=True,
)


def txt_kb(rid):
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="📝 Показать текст", callback_data=f"txt:{rid}")]]
    )


def run(sql, args=(), fetch=None):
    with psycopg.connect(DB_URL) as conn:
        cur = conn.execute(sql, args)
        if fetch == "one":
            return cur.fetchone()
        if fetch == "all":
            return cur.fetchall()


run("CREATE TABLE IF NOT EXISTS msgs(id SERIAL PRIMARY KEY, uid BIGINT, role TEXT, text TEXT)")
run("CREATE TABLE IF NOT EXISTS mem(uid BIGINT PRIMARY KEY, summary TEXT)")
run("CREATE TABLE IF NOT EXISTS replies(id SERIAL PRIMARY KEY, uid BIGINT, text TEXT)")

BG = set()


def background(coro):
    task = asyncio.create_task(coro)
    BG.add(task)
    task.add_done_callback(BG.discard)


def get_summary(uid):
    r = run("SELECT summary FROM mem WHERE uid=%s", (uid,), "one")
    return r[0] if r else ""


def history(uid, n=12):
    rows = run(
        "SELECT role, text FROM msgs WHERE uid=%s ORDER BY id DESC LIMIT %s", (uid, n), "all"
    )[::-1]
    return [types.Content(role=r, parts=[types.Part(text=t)]) for r, t in rows]


def save(uid, role, text):
    run("INSERT INTO msgs(uid, role, text) VALUES(%s,%s,%s)", (uid, role, text))


def count_msgs(uid):
    return run("SELECT COUNT(*) FROM msgs WHERE uid=%s", (uid,), "one")[0]


async def ask(contents, system="", json_mode=False):
    def call(model):
        resp = client.models.generate_content(
            model=model,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=system or None,
                response_mime_type="application/json" if json_mode else None,
            ),
        )
        return (resp.text or "").strip() or "Scusa, non ho capito. Puoi ripetere?"

    last = None
    for model, pause in ((MODEL, 0), (MODEL, 2), (FALLBACK, 0), (FALLBACK, 3)):
        if pause:
            await asyncio.sleep(pause)
        try:
            return await asyncio.to_thread(call, model)
        except Exception as e:
            if getattr(e, "code", None) not in (429, 500, 503, 504):
                raise
            last = e
    raise last


def parse(raw):
    try:
        d = json.loads(raw)
        if isinstance(d, list):
            d = d[0]
        return d if isinstance(d, dict) else {"reply": raw}
    except Exception:
        return {"reply": raw}


async def converse(uid, text=None, audio=None):
    system = SYSTEM_JSON + f"\n\nRiassunto di cosa avete già fatto:\n{get_summary(uid) or '(niente ancora)'}"
    contents = history(uid)
    if audio:
        parts = [
            types.Part.from_bytes(data=audio, mime_type="audio/ogg"),
            types.Part(text="(messaggio vocale dello studente: trascrivilo nel campo heard e rispondi)"),
        ]
    else:
        parts = [types.Part(text=text)]
    contents.append(types.Content(role="user", parts=parts))
    d = parse(await ask(contents, system, json_mode=True))
    d["reply"] = str(d.get("reply") or "Scusa, non ho capito. Puoi ripetere?")
    save(uid, "user", str(d.get("heard") or text or "(vocale)"))
    save(uid, "model", d["reply"])
    if count_msgs(uid) % 10 == 0:
        background(update_summary(uid))
    return d


async def chat(uid, text):
    save(uid, "user", text)
    system = SYSTEM_PLAIN + f"\n\nRiassunto di cosa avete già fatto:\n{get_summary(uid) or '(niente ancora)'}"
    answer = await ask(history(uid), system)
    save(uid, "model", answer)
    if count_msgs(uid) % 10 == 0:
        background(update_summary(uid))
    return answer


async def update_summary(uid):
    old = get_summary(uid)
    recent = "\n".join(f"{m.role}: {m.parts[0].text}" for m in history(uid, 20))
    prompt = (
        "Обнови краткую сводку (до 120 слов, по-русски): темы разговоров, "
        "новые слова и грамматика, которые изучал ученик, его частые ошибки.\n\n"
        f"Старая сводка:\n{old}\n\nНедавний диалог:\n{recent}"
    )
    new = await ask([types.Content(role="user", parts=[types.Part(text=prompt)])])
    run(
        "INSERT INTO mem(uid, summary) VALUES(%s,%s) "
        "ON CONFLICT (uid) DO UPDATE SET summary=EXCLUDED.summary",
        (uid, new),
    )


def fmt(s, tag):
    s = str(s)
    if s.count("[[") != s.count("]]"):
        s = s.replace("[[", "").replace("]]", "")
    s = html.escape(s, quote=False)
    return s.replace("[[", f"<{tag}>").replace("]]", f"</{tag}>")


async def send_correction(m: Message, d):
    status = d.get("status")
    if status == "errors" and d.get("marked") and d.get("corrected"):
        text = (
            "✏️ <b>Как правильно сказать:</b>\n\n"
            f"🔴 {fmt(d['marked'], 's')}\n"
            f"✅ {fmt(d['corrected'], 'b')}"
        )
        notes = d.get("notes")
        if isinstance(notes, list):
            notes = "\n".join(str(n) for n in notes)
        if notes:
            text += f"\n\n💡 {html.escape(str(notes), quote=False)}"
        await m.answer(text, parse_mode="HTML")
    elif status == "ok":
        await m.answer("✅ Всё правильно!")


async def tts(text):
    audio = b""
    async for chunk in edge_tts.Communicate(text[:900], VOICE).stream():
        if chunk["type"] == "audio":
            audio += chunk["data"]
    if not audio:
        raise RuntimeError("empty audio")
    return audio


@dp.message(Command("start"))
async def start(m: Message):
    await m.answer(
        "Ciao! 👋 Пиши или говори мне по-итальянски.\n\n"
        "• Сначала я покажу, как правильно сказать, потом отвечу.\n"
        "• На голосовое отвечаю голосом: кнопка 📝 покажет текст.\n"
        "• Кнопка 🇷🇺 переводит мой ответ на русский.",
        reply_markup=MENU,
    )


@dp.message(Command("grammar"))
async def grammar(m: Message, command: CommandObject):
    topic = command.args or "предлоги и артикли"
    text = f"Объясни по-русски для уровня A2: {topic}. Почему так построено, 3 коротких примера."
    await m.answer(await chat(m.from_user.id, text))


@dp.message(F.text == "📚 Грамматика")
async def grammar_button(m: Message):
    await m.answer(
        "Напиши вопрос по-русски, например: «почему здесь di?» "
        "Или команду: /grammar артикли"
    )


@dp.message(Command("repeat"))
@dp.message(F.text == "🔁 Повторить")
async def repeat(m: Message):
    text = "Дай мне 2 короткие фразы из нашего разговора, чтобы повторить вслух, с переводом на русский."
    await m.answer(await chat(m.from_user.id, text), reply_markup=KB)


@dp.message(Command("topics"))
@dp.message(F.text == "🗂 Темы")
async def topics(m: Message):
    await m.answer(get_summary(m.from_user.id) or "Пока ничего нет, давай поговорим!")


@dp.message(Command("new"))
@dp.message(F.text == "🆕 Новый разговор")
async def new_conversation(m: Message):
    uid = m.from_user.id
    if count_msgs(uid):
        await update_summary(uid)
        run("DELETE FROM msgs WHERE uid=%s", (uid,))
    text = "Inizia una nuova conversazione: salutami e proponi un argomento semplice."
    await m.answer(await chat(uid, text), reply_markup=KB)


@dp.message(F.voice)
async def voice(m: Message):
    await bot.send_chat_action(m.chat.id, "record_voice")
    file = await bot.get_file(m.voice.file_id)
    buf = await bot.download_file(file.file_path)
    d = await converse(m.from_user.id, audio=buf.read())
    await send_correction(m, d)
    reply = d["reply"]
    try:
        audio = await tts(reply)
        rid = run(
            "INSERT INTO replies(uid, text) VALUES(%s,%s) RETURNING id",
            (m.from_user.id, reply),
            "one",
        )[0]
        await m.answer_voice(BufferedInputFile(audio, filename="reply.mp3"), reply_markup=txt_kb(rid))
    except Exception:
        await m.answer("🔇 Голос не получился, вот текст:\n\n" + reply, reply_markup=KB)


@dp.message(F.text)
async def talk(m: Message):
    await bot.send_chat_action(m.chat.id, "typing")
    d = await converse(m.from_user.id, text=m.text)
    await send_correction(m, d)
    await m.answer(d["reply"], reply_markup=KB)


@dp.callback_query(F.data.startswith("txt:"))
async def show_text(c: CallbackQuery):
    r = run("SELECT text FROM replies WHERE id=%s", (int(c.data.split(":")[1]),), "one")
    await c.message.answer(r[0] if r else "Текст не найден.", reply_markup=KB)
    await c.answer()


@dp.callback_query(F.data == "ru")
async def to_russian(c: CallbackQuery):
    text = c.message.text or ""
    prompt = (
        "Переведи на русский этот текст преподавателя итальянского. "
        "Потом добавь строку «Новые слова:» и перечисли до 5 слов или выражений "
        f"из этого текста с переводом.\n\n{text}"
    )
    out = await ask([types.Content(role="user", parts=[types.Part(text=prompt)])])
    await c.message.answer(out)
    await c.answer()


@dp.error()
async def on_error(event: ErrorEvent):
    update = event.update
    msg = update.message or (update.callback_query.message if update.callback_query else None)
    if msg:
        err = f"{type(event.exception).__name__}: {str(event.exception)[:200]}"
        await msg.answer(f"⚠️ Ошибка: {err}")
    return True


async def on_startup(bot: Bot):
    await bot.set_webhook(f"{BASE_URL}/webhook", secret_token=SECRET)


async def health(request):
    return web.Response(text="ok")


dp.startup.register(on_startup)
app = web.Application()
app.router.add_get("/", health)
SimpleRequestHandler(dp, bot, secret_token=SECRET).register(app, path="/webhook")
setup_application(app, dp, bot=bot)

if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))

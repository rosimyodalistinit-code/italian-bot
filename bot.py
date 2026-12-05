import asyncio
import hashlib
import os

import psycopg
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.types import (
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
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
FALLBACK = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite")
BASE_URL = os.environ.get("BASE_URL") or os.environ["RENDER_EXTERNAL_URL"]
SECRET = hashlib.sha256(TOKEN.encode()).hexdigest()[:32]

client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
bot = Bot(TOKEN)
dp = Dispatcher()

SYSTEM = """Sei un tutor di italiano per uno studente russofono di livello A2.
- Conversa SOLO in italiano semplice (A2): frasi brevi, parole comuni, presente e passato prossimo.
- Rispondi in 1-3 frasi e finisci sempre con una domanda semplice per continuare.
- Se lo studente sbaglia, rispondi normalmente e poi aggiungi una riga: "✏️" con la forma corretta e una spiegazione brevissima IN RUSSO.
- Se lo studente scrive in russo o fa una domanda di grammatica, rispondi IN RUSSO con 2-3 esempi in italiano.
- Usa gli argomenti e le parole già studiate dal riassunto per ripassare."""

KB = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="🇷🇺 По-русски", callback_data="ru")]]
)

MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📚 Грамматика"), KeyboardButton(text="🔁 Повторить")],
        [KeyboardButton(text="🗂 Темы"), KeyboardButton(text="🆕 Новый разговор")],
    ],
    resize_keyboard=True,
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


async def ask(contents, system=""):
    def call(model):
        resp = client.models.generate_content(
            model=model,
            contents=contents,
            config=types.GenerateContentConfig(system_instruction=system or None),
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


async def chat(uid, text):
    save(uid, "user", text)
    system = SYSTEM + f"\n\nRiassunto di cosa avete già fatto:\n{get_summary(uid) or '(niente ancora)'}"
    answer = await ask(history(uid), system)
    save(uid, "model", answer)
    n = run("SELECT COUNT(*) FROM msgs WHERE uid=%s", (uid,), "one")[0]
    if n % 10 == 0:
        await update_summary(uid)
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


async def transcribe(audio: bytes):
    parts = [
        types.Part.from_bytes(data=audio, mime_type="audio/ogg"),
        types.Part(text="Trascrivi esattamente questo messaggio vocale. Rispondi solo con la trascrizione."),
    ]
    return (await ask([types.Content(role="user", parts=parts)])).strip()


@dp.message(Command("start"))
async def start(m: Message):
    await m.answer(
        "Ciao! 👋 Пиши или говори мне по-итальянски, я отвечу и помогу.\n\n"
        "Кнопка 🇷🇺 под ответом — перевод на русский.\n"
        "Кнопки внизу: грамматика, повторение, темы и новый разговор.",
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
    count = run("SELECT COUNT(*) FROM msgs WHERE uid=%s", (uid,), "one")[0]
    if count:
        await update_summary(uid)
        run("DELETE FROM msgs WHERE uid=%s", (uid,))
    text = "Inizia una nuova conversazione: salutami e proponi un argomento semplice."
    await m.answer(await chat(uid, text), reply_markup=KB)


@dp.message(F.voice)
async def voice(m: Message):
    file = await bot.get_file(m.voice.file_id)
    buf = await bot.download_file(file.file_path)
    text = await transcribe(buf.read())
    await m.answer(f"🎤 {text}")
    await m.answer(await chat(m.from_user.id, text), reply_markup=KB)


@dp.message(F.text)
async def talk(m: Message):
    await m.answer(await chat(m.from_user.id, m.text), reply_markup=KB)


@dp.callback_query(F.data == "ru")
async def to_russian(c: CallbackQuery):
    text = c.message.text or ""
    prompt = f"Переведи на русский и выдели новые слова с переводом:\n\n{text}"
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

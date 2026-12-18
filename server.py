"""Один процесс: Telegram-бот + сервер онлайн-партий (WebSocket) + раздача index.html."""
import asyncio, hashlib, hmac, json, os, random, time, uuid
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl

import chess
from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import (InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb,
                           InlineQueryResultArticle as Art, InputTextMessageContent as Txt, WebAppInfo)
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

TOKEN = os.environ["BOT_TOKEN"]
BOT_USER = os.environ["BOT_USERNAME"]          # без @
APP = os.environ.get("APP_NAME", "chess")      # короткое имя Mini App из BotFather /newapp
APP_URL = os.environ.get("APP_URL", "")        # https://твой-сервис.onrender.com/
MODES = [("Блиц 3 мин", "3-0"), ("Блиц 5 мин", "5-0"), ("Рапид 10 мин", "10-0"),
         ("Рапид 15 мин + 10 сек", "15-10"), ("Без времени", "0-0")]

bot, dp = Bot(TOKEN), Dispatcher()


# ---------- бот ----------
@dp.message(CommandStart())
async def start(m):
    kb = Kb(inline_keyboard=[[Btn(text="Играть", web_app=WebAppInfo(url=APP_URL))]])
    await m.answer("Шахматы с друзьями. Чтобы позвать друга, напиши мой @ник в любом чате.", reply_markup=kb)


@dp.inline_query()
async def inline(q):
    out = []
    for title, mode in MODES:
        gid = uuid.uuid4().hex[:8]
        link = f"https://t.me/{BOT_USER}/{APP}?startapp={gid}_{mode}"
        out.append(Art(id=gid, title=title, description="Кинуть вызов в этот чат",
                       input_message_content=Txt(message_text=f"♟ {q.from_user.full_name} вызывает на партию: {title}"),
                       reply_markup=Kb(inline_keyboard=[[Btn(text="Принять вызов", url=link)]])))
    await q.answer(out, cache_time=0, is_personal=True)


# ---------- проверка, что запрос идёт из Telegram ----------
def check(init: str):
    d = dict(parse_qsl(init))
    h = d.pop("hash", "")
    s = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(key, s.encode(), hashlib.sha256).hexdigest(), h):
        return None
    return json.loads(d["user"])


def nm(u):
    return (u["first_name"] + " " + u.get("last_name", "")).strip() if u else None


# ---------- партия ----------
class Game:
    def __init__(s, mode):
        try:
            m, i = (min(max(int(x), 0), 180) for x in mode.split("-"))
        except ValueError:
            m, i = 0, 0
        s.base, s.inc = m * 60000, i * 1000
        s.board, s.players, s.socks = chess.Board(), {}, {}
        s.clock = {True: s.base, False: s.base}
        s.ts, s.moves, s.last, s.result, s.why, s.timer = 0, [], None, None, None, None

    def color_of(s, uid):
        return next((c for c, u in s.players.items() if u["id"] == uid), None)

    def join(s, u):
        if s.color_of(u["id"]) is None and len(s.players) < 2:
            s.players[random.choice([c for c in (True, False) if c not in s.players])] = u

    def tick(s):
        if s.base and s.moves and not s.result and len(s.players) == 2:
            return "w" if s.board.turn else "b"

    def rem(s, c):
        v = s.clock[c]
        if s.tick() == ("w" if c else "b"):
            v -= time.time() * 1000 - s.ts
        return v

    def state(s, uid):
        c = s.color_of(uid)
        return dict(fen=s.board.fen(), moves=s.moves, last=s.last, wt=s.rem(True), bt=s.rem(False),
                    tick=s.tick(), timed=bool(s.base), result=s.result, why=s.why,
                    names={"w": nm(s.players.get(True)), "b": nm(s.players.get(False))},
                    you=None if c is None else ("w" if c else "b"))

    async def push(s):
        for w, uid in list(s.socks.items()):
            try:
                await w.send_json(s.state(uid))
            except Exception:
                s.socks.pop(w, None)

    async def end(s, res, why):
        if s.result:
            return
        s.result, s.why = res, why
        if s.timer:
            s.timer.cancel()
        await s.push()

    def arm(s):
        if s.timer:
            s.timer.cancel()
        if s.base and not s.result:
            ms = max(s.rem(s.board.turn), 0)
            s.timer = asyncio.get_running_loop().call_later(
                ms / 1000 + 0.05, lambda: asyncio.create_task(s.flag()))

    async def flag(s):
        if not s.result and s.rem(s.board.turn) <= 0:
            await s.end("0-1" if s.board.turn else "1-0", "timeout")

    async def move(s, c, uci):
        if c is None or s.result or s.board.turn != c or len(s.players) < 2:
            return
        try:
            mv = chess.Move.from_uci(uci)
            if mv not in s.board.legal_moves:
                mv = chess.Move.from_uci(uci + "q")      # превращение пешки: всегда в ферзя
            if mv not in s.board.legal_moves:
                return
        except ValueError:
            return
        now = time.time() * 1000
        if s.base and s.moves:
            s.clock[c] -= now - s.ts
            if s.clock[c] <= 0:
                return await s.end("0-1" if c else "1-0", "timeout")
            s.clock[c] += s.inc
        s.ts = now
        s.moves.append(s.board.san(mv))
        s.board.push(mv)
        s.last = [chess.square_name(mv.from_square), chess.square_name(mv.to_square)]
        if s.board.is_game_over():
            o = s.board.outcome()
            await s.end(o.result(), "mate" if o.termination == chess.Termination.CHECKMATE else "draw")
        else:
            s.arm()
            await s.push()


GAMES: dict[str, Game] = {}


# ---------- веб ----------
@asynccontextmanager
async def life(app):
    task = asyncio.create_task(dp.start_polling(bot))
    yield
    task.cancel()


app = FastAPI(lifespan=life)


@app.get("/")
async def index():
    return FileResponse("index.html")


@app.get("/health")
async def health():
    return "ok"


@app.websocket("/ws/{param}")
async def ws(w: WebSocket, param: str, init: str = ""):
    await w.accept()
    user = check(init)
    if not user:
        return await w.close()
    gid, _, mode = param.partition("_")
    g = GAMES.setdefault(gid, Game(mode))
    g.join(user)
    g.socks[w] = user["id"]
    await g.push()
    try:
        while True:
            d = await w.receive_json()
            c = g.color_of(user["id"])
            if "move" in d:
                await g.move(c, str(d["move"])[:5])
            elif d.get("resign") and c is not None:
                await g.end("0-1" if c else "1-0", "resign")
    except WebSocketDisconnect:
        g.socks.pop(w, None)

"""Один процесс: Telegram-бот + сервер онлайн-партий (WebSocket) + раздача index.html."""
import asyncio, hashlib, hmac, json, os, random, time, uuid
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl, urlencode

import chess
from aiogram import Bot, Dispatcher
from aiogram.filters import Command, CommandStart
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
GIFT_URL = "https://chess-bot-xorb.onrender.com/gift"

bot, dp = Bot(TOKEN), Dispatcher()
INLINE: dict[str, str] = {}      # id игры -> id сообщения в чате (чтобы обновлять карточку)
TITLES = {m: t for t, m in MODES}


# ---------- бот ----------
@dp.message(CommandStart())
async def start(m):
    kb = Kb(inline_keyboard=[[Btn(text="Играть", web_app=WebAppInfo(url=APP_URL))]])
    await m.answer("Шахматы с друзьями. Чтобы позвать друга, напиши мой @ник в любом чате.", reply_markup=kb)


FLOWERS = [("lily", "🌸 Лилии"), ("rose", "🌹 Розы"), ("tulip", "🌷 Тюльпаны"), ("ny", "🎄 С Новым годом")]


def gift_url(name, flower):
    if flower == "ny":
        return f"{GIFT_URL.removesuffix('/gift')}/ny?{urlencode({'n': name})}"
    return f"{GIFT_URL}?{urlencode({'n': name, 'f': flower})}"


@dp.message(Command("gift"))
async def gift(m):
    name = m.text.partition(" ")[2].strip()[:20]
    if not name:
        return await m.answer("Напиши имя после команды, например: /gift Маша")
    kb = Kb(inline_keyboard=[[Btn(text=t, web_app=WebAppInfo(url=gift_url(name, f)))] for f, t in FLOWERS])
    await m.answer(f"Подарок для имени {name}. Выбери:", reply_markup=kb)


@dp.inline_query()
async def inline(q):
    name = q.query.strip()[:20]
    if name:                                   # после ника написано имя: предлагаем букеты
        out = [Art(id=f, title=t, description=f"Подарок для имени {name}",
                   input_message_content=Txt(message_text="🌷 У меня для тебя кое-что"),
                   reply_markup=Kb(inline_keyboard=[[Btn(text="Открыть подарок", url=gift_url(name, f))]]))
               for f, t in FLOWERS]
        return await q.answer(out, cache_time=0, is_personal=True)
    out = [Art(id="hint", title="🌷 Подарить цветы", description="Напиши имя после моего @ника",
               input_message_content=Txt(message_text="Чтобы подарить цветы, напиши @ник бота и имя."))]
    for title, mode in MODES:
        gid = uuid.uuid4().hex[:8]
        link = f"https://t.me/{BOT_USER}/{APP}?startapp={gid}_{mode}"
        out.append(Art(id=gid, title=title, description="Кинуть вызов в этот чат",
                       input_message_content=Txt(message_text=f"♟ {q.from_user.full_name} вызывает на партию: {title}"),
                       reply_markup=Kb(inline_keyboard=[[Btn(text="Принять вызов", url=link)]])))
    await q.answer(out, cache_time=0, is_personal=True)


@dp.chosen_inline_result()
async def chosen(r):
    if r.inline_message_id:
        INLINE[r.result_id] = r.inline_message_id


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
    def __init__(s, mode, gid):
        s.mode, s.gid, s.offer, s.edited = mode, gid, None, 0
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
            if len(s.players) == 2:
                s.ts = time.time() * 1000      # часы стартуют, когда сел второй игрок
                s.arm()
                return True
        return False

    def tick(s):
        if s.base and not s.result and len(s.players) == 2:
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
                    you=None if c is None else ("w" if c else "b"),
                    draw=None if s.offer is None else ("w" if s.offer else "b"),
                    watchers=sum(1 for u in s.socks.values() if s.color_of(u) is None))

    async def push(s):
        for w, uid in list(s.socks.items()):
            try:
                await w.send_json(s.state(uid))
            except Exception:
                s.socks.pop(w, None)

    async def broadcast(s, data):
        for w in list(s.socks):
            try:
                await w.send_json(data)
            except Exception:
                s.socks.pop(w, None)

    def lost(s, c):
        return "".join(chess.Piece(pt, c).unicode_symbol() * (n - len(s.board.pieces(pt, c)))
                       for pt, n in ((5, 1), (4, 2), (3, 2), (2, 2), (1, 8)))

    async def announce(s, force=False):
        """Обновляет карточку вызова в чате: игра идёт / итог / потери."""
        mid = INLINE.get(s.gid)
        if not mid or len(s.players) < 2 or (not force and time.time() - s.edited < 4):
            return
        s.edited = time.time()
        w, b = nm(s.players[True]), nm(s.players[False])
        if s.result:
            head = {"1-0": f"🏆 {w} победил", "0-1": f"🏆 {b} победил"}.get(s.result, "🤝 Ничья")
            btn = Btn(text="Сыграть ещё",
                      url=f"https://t.me/{BOT_USER}/{APP}?startapp={uuid.uuid4().hex[:8]}_{s.mode}")
        else:
            head = "♟ Партия идёт"
            btn = Btn(text="Смотреть", url=f"https://t.me/{BOT_USER}/{APP}?startapp={s.gid}_{s.mode}")
        text = (f"{head}\n⚪ {w} — ⚫ {b}\n{TITLES.get(s.mode, 'Партия')} · ходов: {len(s.moves)}\n"
                f"Потери: ⚪ {s.lost(True) or '—'}   ⚫ {s.lost(False) or '—'}")
        try:
            await bot.edit_message_text(text, inline_message_id=mid, reply_markup=Kb(inline_keyboard=[[btn]]))
        except Exception:
            pass

    async def end(s, res, why):
        if s.result:
            return
        s.result, s.why = res, why
        if s.timer:
            s.timer.cancel()
        await s.push()
        asyncio.create_task(s.announce(True))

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
        if s.base:
            s.clock[c] -= now - s.ts
            if s.clock[c] <= 0:
                return await s.end("0-1" if c else "1-0", "timeout")
            s.clock[c] += s.inc
        s.ts = now
        s.offer = None
        s.moves.append(s.board.san(mv))
        s.board.push(mv)
        s.last = [chess.square_name(mv.from_square), chess.square_name(mv.to_square)]
        if s.board.is_game_over():
            o = s.board.outcome()
            await s.end(o.result(), "mate" if o.termination == chess.Termination.CHECKMATE else "draw")
        else:
            s.arm()
            await s.push()
            asyncio.create_task(s.announce())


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


@app.get("/gift")
async def gift_page():
    return FileResponse("gift.html")


@app.get("/ny")
async def ny_page():
    return FileResponse("ny.html")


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
    g = GAMES.setdefault(gid, Game(mode, gid))
    started = g.join(user)
    g.socks[w] = user["id"]
    await g.push()
    if started:
        asyncio.create_task(g.announce(True))
    try:
        while True:
            d = await w.receive_json()
            c = g.color_of(user["id"])
            if "move" in d:
                await g.move(c, str(d["move"])[:5])
            elif d.get("resign") and c is not None:
                await g.end("0-1" if c else "1-0", "resign")
            elif "draw" in d and c is not None and not g.result and len(g.players) == 2:
                if d["draw"] and g.offer is not None and g.offer != c:
                    await g.end("1/2-1/2", "draw")
                elif d["draw"]:
                    g.offer = c
                    await g.push()
                else:
                    g.offer = None
                    await g.push()
            elif d.get("react") in ("🔥", "😱", "🤡", "👏", "💀"):
                await g.broadcast({"react": d["react"]})
    except WebSocketDisconnect:
        g.socks.pop(w, None)

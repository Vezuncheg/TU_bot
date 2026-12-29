"""Автопрогон обеих веток без Telegram: настоящий код бота, вместо серверов Telegram — заглушка, которая
запоминает всё, что бот отправил. База — временный SQLite. Запуск: python tests/run_flows.py
Проверяет: переходы, тексты без заглушек, длину подписей, цвет кнопок, таймер «Далее» в базе (и после перезапуска),
запись на разговор и напоминания, стоп для младше 18, метки ?start=, пересылку заявки и ответа представителя."""
import asyncio
import json
import re
import os
import sys
import tempfile
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.chdir(ROOT)
DB_FILE = os.path.join(tempfile.gettempdir(), f"tu_flows_{os.getpid()}.sqlite3")
os.environ.update(DATABASE_URL=os.environ.get("TEST_PG", ""), DB_PATH=DB_FILE, BOT_TOKEN="123:TEST", LEADS_CHAT_ID="-1001", ARTEM_CHAT_ID="777",
                  SET_AVATAR="0", PARTNER_NEXT_SEC="60")

from aiogram import Bot                                              # noqa: E402
from aiogram.client.default import DefaultBotProperties             # noqa: E402
from aiogram.client.session.base import BaseSession                 # noqa: E402
from aiogram.methods import TelegramMethod                          # noqa: E402
from aiogram.types import (CallbackQuery, Chat, ChatMemberLeft, ChatMemberMember, Contact, Document, Message,  # noqa: E402
                           MessageId, PhotoSize, Update, User, Video, VideoNote)
from aiogram.exceptions import TelegramBadRequest, TelegramMigrateToChat  # noqa: E402

import bot as B                                                      # noqa: E402
import content as C                                                  # noqa: E402
import db                                                            # noqa: E402
import migrate                                                       # noqa: E402

SENT = []          # (chat_id, method, params)
SUBS = {}          # uid → "left" / "error"; остальные считаются подписанными
PROBLEMS = []
FAIL_CHATS = set()  # чаты, куда бот «не может писать» (бот не в группе)
MIGRATE = {}        # группа → новый номер супергруппы
_mid = [1000]


def is_msg(x):
    """Сообщение человеку; «отправляет фото…» (SendChatAction) сообщением не считаем."""
    return x[1].startswith("Send") and x[1] != "SendChatAction"


class FakeSession(BaseSession):
    async def make_request(self, bot, method: TelegramMethod, timeout=None):
        name = type(method).__name__
        params = method.model_dump(exclude_none=True)
        SENT.append((params.get("chat_id"), name, params, method))
        if params.get("chat_id") in FAIL_CHATS and (name.startswith("Send") or name in ("GetChat", "ForwardMessage")):
            raise TelegramBadRequest(method=method, message="Bad Request: chat not found")
        if params.get("chat_id") in MIGRATE and (name.startswith("Send") or name in ("GetChat", "ForwardMessage")):
            raise TelegramMigrateToChat(method=method, message="Bad Request: group chat was upgraded to a supergroup chat",
                                        migrate_to_chat_id=MIGRATE[params["chat_id"]])
        if name == "GetChatMember":
            uid = int(params["user_id"]); st = SUBS.get(uid, "member"); u = User(id=uid, is_bot=False, first_name="x")
            if st == "error":
                raise TelegramBadRequest(method=method, message="Bad Request: member list is inaccessible")
            return ChatMemberLeft(user=u) if st == "left" else ChatMemberMember(user=u)
        _mid[0] += 1
        chat = Chat(id=int(params.get("chat_id") or 0), type="private")
        base = dict(message_id=_mid[0], date=datetime.now(), chat=chat)
        if name == "SendPhoto":
            return Message(**base, caption=params.get("caption"), photo=[PhotoSize(file_id=f"ph{_mid[0]}", file_unique_id="u", width=10, height=10)])
        if name == "SendVideo":
            return Message(**base, caption=params.get("caption"), video=Video(file_id=f"vd{_mid[0]}", file_unique_id="u", width=1, height=1, duration=1))
        if name == "SendDocument":
            return Message(**base, document=Document(file_id=f"dc{_mid[0]}", file_unique_id="u"))
        if name == "SendVideoNote":
            return Message(**base, video_note=VideoNote(file_id=f"vn{_mid[0]}", file_unique_id="u", length=1, duration=1))
        if name in ("SendMessage", "EditMessageMedia", "EditMessageText"):
            return Message(**base, text=params.get("text") or "x")
        if name == "CopyMessage":
            return MessageId(message_id=_mid[0])
        if name == "GetMe":
            return User(id=1, is_bot=True, first_name="TU")
        return True

    async def close(self):
        pass

    async def stream_content(self, *a, **k):
        yield b""


bot = Bot("123:TEST", session=FakeSession(), default=DefaultBotProperties(parse_mode="HTML"))
dp = B.build_dp()
_upd = [1]
TIMES = []
MSGS = []          # всё, что ушло людям, — для проверки «помещается на экран»


async def settle(limit=10.0):
    """Ждём, пока закончатся фоновые задачи бота (запись в базу, карточка заявки) — при любой задержке базы."""
    me = asyncio.current_task()
    end = time.perf_counter() + limit
    await asyncio.sleep(0)
    while time.perf_counter() < end:
        rest = [t for t in asyncio.all_tasks() if t is not me and not t.done()]
        if not rest:
            return
        await asyncio.wait(rest, timeout=end - time.perf_counter())
    PROBLEMS.append(f"фоновые задачи не закончились за {limit:.0f} с")


def user(uid, name="Катя", uname="katya"):
    return User(id=uid, is_bot=False, first_name=name, username=uname)


async def feed(uid, *, text=None, data=None, video_note=False, video=False, contact=None, chat_id=None, reply_to=None):
    _upd[0] += 1
    n0 = len(SENT)
    chat = Chat(id=chat_id or uid, type="private" if not chat_id else "supergroup")
    base = dict(message_id=_upd[0], date=datetime.now(), chat=chat, from_user=user(uid))
    if data is not None:
        last = Message(message_id=_mid[0], date=datetime.now(), chat=Chat(id=uid, type="private"), text="x")
        upd = Update(update_id=_upd[0], callback_query=CallbackQuery(id=str(_upd[0]), from_user=user(uid), chat_instance="c", data=data, message=last))
    elif video_note:
        upd = Update(update_id=_upd[0], message=Message(**base, video_note=VideoNote(file_id="USERNOTE", file_unique_id="u", length=1, duration=48)))
    elif video:
        upd = Update(update_id=_upd[0], message=Message(**base, video=Video(file_id="USERVID", file_unique_id="u", width=1, height=1, duration=72)))
    elif contact:
        upd = Update(update_id=_upd[0], message=Message(**base, contact=Contact(phone_number=contact, first_name="Катя", user_id=uid)))
    else:
        rt = Message(message_id=reply_to, date=datetime.now(), chat=chat, text="карточка") if reply_to else None
        upd = Update(update_id=_upd[0], message=Message(**base, text=text, reply_to_message=rt))
    t = time.perf_counter()
    await dp.feed_update(bot, upd)
    ms = (time.perf_counter() - t) * 1000   # время ответа человеку, без фоновых записей
    await settle()                  # дождаться фоновых записей в базу и карточек
    out = SENT[n0:]
    check(out)
    to_user = [x for x in out if x[0] == uid and is_msg(x)]
    TIMES.append((data or text or "media", ms, len(to_user)))
    allowed = 2 if contact else 1          # номер телефона: «Номер записал» (вернуть нижнее меню) + выбор дня — обе короткие
    if len(to_user) > allowed:
        PROBLEMS.append(f"[{uid}] на одно действие ({data or text or 'медиа'}) ушло {len(to_user)} сообщений подряд: "
                        + " | ".join(((x[2].get('text') or x[2].get('caption') or x[1])[:40]).replace("\n", " ") for x in to_user))
    MSGS.extend(to_user)
    return out


def buttons(params):
    rm = params.get("reply_markup") or {}
    return [b for row in rm.get("inline_keyboard", []) for b in row]


def check(out):
    for chat, name, p, m in out:
        txt = p.get("text") or p.get("caption") or ""
        if "ЗАГЛУШКА" in txt or "[фото" in txt or "в прототипе" in txt:
            PROBLEMS.append(f"заглушка в тексте: {txt[:80]}")
        if p.get("caption") and len(p["caption"]) > 1024:
            PROBLEMS.append(f"подпись длиннее 1024: {p['caption'][:60]}")
        if len(p.get("text") or "") > 4096:
            PROBLEMS.append("текст длиннее 4096")
        rm = p.get("reply_markup") or {}
        for row in rm.get("inline_keyboard", []) + rm.get("keyboard", []):
            lim = B.BTN_FIT.get(len(row), 7) + (3 if rm.get("keyboard") else 0)     # нижнее меню — во всю ширину экрана
            for b in row:
                if len(row) > 1 and len(b["text"]) > lim:
                    PROBLEMS.append(f"кнопка не помещается в ряд из {len(row)}: «{b['text']}»")
        for b in buttons(p):
            if len((b.get("callback_data") or "").encode()) > 64:
                PROBLEMS.append(f"callback_data > 64 байт: {b['callback_data']}")
            st = b.get("style")
            green = b["text"].startswith("Поехали") or "Хочу стать партнёром" in b["text"]
            if st == "danger":
                PROBLEMS.append(f"красная кнопка: {b['text']}")
            if green and st != "success":
                PROBLEMS.append(f"должна быть зелёной: {b['text']}")
            if not green and st != "primary":
                PROBLEMS.append(f"должна быть синей: {b['text']} ({st})")
        if name in ("SendPhoto", "SendVideo") and p.get("caption") and not p.get("show_caption_above_media"):
            PROBLEMS.append(f"подпись не над картинкой: {p['caption'][:50]}")


def last_kb(uid):
    for chat, name, p, m in reversed(SENT):
        if chat == uid and buttons(p):
            return buttons(p)
    return []


async def press(uid, label):
    for b in last_kb(uid):
        if label in b["text"]:
            return await feed(uid, data=b["callback_data"])
    PROBLEMS.append(f"[{uid}] нет кнопки «{label}»; есть: {[b['text'] for b in last_kb(uid)]}")
    return []


def shown(uid, screen):
    with db._Ctx() as c:
        c.execute(db._q("SELECT COUNT(*) AS n FROM events WHERE user_id=%s AND event='screen' AND details=%s"), (uid, screen))
        return db._one(c)["n"] > 0


def expect(cond, what):
    print(("  ✅ " if cond else "  ❌ ") + what)
    if not cond:
        PROBLEMS.append(what)


async def run_due(force=True):
    """Сделать созревшими все ожидающие сообщения и прогнать цикл очереди один раз."""
    if force:
        with db._Ctx() as c:
            c.execute(db._q("UPDATE scheduled SET due_ts=%s WHERE status='pending' AND kind=%s"), (int(time.time()) - 1, "p1"))
    for r in await asyncio.to_thread(db.claim_due):
        await B.run_scheduled(bot, r)
    await settle()


async def survey(uid, s3="до 50 тыс. ₽", s4="4–6", age="21–24", src=None):
    await feed(uid, text="/start" + (f" {src}" if src else ""))
    await press(uid, "Поехали")
    await press(uid, "Давно слежу")
    await press(uid, "Заработок")
    await press(uid, s3)
    await press(uid, s4)
    return await press(uid, age)


async def flow_team():
    print("\nВетка «В команде» (тест → анкета → два видео → звонок → запись):")
    uid = 501
    await survey(uid)
    await press(uid, "Дальше")              # t1 → t2
    await press(uid, "Дальше")              # t2 → t3
    await press(uid, "Дальше")              # t3 → доход
    out = await press(uid, "Дальше")        # доход → предложение
    expect(shown(uid, "t3") and shown(uid, "t3b") and shown(uid, "offer"), "знакомство 3 из 3, доход и предложение — по «Дальше»")
    expect(any((p.get("reply_markup") or {}).get("keyboard") for _, n, p, m in out), "нижнее меню появилось с предложением")
    await feed(uid, text="🧭 Тест")
    await press(uid, "Поехали")
    for _ in range(7):
        await press(uid, "Долгий разговор") if any("Долгий разговор" in b["text"] for b in last_kb(uid)) else await feed(uid, data=last_kb(uid)[1]["callback_data"])
    await press(uid, "Норм, я сова")
    out = await press(uid, "Да, понимаю")
    texts = " ".join((p.get("text") or "") for _, n, p, m in out)
    expect("СОБЕСЕДНИЦА" in texts and "условия совпадают" in texts, "результат теста: собеседница, ✅ — одним сообщением")
    await press(uid, "Дальше")
    expect(shown(uid, "fork"), "развилка после теста — по «Дальше»")
    await press(uid, "В команде · 50 на 50")
    s = B._sessions[uid]
    expect("Анкета — 9 коротких" in " ".join((p.get("text") or p.get("caption") or "") for _, n, p, m in SENT[-3:]), "анкета: 9 вопросов (часы и ночь уже известны)")
    await press(uid, "Начать анкету")
    await press(uid, "21–24")
    await press(uid, "Другой город")
    await feed(uid, text="Тверь")
    await press(uid, "Работаю")
    await press(uid, "Каждый день")
    await press(uid, "Вечер")
    await press(uid, "Немного")
    await press(uid, "Телефон + свет")
    await press(uid, "Стабильный")
    out = await feed(uid, text="Люблю общаться и хочу свой доход")
    expect(shown(uid, "vCard"), "видео 1 из 2 — визитка")
    out = await feed(uid, text="а можно без видео?")
    expect("Жду кружок" in (out[0][2].get("text") or ""), "без видео дальше не пускает, подсказывает")
    out = await feed(uid, video_note=True)
    expect(shown(uid, "vBattle") and not shown(uid, "vExample"), "видео 2 из 2 — одно сообщение, пример не уходит сам")
    expect(any(n == "SendVideo" for _, n, p, m in out), "видео баттлов уходят как видео (со звуком)")
    await press(uid, "Посмотреть пример баттла")
    expect(shown(uid, "vExample") and B._sessions[uid]["expect"] == "video_battle", "пример баттла — по кнопке, бот по-прежнему ждёт видео")
    out = await feed(uid, video=True)
    lead_msgs = [p for ch, n, p, m in out if ch == -1001]
    expect(any("Анкета и видео" in (p.get("text") or "") for p in lead_msgs), "карточка анкеты ушла представителю")
    expect(sum(1 for ch, n, p, m in out if ch == -1001 and n in ("SendVideoNote", "SendVideo")) == 2, "оба видео переслали представителю")
    expect("Тверь (решаем индивидуально)" in " ".join(p.get("text") or "" for p in lead_msgs), "свой город в карточке")
    expect(shown(uid, "aDone") and any("Звонок" in b["text"] for b in last_kb(uid)), "«Последний шаг» и способ связи — одним сообщением")
    await press(uid, "Звонок")
    out = await feed(uid, contact="+79161234567")
    expect(shown(uid, "day"), "после номера — выбор дня")
    # 21.12: запись только пн–пт, 10:00–17:00 по Москве
    day_btns = [x["callback_data"] for x in last_kb(uid) if x["callback_data"].startswith("day:")]
    expect(day_btns and all((B.msk() + B.timedelta(days=int(c[4:]))).weekday() < 5 for c in day_btns), f"в списке дней только будни: {day_btns}")
    wd = B.work_offsets(1)[0]
    expect(all(B.slot_allowed(int(x.timestamp())) and x.hour >= 10 and (x.hour * 60 + x.minute + B.config.SLOT_LEN_MIN) <= 17 * 60
               for x in B.free_slots(wd)), "окна — с 10 до 17 по Москве")
    sat = next(i for i in range(1, 8) if (B.msk() + B.timedelta(days=i)).weekday() == 5)
    expect(B.free_slots(sat) == [] and B.free_slots(sat + 1) == [], "в субботу и воскресенье окон нет")
    # 29.12: новогодние дни закрыты, кроме 5 и 8 января
    D = lambda m, d, y=2027: B.msk().replace(year=y, month=m, day=d, hour=10, minute=0, second=0, microsecond=0)
    hol = [D(12, 30, 2026), D(12, 31, 2026)] + [D(1, i) for i in range(1, 13)]
    expect([x.day for x in hol if B.slot_allowed(int(x.timestamp()))] == [5, 8, 11, 12] and B.slot_allowed(int(D(12, 29, 2026).timestamp())),
           "с 30.12 по 10.01 запись только 5 и 8 января, с 11.01 — как обычно")
    out = await feed(uid, data=f"day:{wd}")     # ближайший будний день после сегодня: до окна больше двух часов
    out = await feed(uid, data=last_kb(uid)[0]["callback_data"])     # первое время
    expect(shown(uid, "confirm") or any("Записал" in (p.get("text") or "") for _, n, p, m in out), "подтверждение времени")
    out = await press(uid, "Да, буду")
    expect(any("ЗАПИСЬ" in (p.get("text") or "") for ch, n, p, m in out if ch == -1001), "запись ушла представителю")
    pend = {r["kind"] for r in db.pending(uid)}
    expect({"rem2", "rem15"} <= pend, f"напоминания поставлены: {sorted(pend)}")
    lead = db.lead_get_open(uid)
    expect(lead and lead["status"] == "записана" and lead["phone"] == "+79161234567" and lead["video_card"] == "USERNOTE",
           "заявка в базе: записана, телефон, видео")
    # перенос из напоминания
    await feed(uid, data="resched")
    await feed(uid, data=last_kb(uid)[0]["callback_data"])
    kbs = last_kb(uid)
    await feed(uid, data=kbs[1]["callback_data"] if len(kbs) > 2 else kbs[0]["callback_data"])
    out = await press(uid, "Да, буду")
    expect(db.lead_get_open(uid)["status"] == "перенесена", "перенос: статус «перенесена», старые напоминания заменены")
    # представитель отвечает на карточку
    card = [m for ch, n, p, m in SENT if ch == -1001 and n == "SendMessage"][-1]
    rid = _mid[0]
    with db._Ctx() as c:
        c.execute(db._q("SELECT message_id FROM relay WHERE user_id=%s ORDER BY message_id DESC LIMIT 1"), (uid,))
        rid = db._one(c)["message_id"]
    out = await feed(9, text="Катя, привет! Позвоню чуть раньше", chat_id=-1001, reply_to=rid)
    expect(any(ch == uid and "представителя" in (p.get("text") or "") for ch, n, p, m in out), "ответ представителя дошёл человеку")
    # 03.11: заявка приходит и Артёму в личку, ответить можно прямо оттуда
    expect(any("ЗАПИСЬ" in (p.get("text") or "") for ch, n, p, m in SENT if ch == 777), "запись пришла Артёму в личку (03.11)")
    with db._Ctx() as c:
        c.execute(db._q("SELECT message_id FROM relay WHERE user_id=%s AND chat_id=%s ORDER BY message_id DESC LIMIT 1"), (uid, 777))
        rid777 = db._one(c)["message_id"]
    out = await feed(777, text="Привет! Это ответ из лички", reply_to=rid777)
    expect(any(ch == uid and "ответ из лички" in (p.get("text") or "") for ch, n, p, m in out), "ответ Артёма из лички дошёл человеку")
    expect(any(ch == 777 and p.get("text") == C.RELAY_SENT for ch, n, p, m in out), "Артёму пришло «Отправил»")
    out = await feed(777, text="☰ Меню", reply_to=_mid[0] + 500)
    expect(any(ch == 777 and is_msg((ch, n, p, m)) for ch, n, p, m in out), "ответ Артёма не на заявку — бот работает как обычно")


async def flow_partner():
    print("\nВетка «Партнёр TeamUniverse» (реклама партнёрства → преимущества → калькулятор → переписка → запись):")
    uid = 502
    await survey(uid, s3="100–300 тыс. ₽", src="partner_ads1")
    for _ in range(3):
        await press(uid, "Дальше")
    out = await press(uid, "Дальше")
    expect(shown(uid, "offer") and any("Ты целишься в 100–300" in (p.get("caption") or "") for _, n, p, m in out), "предложение партнёрства по ответам")
    expect(db.get_user(uid)["source"] == "partner_ads1", "метка источника сохранена")
    await feed(uid, text="🚀 Партнёрство")
    expect(shown(uid, "p1"), "партнёрство: первое преимущество (видео)")
    await press(uid, "Далее")
    expect(B._sessions[uid]["p1step"] == 1, "«Далее» → второе преимущество")
    p = db.pending(uid, "p1")
    expect(len(p) == 1 and 55 <= p[0]["due_ts"] - time.time() <= 61, "таймер «через минуту» записан в базу")
    # перезапуск бота: память очищена, таймер в базе
    B._sessions.clear()
    await run_due()
    expect(B._sessions[uid]["p1step"] == 2, "после перезапуска таймер сработал: третье преимущество пришло само")
    n_before = len(SENT)
    await feed(uid, data="p1:2")     # старая кнопка «Далее» — повтор не шлём
    expect(len([x for x in SENT[n_before:] if is_msg(x)]) == 0, "повторное «Далее» не дублирует сообщение")
    await press(uid, "Далее")
    expect(not db.pending(uid, "p1"), "после последнего шага таймера нет")
    out = await press(uid, "Сколько можно зарабатывать")
    cap = [p for _, n, p, m in out if n == "SendPhoto"]
    expect(cap and any(b["text"] == "• 6 ч" for b in buttons(cap[0])), "калькулятор: 6 часов по умолчанию")
    out = await press(uid, "2 ч")
    names = [n for _, n, p, m in out]
    expect("EditMessageMedia" in names and "SendPhoto" not in names, "смена часов правит то же сообщение")
    await press(uid, "Назад")
    pend = {r["kind"] for r in db.pending(uid)}
    expect({"dz1", "dz3", "dz6"} <= pend, "после цены поставлен дожим: 1, 5, 14 дней")
    await press(uid, "Посчитать доход")
    await press(uid, "Хочу стать партнёром")
    await press(uid, "до 3 месяцев")
    await press(uid, "в этом месяце")
    await press(uid, "есть")
    await press(uid, "Переписка")
    await feed(uid, data=f"day:{B.work_offsets(1)[0]}")    # ближайший будний день — чтобы напоминание «за 2 часа» ставилось при любом времени запуска
    await feed(uid, data=last_kb(uid)[0]["callback_data"])
    out = await press(uid, "Да, буду")
    expect(any("частые вопросы" in (p.get("text") or p.get("caption") or "") for _, n, p, m in out), "запись: «пока ждёшь — частые вопросы» в том же сообщении")
    pend = {r["kind"] for r in db.pending(uid)}
    expect(not ({"dz1", "dz3", "dz6"} & pend), "после записи дожим отменён")
    lead = db.lead_get_open(uid)
    expect(lead and lead["branch"] == "partner" and lead["way"] == "chat" and "Сумма на старт" in lead["answers"], "заявка партнёра в базе")
    # напоминания реально приходят
    with db._Ctx() as c:
        c.execute(db._q("UPDATE scheduled SET due_ts=%s WHERE user_id=%s AND status='pending'"), (int(time.time()) - 1, uid))
    n0 = len(SENT)
    await run_due(force=False)
    txt = " ".join(p.get("text") or "" for ch, n, p, m in SENT[n0:] if ch == uid)
    expect("Через 15 минут представитель напишет" in txt and "Через 2 часа" in txt, "напоминания о разговоре приходят")
    staff = {ch: " ".join(p.get("text") or "" for c2, n, p, m in SENT[n0:] if c2 == ch) for ch in (B.config.ARTEM_CHAT_ID, B.group_id())}
    expect(all("Через 15 минут разговор" in t and "Через 2 часа разговор" in t and f"id {uid}" in t for t in staff.values()),
           "напоминания о разговоре приходят и Артёму, и в рабочую группу")


async def flow_under18():
    print("\nСтоп для тех, кому нет 18:")
    uid = 503
    out = await survey(uid, age="младше 18")
    expect(shown(uid, "under18") and db.get_user(uid)["underage"] == 1, "младше 18 → стоп, отмечено в базе")
    await feed(uid, text="👥 В команду")
    await feed(uid, text="🚀 Партнёрство")
    await feed(uid, data="g:calc")
    expect(not shown(uid, "aIntro") and not shown(uid, "calc"), "анкета команды и калькулятор не открываются")
    await feed(uid, data="g:bQ1")
    expect(not shown(uid, "bQ1"), "запись на консультацию не открывается")


async def flow_red_and_links():
    print("\nТест с ответом «сейчас не твоё» и метки ссылок:")
    uid = 504
    await feed(uid, text="/start test_post12")
    expect(shown(uid, "testIntro") and db.get_user(uid)["source"] == "test_post12", "?start=test_post12 → сразу тест, метка записана")
    await press(uid, "Поехали")
    for _ in range(7):
        await feed(uid, data=last_kb(uid)[0]["callback_data"])
    await press(uid, "до 2")
    await press(uid, "Точно нет")
    await press(uid, "Нет, нужен результат")
    out = await press(uid, "Дальше")
    expect(shown(uid, "red") and not shown(uid, "fork"), "🔴: типаж, по «Дальше» — честное «сейчас не твоё», без развилки")
    t = " ".join(p.get("text") or "" for _, n, p, m in out)
    expect("Что мешает: до 2 часов" in t, "причины перечислены")
    await feed(uid, text="/start casting")
    expect(shown(uid, "aIntro"), "старая ссылка ?start=casting → анкета команды")
    # старые метки из постов и сайта (бот до v2) — туда же по смыслу; регистр не важен, как в старом боте
    want = {"test": "testIntro", "TEST": "testIntro", "test_post12": "testIntro", "test_post15": "testIntro", "casting": "aIntro",
            "antiscam": "check", "guide30": "guide", "franchise": "p1"}
    got = {k: B.route_for(re.sub(r"[^\w\-]", "", k.strip().lower())) for k in want}
    expect(got == want, f"старые метки ведут туда же: {got}")
    for i, (lbl, scr) in enumerate((("TEST", "testIntro"), ("franchise", "p1"), ("test_post15", "testIntro"))):
        await feed(600 + i, text=f"/start {lbl}")
        expect(shown(600 + i, scr), f"?start={lbl} → {scr}")
    await feed(uid, text="/start reel_tiktok_1")
    expect(db.get_user(uid)["source"] == "test_post12" and db.get_user(uid)["last_source"] == "reel_tiktok_1",
           "первая метка не перезаписывается, последняя — отдельно")
    out = await feed(uid, text="привет, сколько стоит?")
    expect(shown(uid, "freeText"), "свободный текст → «я бот и отвечаю кнопками»")
    await press(uid, "Не актуально") if any("Не актуально" in b["text"] for b in last_kb(uid)) else None


async def flow_materials():
    print("\nМеню, материалы, О студии:")
    uid = 505
    await feed(uid, text="/menu")
    await press(uid, "Полезные материалы")
    out = await press(uid, "Гайд")
    expect(any(n == "SendDocument" for _, n, p, m in out), "гайд уходит файлом")
    # материалы — после подписки на канал (решение Артёма 23.10)
    uid2 = 506
    SUBS[uid2] = "left"
    out = await feed(uid2, text="/start antiscam")
    t = " ".join(p.get("text") or "" for _, n, p, m in out)
    btns = [b for row in (out[-1][2].get("reply_markup") or {}).get("inline_keyboard", []) for b in row]
    expect(not any(n == "SendDocument" for _, n, p, m in out) and C.SUB_NEED in t, "?start=antiscam без подписки → просьба подписаться, файла нет")
    expect(any(b.get("url") == B.config.CHANNEL_URL for b in btns), "кнопка «Подписаться» открывает канал")
    out = await feed(uid2, data="g:check")
    t = " ".join(p.get("text") or "" for _, n, p, m in out)
    expect(not any(n == "SendDocument" for _, n, p, m in out) and C.SUB_AGAIN in t, "нажала, не подписавшись → «пока не вижу подписки»")
    SUBS[uid2] = "member"
    out = await feed(uid2, data="g:check")
    expect(any(n == "SendDocument" for _, n, p, m in out), "подписалась → чек-лист уходит файлом")
    SUBS[507] = "left"
    out = await feed(507, text="/start guide30")
    expect(not any(n == "SendDocument" for _, n, p, m in out), "?start=guide30 без подписки → файла нет")
    SUBS[507] = "member"
    out = await feed(507, data="g:guide")
    expect(any(n == "SendDocument" for _, n, p, m in out), "подписалась → гайд уходит файлом")
    # 03.11: языковая шпаргалка — в меню материалов, тоже после подписки
    expect(any(b[1] == "g:lang" for row in C.S["materials"][0]["kb"] for b in row), "в материалах есть «Языковая шпаргалка»")
    SUBS[509] = "left"
    out = await feed(509, text="/start lang")
    expect(not any(n == "SendDocument" for _, n, p, m in out), "?start=lang без подписки → файла нет")
    SUBS[509] = "member"
    out = await feed(509, data="g:lang")
    expect(any(n == "SendDocument" for _, n, p, m in out), "подписалась → шпаргалка уходит файлом")
    # 05.11: презентация TeamUniverse — исходный файл, в меню материалов и по ?start=presentation, после подписки
    expect(any(b[1] == "g:presentation" for row in C.S["materials"][0]["kb"] for b in row), "в материалах есть «Презентация TeamUniverse»")
    SUBS[511] = "left"
    out = await feed(511, text="/start presentation")
    expect(not any(n == "SendDocument" for _, n, p, m in out), "?start=presentation без подписки → файла нет")
    SUBS[511] = "member"
    out = await feed(511, data="g:presentation")
    expect(any(n == "SendDocument" for _, n, p, m in out), "подписалась → презентация уходит файлом")
    SUBS[508] = "error"
    out = await feed(508, text="/start guide30")
    expect(any(n == "SendDocument" for _, n, p, m in out), "проверить подписку нельзя (бот не админ) → материал всё равно отдаём")
    expect(any(c == B.config.ARTEM_CHAT_ID and "проверить подписку" in (p.get("text") or "") for c, n, p, m in SENT) or not B.config.ARTEM_CHAT_ID,
           "Артёму — предупреждение, что подписку проверить нельзя")
    await feed(uid, text="ℹ️ О студии")
    expect(shown(uid, "about"), "нижнее меню → О студии")
    await press(uid, "Ещё пример баттла")
    expect(shown(uid, "t2v"), "ещё пример баттла")


def media_check():
    print("\nМедиа:")
    import media as M
    keys = set()
    for scr in C.S.values():
        for x in scr:
            if x.get("media"):
                keys.add(x["media"])
            if x.get("doc"):
                keys.add("doc:" + x["doc"])
    for x in C.P1:
        keys.add(x["media"])
    keys |= {f"card:calc_{h}" for h in C.CALC_HOURS} | {f"card:aq_{q[0]}" for q in C.TEAM_Q} | {f"card:bQ{i}" for i in (1, 2, 3)}
    keys.add("video:avatar")
    keys = {M.resolve(k) for k in keys}         # экраны, где картинку заменили видео
    missing, big = [], []
    for k in sorted(keys):
        p = M.path_of(k)
        if not os.path.exists(p):
            missing.append(k)
            continue
        size = os.path.getsize(p)
        # документы: бот может отправить файл до 50 МБ (05.11: презентация Артёма — 22 МБ, исходник без сжатия)
        lim = 200 * 1024 if k.startswith("card:") else (5 * 1024 * 1024 if k.startswith("video:") else 50 * 1024 * 1024)
        if size > lim:
            big.append(f"{k} {size // 1024} КБ")
    expect(not missing, f"все файлы на месте ({len(keys)})" + (f" — нет: {missing}" if missing else ""))
    expect(not big, "картинки ≤ 200 КБ, видео ≤ 5 МБ, документы ≤ 50 МБ" + (f" — больше: {big}" if big else ""))
    # повторы: один и тот же файл на разных экранах
    import hashlib
    seen = {}
    for k in sorted(keys):
        p = M.path_of(k)
        if os.path.exists(p) and not k.startswith("doc:"):
            h = hashlib.md5(open(p, "rb").read()).hexdigest()
            seen.setdefault(h, []).append(k)
    dup = [v for v in seen.values() if len(v) > 1]
    expect(not dup, "каждая картинка и видео — один раз" + (f" — повторы: {dup}" if dup else ""))


# ---------------- «каждое сообщение целиком на экране телефона» (правило 26.10) ----------------
# Оценка по Telegram на iPhone/Android шириной 375–393 pt: пузырь с медиа ≈ 300 pt, текст 16–17 pt ≈ 34 знака в строке,
# строка ≈ 21 pt, ряд кнопок ≈ 46 pt, поля пузыря ≈ 16 pt. Высота медиа — по пропорциям файла.
SCREEN = {"обычный телефон (390×844), нижнее меню открыто": 560, "iPhone SE (375×667), меню скрыто": 540,
          "iPhone SE (375×667), нижнее меню открыто": 430}
LIMIT = 560          # обычный телефон с открытым нижним меню — выше считаем ошибкой


def msg_height(name, p, m=None):
    import media as M
    h = 16
    txt = p.get("text") or p.get("caption") or ""
    plain = re.sub(r"<[^>]+>", "", txt)
    per_line = 34 if name in ("SendPhoto", "SendVideo", "SendDocument") else 37     # подпись уже: по ширине картинки
    for para in plain.split("\n"):
        h += 21 * max(1, -(-len(para) // per_line)) if para else 10
    if not txt:
        h -= 16
    if name in ("SendPhoto", "SendVideo"):
        ratio = 1.0
        key = media_key(m)
        if key and key.startswith("card:"):
            try:
                from PIL import Image
                w, hh = Image.open(M.path_of(key)).size
                ratio = hh / w
            except Exception:
                ratio = 1.0
        elif key:
            meta = M._manifest.get(key, {})
            ratio = (meta.get("h") or 1) / (meta.get("w") or 1)
        h += round(300 * min(ratio, 1.43))
    if name == "SendDocument":
        h += 70
    rm = p.get("reply_markup") or {}
    h += 46 * len(rm.get("inline_keyboard", []))
    return h


def media_key(method):
    """Какой файл бота ушёл в сообщении: по пути файла или по file_id из кэша."""
    import media as M
    src = getattr(method, "photo", None) or getattr(method, "video", None)
    path = getattr(src, "path", None)
    if path:
        name = os.path.splitext(os.path.basename(str(path)))[0]
        return ("card:" if str(path).endswith(".jpg") else "video:") + name
    for ck, fid in M._cache.items():
        if fid == src:
            return ck.split("@")[0]
    return None


def screen_check():
    print("\nПомещается ли каждое сообщение на экран телефона (оценка):")
    worst = sorted(((msg_height(n, p, m), n, (p.get("caption") or p.get("text") or n)[:50].replace("\n", " ")) for _, n, p, m in MSGS),
                   reverse=True)
    seen, top = set(), []
    for hgt, n, t in worst:
        if t in seen:
            continue
        seen.add(t)
        top.append((hgt, n, t))
    for hgt, n, t in top[:8]:
        print(f"  {hgt:>4} pt · {t}")
    over = [x for x in top if x[0] > LIMIT]
    # оценка приблизительная — не провал прогона, а список экранов, которые проверить на телефоне в первую очередь
    print(("  ✅ " if not over else "  ⚠️ ") + f"все сообщения ≤ {LIMIT} pt (обычный телефон с открытым нижним меню)" + (f" — выше: {[(h, t) for h, n, t in over]}" if over else ""))
    se = [x for x in top if x[0] > SCREEN["iPhone SE (375×667), нижнее меню открыто"]]
    print(f"  на iPhone SE с открытым нижним меню (≈430 pt) не целиком помещаются: {len(se)} — " + "; ".join(t for h, n, t in se[:12]))


async def cache_check():
    """Кэш file_id привязан к содержимому файла: заменили картинку (К-01, 23.10) — бот грузит новую, а не старую."""
    import media as M
    from aiogram.types import FSInputFile
    def last_photo():
        return [p["photo"] for _, n, p, m in SENT if n == "SendPhoto"][-1]
    await M.send(bot, 901, "card:t1"); await settle()
    await M.send(bot, 901, "card:t1")
    expect(isinstance(last_photo(), str), "повторная отправка картинки — по file_id, без загрузки")
    M._fp["card:t1"] = "другой"            # как будто файл заменили
    await M.send(bot, 901, "card:t1")
    expect(not isinstance(last_photo(), str), "файл заменили → загружается заново, старый file_id не используется")
    M._fp.pop("card:t1")


async def double_tap_check():
    """27.10: двойное и тройное нажатие одной кнопки — один ответ; кнопка нижнего меню дважды — один ответ."""
    uid = 960
    await feed(uid, text="/start")
    data = last_kb(uid)[0]["callback_data"]
    mid = _mid[0]

    def upd(d):
        _upd[0] += 1
        last = Message(message_id=mid, date=datetime.now(), chat=Chat(id=uid, type="private"), text="x")
        return Update(update_id=_upd[0], callback_query=CallbackQuery(id=str(_upd[0]), from_user=user(uid), chat_instance="c", data=d, message=last))
    n0 = len(SENT)
    await asyncio.gather(*(dp.feed_update(bot, upd(data)) for _ in range(3)))
    await settle()
    got = len([x for x in SENT[n0:] if x[0] == uid and is_msg(x)])
    hint = [x for x in SENT[n0:] if x[1] == "AnswerCallbackQuery" and x[2].get("text") == C.TAP_WAIT]
    expect(got == 1, f"три быстрых нажатия одной кнопки — один ответ (пришло {got})")
    expect(len(hint) == 2, "на лишние нажатия — подсказка «Секунду, уже отвечаю»")
    n0 = len(SENT)
    await dp.feed_update(bot, upd(data))          # та же кнопка сразу после ответа
    await settle()
    expect(not [x for x in SENT[n0:] if x[0] == uid and is_msg(x)], "ту же кнопку сразу после ответа — не дублируем")
    menu = next(iter(C.REPLY_ROUTES))
    n0 = len(SENT)

    def mupd():
        _upd[0] += 1
        return Update(update_id=_upd[0], message=Message(message_id=_upd[0], date=datetime.now(), chat=Chat(id=uid, type="private"),
                                                         from_user=user(uid), text=menu))
    await asyncio.gather(dp.feed_update(bot, mupd()), dp.feed_update(bot, mupd()))
    await settle()
    got = len([x for x in SENT[n0:] if x[0] == uid and is_msg(x)])
    expect(got == 1, f"кнопка нижнего меню дважды подряд — один ответ (пришло {got})")
    B._last_tap.clear(); B._menu_last.clear()


async def new_bot_check():
    """Переезд на новый токен (03.11): имя и описание, аватарка, прогрев медиа — по одному разу на бота;
    кэш file_id свой у каждого бота."""
    print("\nНовый бот (переезд 03.11):")
    import media as M
    M.BOT_ID = bot.id
    n0 = len(SENT)
    await B.set_profile(bot)
    await B.set_profile(bot)
    names = [x[1] for x in SENT[n0:]]
    expect(names.count("SetMyName") == 1 and names.count("SetMyShortDescription") == 1 and names.count("SetMyDescription") == 1,
           "имя, короткое описание и описание ставятся один раз")
    expect(len(C.BOT_NAME) <= 64 and len(C.BOT_ABOUT) <= 120 and len(C.BOT_DESCRIPTION) <= 512,
           f"длины в лимитах Telegram (имя {len(C.BOT_NAME)}/64, коротко {len(C.BOT_ABOUT)}/120, описание {len(C.BOT_DESCRIPTION)}/512)")
    B.config.SET_AVATAR = True
    n0 = len(SENT)
    await B.set_avatar(bot)
    await B.set_avatar(bot)
    B.config.SET_AVATAR = False
    expect([x[1] for x in SENT[n0:]].count("SetMyProfilePhoto") == 1, "аватарка ставится один раз")
    total = len(M.all_keys())
    n0 = len(SENT)
    B.config.MEDIA_WARMUP_CHAT_ID = 0
    await B.warmup_media(bot)
    expect(not [x for x in SENT[n0:] if x[1] in ("SendPhoto", "SendVideo")], "без служебного чата прогрев не шлёт ничего в личку людям (03.11)")
    B.config.MEDIA_WARMUP_CHAT_ID = -100555
    n0 = len(SENT)
    await B.warmup_media(bot)
    await settle()
    up = [x for x in SENT[n0:] if x[1] in ("SendPhoto", "SendVideo")]
    dels = [x for x in SENT[n0:] if x[1] == "DeleteMessage"]
    expect(len(up) == total and all(x[0] == -100555 for x in up), f"прогрев: все файлы ({len(up)} из {total}) — только в служебный чат")
    expect(all(x[2].get("disable_notification") for x in up) and len(dels) == len(up), "прогрев без звука, каждое сообщение удалено")
    n0 = len(SENT)
    await B.warmup_media(bot)
    expect(not [x for x in SENT[n0:] if x[1] in ("SendPhoto", "SendVideo")], "повторный прогрев ничего не грузит")
    # 03.11: переписка — только Артёму; заявки — Артёму и в группу
    n0 = len(SENT)
    await B.to_team(bot, 9, "❓ Вопрос от Кати")
    out = SENT[n0:]
    expect(any(ch == 777 and "Вопрос от Кати" in (p.get("text") or "") for ch, n, p, m in out)
           and not any(ch == -1001 for ch, n, p, m in out), "переписка (что пишут в чат) — только Артёму, не в группу")
    n0 = len(SENT)
    await B.notify_team(bot, 9, "📅 ЗАПИСЬ тест", team=True)
    out = SENT[n0:]
    expect(any(ch == 777 for ch, n, p, m in out) and any(ch == -1001 for ch, n, p, m in out), "заявка — и Артёму, и в группу")
    # бот не может писать в группу: заявки всё равно приходят Артёму, предупреждение с текстом ошибки — не чаще раза в час
    FAIL_CHATS.add(-1001)
    B._team_warned.clear()
    n0 = len(SENT)
    await B.notify_team(bot, 9, "📅 ЗАПИСЬ раз", team=True)
    await B.notify_team(bot, 9, "📅 ЗАПИСЬ два", team=True)
    to_artem = [p.get("text") or "" for ch, n, p, m in SENT[n0:] if ch == 777 and n == "SendMessage"]
    expect(sum("ЗАПИСЬ раз" in t for t in to_artem) == 1 and sum("ЗАПИСЬ два" in t for t in to_artem) == 1,
           "бот не может писать в группу — заявки всё равно приходят Артёму")
    expect(sum("Не могу писать в рабочую группу" in t and "chat not found" in t for t in to_artem) == 1,
           "Артёму — предупреждение с текстом ошибки, один раз")
    B._team_warned.clear()
    n0 = len(SENT)
    await B.check_team_chats(bot)
    expect(any("Не могу писать в рабочую группу" in (p.get("text") or "") for ch, n, p, m in SENT[n0:] if ch == 777),
           "при запуске бот проверяет группу и предупреждает Артёма")
    FAIL_CHATS.clear()
    # группа стала супергруппой — новый номер подхватывается сам и запоминается
    MIGRATE[-1001] = -1009999
    n0 = len(SENT)
    await B.notify_team(bot, 9, "📅 ЗАПИСЬ после смены номера", team=True)
    await settle()
    expect(any(ch == -1009999 and "смены номера" in (p.get("text") or "") for ch, n, p, m in SENT[n0:]),
           "группа сменила номер (супергруппа) — заявка ушла по новому номеру")
    expect(B.group_id() == -1009999 and db.kv_get("work_chat_id") == "-1009999", "новый номер группы запомнен в базе")
    with db._Ctx() as c:
        c.execute(db._q("SELECT message_id FROM relay WHERE chat_id=%s ORDER BY message_id DESC LIMIT 1"), (-1009999,))
        rid = db._one(c)["message_id"]
    out = await feed(9, text="Ответ из новой группы", chat_id=-1009999, reply_to=rid)
    expect(any(ch == 9 and "Ответ из новой группы" in (p.get("text") or "") for ch, n, p, m in out),
           "ответ из группы с новым номером дошёл человеку")
    MIGRATE.clear()
    B._group["id"] = None
    db.kv_set("work_chat_id", "0")
    FAIL_CHATS.clear()
    k = M.all_keys()[0]
    M.BOT_ID = 999
    expect(M._get(k) is None, "у другого бота свой кэш: file_id прежнего бота не используются")
    M.BOT_ID = bot.id


async def main():
    if os.path.exists(DB_FILE):
        os.remove(DB_FILE)
    if db.PG:      # чистая тестовая база Postgres
        with db._Ctx() as c:
            c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    migrate.run()
    migrate.run()   # повторный запуск безопасен
    import media
    media.load()
    await flow_team()
    await flow_partner()
    await flow_under18()
    await flow_red_and_links()
    await flow_materials()
    media_check()
    screen_check()
    await cache_check()
    await double_tap_check()
    await new_bot_check()
    vids = [p.get("caption") or "" for ch, n, p, m in SENT if n == "SendVideo"]
    expect(any("опыт эфиров" in c.lower() and "Вопрос" in c for c in vids), "вопрос анкеты про опыт эфиров — видео баттла (В-08)")
    expect(any("3 вопроса перед консультацией" in c for c in vids), "перед консультацией — видео баттла (В-09), вопрос в подписи")
    errs = []
    with db._Ctx() as c:
        c.execute("SELECT details FROM events WHERE event='error'")
        errs = [r["details"] for r in db._all(c)]
    expect(not errs, "ошибок в журнале нет" + (f": {errs[:3]}" if errs else ""))
    ms = [t for _, t, n in TIMES]
    ms.sort()
    print(f"\nВремя обработки нажатия внутри бота (без сети Telegram), {len(ms)} нажатий: "
          f"середина {ms[len(ms) // 2]:.0f} мс, 95% — до {ms[int(len(ms) * .95)]:.0f} мс, худшее {ms[-1]:.0f} мс")
    sends = sorted({n for _, _, n in TIMES})
    print(f"Сообщений человеку на одно действие: от {min(sends)} до {max(sends)}")
    print("\nИТОГ:", "всё прошло ✅" if not PROBLEMS else f"проблем: {len(PROBLEMS)}")
    for p in PROBLEMS:
        print("  •", p)
    json.dump({"times": TIMES, "problems": PROBLEMS}, open(os.path.join(HERE, "last_run.json"), "w", encoding="utf-8"), ensure_ascii=False)
    await bot.session.close()
    return 1 if PROBLEMS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

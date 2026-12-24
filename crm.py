"""CRM внутри бота (24.12.2026): сделки, комментарии, задачи, передача Денису.
Отдельный модуль: воронка, запись на разговор и пересылка сообщений живут в bot.py и от него не зависят.
Кнопки CRM видят только Артём и Денис в личке с ботом; в рабочую группу карточки уходят без кнопок, как раньше.
Комментарий пишется только в ответ на вопрос бота — ответ на карточку заявки по-прежнему уходит девушке."""
import asyncio
import html
import logging
import re
import time
from datetime import datetime, timedelta

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import BaseFilter, Command
from aiogram.types import (BotCommand, BotCommandScopeChat, CallbackQuery, ForceReply, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

import config
import content as C
import db

log = logging.getLogger("tu.crm")
router = Router()
_lock = asyncio.Lock()          # действия команды — по одному: двойное нажатие не создаёт дублей

NAMES = {"artem": "Артём", "denis": "Денис", "bot": "Бот"}
TO = {"artem": "Артёму", "denis": "Денису"}
OTHER = {"artem": "denis", "denis": "artem"}
STAGES = {"new": "Новая", "contact": "Связались", "meet": "Разговор назначен", "think": "Думает", "agree": "Согласна",
          "accept": "Принял", "call": "Созвон", "contract": "Договор", "pay": "Оплата или старт", "live": "Работает",
          "later": "Вернуться позже", "lost": "Отказ"}
FLOW = {"artem": ["new", "contact", "meet", "think", "agree"], "denis": ["accept", "call", "contract", "pay", "live"]}
CLOSED = ("live", "lost")
OFFERS = {"partner": "Партнёр 345 000 ₽ сразу", "prepay": "Предоплата от 50 000 ₽", "buyout": "Старт с выкупом 490 000 ₽",
          "none": "Ещё не решили"}
REASONS = ["Не отвечает", "Передумала", "Дорого", "Нет времени", "Младше 18", "Не подходит", "Ушла к другим", "Другое"]
CARD = "📇"                     # с этого знака начинается карточка сделки
TALK_AFTER = 1800               # через сколько после начала разговора спросить, как прошёл
REASK_AFTER = 3600              # не ответили на «Какой следующий шаг?» — один раз напомнить
CONTACT = "Связаться"           # задача, которую бот сам ставит по заявке без записи на разговор
# сделка открыта, у неё нет ни задачи, ни будущего разговора, и она не ждёт, пока Денис примет (аргумент — «сейчас»)
IDLE = ("d.stage NOT IN ('live','lost') AND NOT (d.owner='denis' AND d.accepted_ts IS NULL) "
        "AND NOT EXISTS (SELECT 1 FROM leads x WHERE x.id=d.lead_id AND x.status IN ('записана','перенесена') AND x.slot_ts>=%s) "
        "AND NOT EXISTS (SELECT 1 FROM deal_tasks t WHERE t.deal_id=d.id AND t.status='pending')")
PROMPT_FRESH = 600              # ответ без «Ответить» принимаем 10 минут после вопроса
HANDOFF_WAIT = 86400
DIGEST_FROM, DIGEST_TO = 9 * 60, 12 * 60       # утренний список, минуты от полуночи по Москве
WD = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
PAGE = 8
IDLE_PAGE = 6
esc = lambda x: html.escape(str(x or ""), quote=False)      # noqa: E731


# ---------------- база ----------------
def rows(sql, *args):
    with db._Ctx() as c:
        c.execute(db._q(sql), args)
        return db._all(c)


def one(sql, *args):
    r = rows(sql, *args)
    return r[0] if r else None


def run(sql, *args):
    with db._Ctx() as c:
        c.execute(db._q(sql), args)
        return c.rowcount


def note(deal_id, author, text, kind="log"):
    run("INSERT INTO deal_notes(deal_id,ts,author,kind,text) VALUES(%s,%s,%s,%s,%s)", deal_id, db.now(), author, kind, text)


def get_deal(deal_id):
    """Сделка вместе с данными заявки."""
    return one("SELECT d.*, l.name, l.username, l.phone, l.branch, l.answers, l.way, l.slot_ts, l.source, l.status AS lead_status "
               "FROM deals d JOIN leads l ON l.id=d.lead_id WHERE d.id=%s", deal_id)


def update(deal_id, **kw):
    kw["updated_ts"] = db.now()
    run(f"UPDATE deals SET {', '.join(k + '=%s' for k in kw)} WHERE id=%s", *kw.values(), deal_id)


def sync_lead(uid):
    """Заявка сохранена → завести или подвинуть сделку. Возвращает id сделки."""
    lead = db.lead_get_open(uid)
    if not lead:
        return None
    booked = lead["status"] in ("записана", "перенесена")
    stage = "meet" if booked else "new"
    t = db.now()
    made = run("INSERT INTO deals(lead_id,user_id,owner,stage,created_ts,updated_ts) VALUES(%s,%s,'artem',%s,%s,%s) "
               "ON CONFLICT(lead_id) DO NOTHING", lead["id"], uid, stage, t, t)
    d = one("SELECT * FROM deals WHERE lead_id=%s", lead["id"])
    if booked:
        run("UPDATE deal_tasks SET status='cancelled' WHERE deal_id=%s AND author='bot' AND text=%s AND status='pending'", d["id"], CONTACT)
    elif made == 1 or d["stage"] == "lost":
        run("INSERT INTO deal_tasks(deal_id,owner,author,text,due_ts,status,later,created_ts) VALUES(%s,'artem','bot',%s,%s,'pending',0,%s)",
            d["id"], CONTACT, contact_due(), t)
    if made == 1:
        return d["id"]
    if d["stage"] == "lost":
        update(d["id"], stage=stage, owner="artem", lost_reason=None, handed_ts=None, accepted_ts=None, delivered=0, nudged=0)
        note(d["id"], "bot", "Снова оставила заявку — сделка открыта")
    elif booked and d["stage"] != "live":
        if d["owner"] == "artem" and d["stage"] in ("new", "contact", "think", "later"):
            update(d["id"], stage="meet")
        note(d["id"], "bot", f"Записалась на разговор: {when(lead['slot_ts'])}" if lead["slot_ts"] else "Записалась на разговор")
    return d["id"]


def contact_due(now=None):
    """Через час; если выходит на ночь (21:00–10:00 по Москве) — на ближайшие 10:00."""
    d = (now or msk(time.time())) + timedelta(hours=1)
    if d.hour >= 21:
        d = (d + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    elif d.hour < 10:
        d = d.replace(hour=10, minute=0, second=0, microsecond=0)
    return int(d.timestamp())


def backfill():
    """Сделки для заявок, пришедших до CRM. Тихо: ни уведомлений, ни вопросов, ни задач — только в утренней сводке."""
    t = db.now()
    return run("INSERT INTO deals(lead_id,user_id,owner,stage,talk_asked,created_ts,updated_ts) "
               "SELECT l.id, l.user_id, 'artem', CASE WHEN l.status IN ('записана','перенесена') THEN 'meet' ELSE 'new' END, l.slot_ts, "
               "COALESCE(l.ts,%s), COALESCE(l.updated_ts,l.ts,%s) FROM leads l "
               "WHERE l.status<>'не актуально' AND NOT EXISTS (SELECT 1 FROM deals d WHERE d.lead_id=l.id)", t, t)


def open_tasks(deal_id):
    return rows("SELECT * FROM deal_tasks WHERE deal_id=%s AND status='pending' ORDER BY due_ts", deal_id)


# ---------------- кто есть кто ----------------
_staff = {"denis": None}


def staff_id(role):
    if role == "artem":
        return config.ARTEM_CHAT_ID or None
    if _staff["denis"] is None:
        _staff["denis"] = config.DENIS_CHAT_ID or int(db.kv_get("crm_denis_id") or 0)
    return _staff["denis"] or None


def role_of(uid):
    return next((r for r in ("artem", "denis") if uid and staff_id(r) == uid), None)


async def find_denis(bot):
    """Денис уже нажимал /start раньше — берём его номер из базы. Ник сверяем с Telegram и запоминаем номер навсегда."""
    if await asyncio.to_thread(staff_id, "denis"):
        return
    for u in await asyncio.to_thread(rows, "SELECT user_id FROM users WHERE LOWER(username)=%s ORDER BY last_seen DESC",
                                     config.DENIS_USERNAME):
        chat = await bot.get_chat(u["user_id"])
        if (getattr(chat, "username", None) or "").lower() == config.DENIS_USERNAME:
            return await register_denis(bot, u["user_id"])


async def register_denis(bot, uid):
    await asyncio.to_thread(db.kv_set, "crm_denis_id", str(uid))
    _staff["denis"] = uid
    await set_commands(bot, uid)
    await tell(bot, "denis", "👋 Денис, ты подключён к сделкам TeamUniverse.\n\nКогда Артём передаст сделку, сюда придёт карточка "
                             "с кнопкой «Принял».\n/deals — все сделки\n/tasks — твои задачи")
    await tell(bot, "artem", "✅ Денис подключён к CRM — сделки можно передавать.")
    for d in await asyncio.to_thread(rows, "SELECT id FROM deals WHERE owner='denis' AND accepted_ts IS NULL AND delivered=0"):
        await deliver(bot, d["id"])


async def on_start(bot, user):
    """Вызывается после /start. Для всех, кроме Дениса, ничего не делает."""
    try:
        if (user.username or "").lower() == config.DENIS_USERNAME and not await asyncio.to_thread(staff_id, "denis"):
            await register_denis(bot, user.id)
    except Exception as e:
        log.warning(f"подключение Дениса: {e}")


async def set_commands(bot, uid):
    try:
        await bot.set_my_commands([BotCommand(command="deals", description="📇 Сделки"),
                                   BotCommand(command="tasks", description="📌 Мои задачи"),
                                   BotCommand(command="start", description="🚀 Начать заново"),
                                   BotCommand(command="menu", description="☰ Меню")], scope=BotCommandScopeChat(chat_id=uid))
    except Exception as e:
        log.warning(f"команды CRM для {uid}: {e}")


async def tell(bot, role, text, markup=None):
    """Сообщение Артёму или Денису. True — дошло, False — не дошло, None — сбой сети, стоит повторить."""
    chat = await asyncio.to_thread(staff_id, role)
    if not chat:
        return False
    try:
        await bot.send_message(chat, text, reply_markup=markup)
        return True
    except (TelegramNetworkError, TelegramRetryAfter) as e:
        log.warning(f"CRM → {role}: {e}")
        return None
    except Exception as e:
        log.warning(f"CRM → {role}: {e}")
        return False


# ---------------- тексты и кнопки ----------------
def kb(rs):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=a, style="primary") for t, a in r]
                                                 for r in rs if r])


def msk(ts):
    return datetime.fromtimestamp(ts, config.MSK)


def when(ts):
    d = msk(ts)
    return f"{WD[d.weekday()]} {d:%d.%m %H:%M}"


def who(d):
    return (d.get("name") or "").strip() or "Без имени"


def waiting(d):
    return d["owner"] == "denis" and not d["accepted_ts"] and d["stage"] not in CLOSED


def stage_text(d):
    s = STAGES.get(d["stage"], d["stage"])
    if d["stage"] == "lost" and d["lost_reason"]:
        s += f" · {d['lost_reason']}"
    return s + (" · ⏳ ждёт Дениса" if waiting(d) else "")


def card_text(d, full=False):
    link = f"@{esc(d['username'])}" if d["username"] else f"<a href=\"tg://user?id={d['user_id']}\">профиль</a>"
    L = [f"{CARD} <b>{esc(who(d))}</b> · {link}", f"Этап: <b>{esc(stage_text(d))}</b>", f"Ведёт: {NAMES[d['owner']]}"]
    if d["offer"]:
        L.append(f"Вариант входа: {OFFERS.get(d['offer'], d['offer'])}")
    if d["phone"]:
        L.append(f"Телефон: {esc(d['phone'])}")
    if d["slot_ts"]:
        L.append(f"Разговор: {when(d['slot_ts'])} (МСК) · {'звонок' if d['way'] == 'call' else 'переписка'}")
    L.append(f"Источник: {esc(d['source'] or '—')}")
    if full:
        try:
            ans = db.json.loads(d["answers"] or "{}")
        except ValueError:
            ans = {}
        if ans:
            L += ["", "<b>Ответы</b>"] + [f"• {esc(k)}: {esc(str(v)[:80])}" for k, v in list(ans.items())[:14]]
    tasks = open_tasks(d["id"])
    if tasks:
        L += ["", "<b>Задачи</b>"] + [f"{'🔴' if t['due_ts'] < time.time() else '📌'} {when(t['due_ts'])} · "
                                      f"{esc(t['text'][:100])} · {NAMES[t['owner']]}" for t in tasks[:5]]
    sql = "SELECT * FROM deal_notes WHERE deal_id=%s" + ("" if full else " AND kind='note'") + " ORDER BY id DESC LIMIT %s"
    room, hist = 3700 - sum(len(x) for x in L), []      # предел сообщения — 4096 знаков: лишнее отбрасываем со старых записей
    for n in rows(sql, d["id"], 15 if full else 3):
        cut = n["text"][:1000] + ("…" if len(n["text"]) > 1000 else "")
        line = f"{'💬' if n['kind'] == 'note' else '▫️'} {msk(n['ts']):%d.%m %H:%M} {NAMES.get(n['author'], '')}: {esc(cut)}"
        if len(line) > room:
            break
        room -= len(line) + 1
        hist.insert(0, line)
    if hist:
        L += ["", "<b>История</b>" if full else "<b>Комментарии</b> (видит только команда)"] + hist
    return "\n".join(L)


def main_kb(d, role, is_card=False):
    i = d["id"]
    mine = d["owner"] == role
    talk = [("💬 Комментарий", f"crm:c:{i}"), ("📌 Задача", f"crm:t:{i}")]
    more = ("📜 История", f"crm:n:{i}") if is_card else ("📇 Карточка", f"crm:o:{i}")
    if d["stage"] in CLOSED:
        return kb([talk[:1] + [more], [("↩️ Вернуть в работу", f"crm:ro:{i}")] if mine else []])
    if waiting(d):
        return kb([[("✅ Принял", f"crm:a:{i}"), ("↩️ Вернуть", f"crm:r:{i}")] if mine else [("Отменить передачу", f"crm:u:{i}")],
                   talk, [more]])
    if not mine:
        return kb([talk, [more]])
    return kb([[(f"Этап: {STAGES[d['stage']]}", f"crm:st:{i}")], talk,
               [("➡️ Передать Денису", f"crm:h:{i}")] if role == "artem" else [("↩️ Вернуть Артёму", f"crm:r:{i}")],
               [("🏁 Завершить", f"crm:f:{i}"), more]])


def back(i):
    return [("◀ Назад", f"crm:b:{i}")]


def offer_kb(i):
    return kb([[(t, f"crm:ho:{i}:{k}")] for k, t in OFFERS.items()] + [back(i)])


def finish_kb(i, role):
    b = [(r, f"crm:fl:{i}:{n}") for n, r in enumerate(REASONS)]
    return kb([[("✅ Работает", f"crm:ss:{i}:live")] if role == "denis" else [], [("🕒 Вернуться позже", f"crm:fz:{i}")]]
              + [b[k:k + 2] for k in range(0, len(b), 2)] + [back(i)])


def task_line(t, d):
    return f"{esc(t['text'])}\n{esc(who(d))} · {esc(stage_text(d))}"


TIMES = ["10:00", "13:00", "16:00", "19:00"]


def date_kb(tid):
    return kb([[("Сегодня", f"crm:td:{tid}:0"), ("Завтра", f"crm:td:{tid}:1")],
               [("Через 3 дня", f"crm:td:{tid}:3"), ("Через неделю", f"crm:td:{tid}:7")], [("Своя дата", f"crm:tc:{tid}")]])


def time_kb(tid, day, now=None):
    """Время для выбранного дня; прошедшие часы сегодняшнего дня не предлагаем."""
    now = now or msk(time.time())
    ymd = f"{day:%Y%m%d}"
    b = [(t, f"crm:tt:{tid}:{ymd}:{t.replace(':', '')}") for t in TIMES if at(day, t) > now]
    return kb([b[k:k + 2] for k in range(0, len(b), 2)] + [[("Своё время", f"crm:th:{tid}:{ymd}")], [("◀ Другой день", f"crm:tb:{tid}")]])


def time_ask(t, day):
    return f"{esc(t['text'])}\n📅 <b>{WD[day.weekday()]} {day:%d.%m}</b> — во сколько напомнить? (МСК)"


def at(day, hhmm):
    h, m = hhmm.split(":")
    return datetime(day.year, day.month, day.day, int(h), int(m), tzinfo=config.MSK)


def parse_time(text):
    """«15:30», «15.30», «в 15» → «15:30». Мусор — None."""
    m = re.fullmatch(r"(?:в\s+)?(\d{1,2})(?:[:. ](\d{2}))?", text.strip().lower())
    if not m or int(m[1]) > 23 or int(m[2] or 0) > 59:
        return None
    return f"{int(m[1]):02d}:{m[2] or '00'}"


def parse_date(text, now=None):
    """«28.12», «28.12 15:00», «28.12.2026 15:00», «завтра 12:00», «15:00» → (день, «ЧЧ:ММ» или None). Мусор и прошлое — None."""
    now = now or msk(time.time())
    m = re.fullmatch(r"(?:(сегодня|завтра|послезавтра)|(\d{1,2})[./](\d{1,2})(?:[./](\d{4}|\d{2}))?)?"
                     r"(?:(?:^|\s+)(?:в\s+)?(\d{1,2}:\d{2}))?", text.strip().lower())
    if not m or not any(m.groups()):
        return None
    word, dd, mm, yy, hhmm = m.groups()
    t = parse_time(hhmm) if hhmm else None
    if hhmm and not t:
        return None
    try:
        if dd:
            y = int(yy) + (2000 if len(yy) == 2 else 0) if yy else now.year
            day = datetime(y, int(mm), int(dd)).date()
            if not yy and day < now.date():
                day = day.replace(year=y + 1)
        else:
            day = (now + timedelta(days={"завтра": 1, "послезавтра": 2}.get(word, 0))).date()
    except ValueError:
        return None
    if day < now.date() or (t and at(day, t) <= now):
        return None
    return day, t


# ---------------- действия ----------------
async def send_card(bot, chat, role, deal_id, full=False, prefix="", markup=None):
    d = await asyncio.to_thread(get_deal, deal_id)
    if d:
        text = await asyncio.to_thread(card_text, d, full)
        await bot.send_message(chat, text + (f"\n\n{prefix}" if prefix else ""), reply_markup=markup or main_kb(d, role, True))


async def ask(bot, chat, kind, ref, text, extra=()):
    """Вопрос, на который отвечают текстом."""
    await bot.send_message(chat, text, reply_markup=kb([[*extra, ("Отмена", "crm:x")]]))
    m = await bot.send_message(chat, "✍️ Жду текст:", reply_markup=ForceReply(input_field_placeholder="Напиши здесь"))
    await asyncio.to_thread(run, "DELETE FROM crm_prompts WHERE chat_id=%s", chat)       # ждём ответ только на последний вопрос
    await asyncio.to_thread(run, "INSERT INTO crm_prompts(chat_id,message_id,kind,ref,ts) VALUES(%s,%s,%s,%s,%s)",
                            chat, m.message_id, kind, ref, db.now())


def step_btns(d):
    i = d["id"]
    return [("📌 Задача", f"crm:t:{i}"), ("➡️ Денису", f"crm:oh:{i}") if d["owner"] == "artem" else ("↩️ Артёму", f"crm:r:{i}"),
            ("🏁 Закрыть", f"crm:of:{i}")]


async def ask_step(bot, deal_id, again=False):
    """«Какой следующий шаг?» — тому, кто ведёт сделку, и только если шага действительно нет."""
    now = db.now()
    if not await asyncio.to_thread(one, f"SELECT d.id FROM deals d WHERE d.id=%s AND {IDLE}", deal_id, now):
        return
    d = await asyncio.to_thread(get_deal, deal_id)
    if not again:
        await asyncio.to_thread(run, "UPDATE deals SET asked_ts=%s, reasked=0 WHERE id=%s", now, deal_id)
    await tell(bot, d["owner"], ("⏳ Сделка всё ещё без следующего шага\n" if again else "") +
               f"❗ <b>{esc(who(d))}</b> · {esc(stage_text(d))}. Какой следующий шаг?", kb([step_btns(d)]))


async def deliver(bot, deal_id):
    """Карточка переданной сделки — Денису."""
    d = await asyncio.to_thread(get_deal, deal_id)
    text = "🤝 <b>Артём передал тебе сделку</b>\n\n" + await asyncio.to_thread(card_text, d, True)
    ok = await tell(bot, "denis", text, main_kb(d, "denis", True))
    if ok:
        await asyncio.to_thread(run, "UPDATE deals SET delivered=1 WHERE id=%s", deal_id)
    return ok


async def handoff(bot, chat, deal_id, comment):
    now = db.now()
    n = await asyncio.to_thread(run, "UPDATE deals SET owner='denis', stage='agree', handed_ts=%s, accepted_ts=NULL, delivered=0, "
                                     "nudged=0, updated_ts=%s WHERE id=%s AND owner='artem' AND stage NOT IN ('live','lost')",
                                now, now, deal_id)
    if not n:
        return await bot.send_message(chat, "Эта сделка уже передана или закрыта.")
    if comment:
        await asyncio.to_thread(note, deal_id, "artem", comment, "note")
    await asyncio.to_thread(note, deal_id, "artem", "Передал сделку Денису")
    await asyncio.to_thread(run, "UPDATE deal_tasks SET owner='denis' WHERE deal_id=%s AND status IN ('pending','draft')", deal_id)
    if await deliver(bot, deal_id):
        text = "✅ Передал Денису. Напишу, когда он примет. Её сообщения боту теперь приходят только ему."
    elif not await asyncio.to_thread(staff_id, "denis"):
        text = ("⏳ Сделка закреплена за Денисом, но он ещё не нажал /start в боте. "
                "Карточка придёт ему сразу, как нажмёт.")
    else:
        text = "⚠️ Сделка закреплена за Денисом, но сообщение ему не дошло. Предупреди его сам: сделка есть у него в /deals."
    await bot.send_message(chat, text)


async def give_back(bot, chat, deal_id, reason):
    n = await asyncio.to_thread(run, "UPDATE deals SET owner='artem', stage='contact', handed_ts=NULL, accepted_ts=NULL, updated_ts=%s "
                                     "WHERE id=%s AND owner='denis' AND stage NOT IN ('live','lost')", db.now(), deal_id)
    if not n:
        return await bot.send_message(chat, "Эта сделка уже не у тебя или закрыта.")
    await asyncio.to_thread(note, deal_id, "denis", f"Вернул Артёму: {reason}", "note")
    await asyncio.to_thread(run, "UPDATE deal_tasks SET owner='artem' WHERE deal_id=%s AND status IN ('pending','draft')", deal_id)
    d = await asyncio.to_thread(get_deal, deal_id)
    ok = await tell(bot, "artem", f"↩️ <b>Денис вернул сделку</b>\nПричина: {esc(reason[:1000])}\n\n"
                    + await asyncio.to_thread(card_text, d), main_kb(d, "artem", True))
    await bot.send_message(chat, "✅ Вернул Артёму." if ok else "⚠️ Сделка снова у Артёма, но сообщение ему не дошло. Напиши ему сам.")
    await ask_step(bot, deal_id)


async def set_due(bot, chat, role, tid, ts):
    t = await asyncio.to_thread(one, "SELECT * FROM deal_tasks WHERE id=%s", tid)
    d = t and await asyncio.to_thread(get_deal, t["deal_id"])
    if not d or t["status"] not in ("draft", "pending"):
        return await bot.send_message(chat, "Эта задача уже закрыта.")
    if d["stage"] in CLOSED:
        return await bot.send_message(chat, "Сделка закрыта — сначала верни её в работу.")
    new = t["status"] == "draft"
    await asyncio.to_thread(run, "UPDATE deal_tasks SET due_ts=%s, status='pending', reminded_ts=NULL WHERE id=%s", ts, tid)
    if t["later"] and new:
        await asyncio.to_thread(update, d["id"], stage="later")
    await asyncio.to_thread(note, d["id"], role, f"{'Задача' if new else 'Перенёс задачу'}: {t['text']} — {when(ts)}")
    await bot.send_message(chat, f"📌 {when(ts)} (МСК) напомню{'' if t['owner'] == role else ' ' + TO[t['owner']]}:\n"
                                 f"{esc(t['text'])}", reply_markup=kb([[("📇 Карточка", f"crm:o:{d['id']}")]]))
    if new and t["owner"] != role:
        await tell(bot, t["owner"], f"📌 <b>{NAMES[role]} поставил тебе задачу</b> на {when(ts)}\n{task_line(t, d)}", task_kb(t))


def task_kb(t):
    return kb([[("✅ Готово", f"crm:tk:{t['id']}"), ("⏰ Перенести", f"crm:tm:{t['id']}")], [("📇 Карточка", f"crm:o:{t['deal_id']}")]])


def new_task(deal_id, role, text, later=0):
    owner = one("SELECT owner FROM deals WHERE id=%s", deal_id)["owner"]
    run("DELETE FROM deal_tasks WHERE status='draft' AND author=%s", role)       # брошенные черновики
    return one("INSERT INTO deal_tasks(deal_id,owner,author,text,status,later,created_ts) VALUES(%s,%s,%s,%s,'draft',%s,%s) RETURNING id",
               deal_id, owner, role, text, later, db.now())["id"]


# ---------------- списки ----------------
def deals_view(role, tab, page=0):
    cond, args = "d.stage NOT IN ('live','lost')", []
    if tab in OTHER:
        cond += " AND d.owner=%s"
        args = [tab]
    elif tab == "closed":
        cond = "d.stage IN ('live','lost')"
    ds = rows("SELECT d.*, l.name FROM deals d JOIN leads l ON l.id=d.lead_id WHERE " + cond +
              " ORDER BY d.updated_ts DESC, d.id DESC", *args)
    page = max(0, min(page, (len(ds) - 1) // PAGE)) if ds else 0
    title = {role: "Мои сделки", OTHER[role]: f"Сделки: {NAMES[OTHER[role]]}", "all": "Все сделки", "closed": "Закрытые"}[tab]
    L = [f"🗂 <b>{title}</b> — {len(ds)}"]
    for s, name in STAGES.items():
        n = sum(1 for d in ds if d["stage"] == s)
        if n:
            L.append(f"{name}: {n}")
    w = sum(1 for d in ds if waiting(d))
    if w:
        L.append(f"⏳ Ждут, пока Денис примет: {w}")
    if not ds:
        L.append("Пока пусто.")
    out = [[(f"{'⏳ ' if waiting(d) else ''}{who(d)[:15]} · {STAGES[d['stage']]}"[:34], f"crm:o:{d['id']}")]
           for d in ds[page * PAGE:(page + 1) * PAGE]]
    nav = ([("◀", f"crm:l:{tab}:{page - 1}")] if page else []) + ([("▶", f"crm:l:{tab}:{page + 1}")] if (page + 1) * PAGE < len(ds) else [])
    tabs = [("Мои", role), (NAMES[OTHER[role]], OTHER[role]), ("Все", "all"), ("Закрытые", "closed")]
    b = [((f"• {t}" if k == tab else t), f"crm:l:{k}:0") for t, k in tabs]
    return "\n".join(L), kb(out + [nav, b[:2], b[2:]])


def tasks_view(role, morning=False):
    """Просрочено, разговоры и задачи на сегодня; в /tasks — ещё и то, что дальше."""
    now = time.time()
    n = msk(now)
    start = int(n.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    end = start + 86400
    ts = rows("SELECT t.*, l.name FROM deal_tasks t JOIN deals d ON d.id=t.deal_id JOIN leads l ON l.id=d.lead_id "
              "WHERE t.owner=%s AND t.status='pending' ORDER BY t.due_ts", role)
    talks = rows("SELECT d.id AS deal_id, l.name, l.slot_ts, l.way FROM deals d JOIN leads l ON l.id=d.lead_id WHERE d.owner=%s "
                 "AND d.stage NOT IN ('live','lost') AND l.status IN ('записана','перенесена') AND l.slot_ts>=%s AND l.slot_ts<%s "
                 "ORDER BY l.slot_ts", role, start, end)
    wait = rows("SELECT d.id AS deal_id, l.name FROM deals d JOIN leads l ON l.id=d.lead_id WHERE d.owner='denis' AND "
                "d.accepted_ts IS NULL AND d.stage NOT IN ('live','lost') ORDER BY d.handed_ts") if role == "denis" else []
    hm = lambda x: f"{msk(x):%H:%M}"                       # noqa: E731
    line = lambda t, w: f"• {w} · {esc(who(t)[:25])} — {esc(t['text'][:60])}"      # noqa: E731
    groups = [("🔴 Просрочено", [(t, line(t, when(t["due_ts"]))) for t in ts if t["due_ts"] < now]),
              ("📞 Разговоры сегодня", [(t, f"• {hm(t['slot_ts'])} · {esc(who(t)[:25])} — {'звонок' if t['way'] == 'call' else 'переписка'}"
                                       + (" (время прошло)" if t["slot_ts"] < now else "")) for t in talks]),
              ("📌 Задачи на сегодня", [(t, line(t, hm(t["due_ts"]))) for t in ts if now <= t["due_ts"] < end]),
              ("⏳ Прими сделку", [(t, f"• {esc(who(t)[:25])}") for t in wait])]
    if not morning:
        groups.append(("Дальше", [(t, line(t, when(t["due_ts"]))) for t in ts if t["due_ts"] >= end]))
    L = [f"☀️ <b>Доброе утро! План на {WD[n.weekday()]} {n:%d.%m}</b>" if morning else "📌 <b>Мои задачи</b>"]
    b, seen = [], set()
    for title, g in groups:
        if not g:
            continue
        L += ["", f"<b>{title}: {len(g)}</b>"] + [x for _, x in g[:8]]
        if len(g) > 8:
            L.append(f"…и ещё {len(g) - 8}")
        for t, _ in g[:4]:
            if t["deal_id"] not in seen:
                seen.add(t["deal_id"])
                b.append([(f"📇 {who(t)[:30]}", f"crm:o:{t['deal_id']}")])
    if len(L) == 1:
        L += ["", "На сегодня задач и разговоров нет." if morning else "Задач нет."]
    return "\n".join(L), kb(b + [[("🗂 Сделки", f"crm:l:{role}:0")]])


def idle_deals(role):
    """Открытые сделки без следующего шага: нет задачи, нет будущего разговора, не ждут, пока Денис примет."""
    return rows(f"SELECT d.*, l.name FROM deals d JOIN leads l ON l.id=d.lead_id WHERE d.owner=%s AND {IDLE} "
                "ORDER BY d.updated_ts DESC, d.id DESC", role, db.now())


def idle_view(role, page=0):
    """Все сделки без следующего шага, у каждой — кнопки действий. None — таких нет."""
    ds = idle_deals(role)
    if not ds:
        return None
    pages = (len(ds) - 1) // IDLE_PAGE + 1
    page = max(0, min(page, pages - 1))
    L, b = [f"❗ <b>Без следующего шага: {len(ds)}</b>" + (f" · страница {page + 1} из {pages}" if pages > 1 else ""),
            "Поставь задачу, передай или закрой:", ""], []
    for k, d in enumerate(ds[page * IDLE_PAGE:(page + 1) * IDLE_PAGE], page * IDLE_PAGE + 1):
        L.append(f"{k}. {esc(who(d)[:40])} · {esc(stage_text(d))}")
        b += [[(f"{k}. {who(d)[:28]}", f"crm:o:{d['id']}")],
              step_btns(d)]
    nav = ([("◀", f"crm:i:{page - 1}")] if page else []) + ([("▶", f"crm:i:{page + 1}")] if page + 1 < pages else [])
    return "\n".join(L), kb(b + [nav, [("🔄 Обновить", f"crm:i:{page}")]])


# ---------------- обработчики ----------------
class Staff(BaseFilter):
    """Артём или Денис в личке с ботом. Для остальных сразу «нет»."""
    async def __call__(self, ev):
        m = ev.message if isinstance(ev, CallbackQuery) else ev
        role = await asyncio.to_thread(role_of, ev.from_user.id if ev.from_user else 0)
        if not role or (m and m.chat.type != "private"):
            return False
        return {"role": role}


class Answer(BaseFilter):
    """Текст в ответ на вопрос бота («Ответить» или просто следующее сообщение в течение 10 минут)."""
    async def __call__(self, msg: Message):
        rt = msg.reply_to_message
        if rt and rt.reply_markup and any(b.callback_data == "crm:x" for row in rt.reply_markup.inline_keyboard for b in row):
            rt = None                       # ответили на сам вопрос, а не на «Жду текст»
        if rt and any((b.callback_data or "").startswith("crm:") for row in (rt.reply_markup.inline_keyboard if rt.reply_markup else [])
                      for b in row) and not await asyncio.to_thread(db.relay_get, msg.chat.id, rt.message_id):
            return {"prompt": None}         # ответ на сообщение CRM; карточка заявки есть в relay — её ответ уходит девушке
        if not rt and (not msg.text or msg.text.startswith("/") or msg.text.strip() in C.REPLY_ROUTES):
            return False
        sql, args = "SELECT * FROM crm_prompts WHERE chat_id=%s", [msg.chat.id]
        if rt:
            sql += " AND message_id=%s"
            args.append(rt.message_id)
        else:
            sql += " AND ts>%s"
            args.append(db.now() - PROMPT_FRESH)
        p = await asyncio.to_thread(one, sql, *args)
        return {"prompt": p} if p else False


@router.message(F.chat.type == "private", Command("deals"), Staff())
async def h_deals(msg: Message, role):
    text, markup = await asyncio.to_thread(deals_view, role, role)
    await msg.answer(text, reply_markup=markup)


@router.message(F.chat.type == "private", Command("tasks"), Staff())
async def h_tasks(msg: Message, role):
    text, markup = await asyncio.to_thread(tasks_view, role)
    await msg.answer(text, reply_markup=markup)
    idle = await asyncio.to_thread(idle_view, role)
    if idle:
        await msg.answer(idle[0], reply_markup=idle[1])


@router.message(F.chat.type == "private", Staff(), Answer())
async def h_answer(msg: Message, role, prompt):
    if prompt is None:
        return await msg.reply("Это сообщение никуда не ушло и не сохранилось.\n"
                               "Для команды — кнопка «💬 Комментарий». Девушке — напиши ей в личку" +
                               (" или ответь на карточку заявки." if role == "artem" else " или ответь на её сообщение."))
    text = (msg.text or "").strip()
    if not text:
        return await msg.reply("Пока понимаю только текст. Напиши сообщением.")
    bot, chat, kind, ref = msg.bot, msg.chat.id, prompt["kind"], prompt["ref"]
    async with _lock:
        if kind == "date":
            got = parse_date(text)
            if not got:
                return await msg.reply("Не понял дату. Напиши так: 28.12 15:00 — время по Москве, не в прошлом.")
            day, hhmm = got
        elif kind.startswith("time:"):
            day, hhmm = datetime.strptime(kind[5:], "%Y%m%d").date(), parse_time(text)
            if not hhmm:
                return await msg.reply("Не понял время. Напиши так: 15:30")
            if at(day, hhmm) <= msk(time.time()):
                return await msg.reply("Это время уже прошло. Напиши другое — по Москве.")
        # вопрос закрываем до действия: второе сообщение подряд не сработает дважды
        if not await asyncio.to_thread(run, "DELETE FROM crm_prompts WHERE chat_id=%s AND message_id=%s", chat, prompt["message_id"]):
            return
        if kind == "date" and not hhmm:
            t = await asyncio.to_thread(one, "SELECT * FROM deal_tasks WHERE id=%s", ref)
            await msg.reply(time_ask(t, day) if t else "Эта задача уже закрыта.", reply_markup=time_kb(ref, day) if t else None)
        elif kind == "date" or kind.startswith("time:"):
            await set_due(bot, chat, role, ref, int(at(day, hhmm).timestamp()))
        elif kind == "note":
            await asyncio.to_thread(note, ref, role, text, "note")
            d = await asyncio.to_thread(get_deal, ref)
            await msg.reply("💬 Комментарий сохранён. Девушка его не видит.", reply_markup=kb([[("📇 Карточка", f"crm:o:{ref}")]]))
            if d["owner"] != role:
                await tell(bot, d["owner"], f"💬 <b>{NAMES[role]}</b> · {esc(who(d))}:\n{esc(text[:3000])}",
                           kb([[("📇 Карточка", f"crm:o:{ref}")]]))
        elif kind == "task":
            tid = await asyncio.to_thread(new_task, ref, role, text[:500])
            await msg.reply("Когда напомнить?", reply_markup=date_kb(tid))
        elif kind == "handoff":
            await handoff(bot, chat, ref, text)
        elif kind == "return":
            await give_back(bot, chat, ref, text)


@router.callback_query(F.data.startswith("crm:"))
async def h_cb(cb: CallbackQuery):
    allowed = await Staff()(cb)
    if not allowed:
        return await cb.answer("Кнопка только для команды.")
    toast = None
    try:
        async with _lock:
            toast = await action(cb, allowed["role"], cb.data.split(":")[1:])
    finally:
        try:
            await cb.answer(toast)
        except Exception:
            pass


async def action(cb, role, p):
    bot, chat, act = cb.bot, cb.from_user.id, p[0]
    msg = cb.message if isinstance(cb.message, Message) else None
    is_card = bool(msg and (msg.text or "").startswith((CARD, "🤝", "↩️")))

    async def markup(m):
        """Меню — на том же сообщении: текст карточки заявки не трогаем."""
        try:
            if msg:
                return await bot.edit_message_reply_markup(chat_id=chat, message_id=msg.message_id, reply_markup=m)
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return
        await bot.send_message(chat, "Выбери:", reply_markup=m)

    async def edit(text, m):
        try:
            if msg:
                return await bot.edit_message_text(text, chat_id=chat, message_id=msg.message_id, reply_markup=m)
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return
        await bot.send_message(chat, text, reply_markup=m)

    if act == "x":
        await asyncio.to_thread(run, "DELETE FROM crm_prompts WHERE chat_id=%s", chat)
        await edit("Отменено.", None)
        return None
    if act == "l":
        await edit(*await asyncio.to_thread(deals_view, role, p[1], int(p[2])))
        return None

    # --- задачи: p[1] — номер задачи
    if act == "i":
        v = await asyncio.to_thread(idle_view, role, int(p[1]))
        await edit(*(v or ("✅ У всех сделок есть следующий шаг.", None)))
        return None
    if act in ("td", "tt", "th", "tb", "tc", "tk", "tm"):
        t = await asyncio.to_thread(one, "SELECT * FROM deal_tasks WHERE id=%s", int(p[1]))
        if not t or t["status"] not in ("draft", "pending"):
            return "Эта задача уже закрыта"
        if act == "td":
            day = (msk(time.time()) + timedelta(days=int(p[2]))).date()
            await edit(time_ask(t, day), time_kb(t["id"], day))
        elif act == "tb":
            await edit(f"{esc(t['text'])}\nКогда напомнить?", date_kb(t["id"]))
        elif act == "tt":
            due = at(datetime.strptime(p[2], "%Y%m%d"), f"{p[3][:2]}:{p[3][2:]}")
            if due <= msk(time.time()):
                await edit(f"{esc(t['text'])}\nКогда напомнить?", date_kb(t["id"]))
                return "Это время уже прошло"
            await markup(None)
            await set_due(bot, chat, role, t["id"], int(due.timestamp()))
        elif act == "th":
            day = datetime.strptime(p[2], "%Y%m%d")
            await ask(bot, chat, f"time:{p[2]}", t["id"], f"Во сколько напомнить {WD[day.weekday()]} {day:%d.%m}? По Москве, например 15:30")
        elif act == "tc":
            await ask(bot, chat, "date", t["id"], "Напиши дату и время по Москве: 28.12 15:00")
        elif act == "tm":
            await bot.send_message(chat, f"На когда перенести?\n{esc(t['text'])}", reply_markup=date_kb(t["id"]))
        else:
            await asyncio.to_thread(run, "UPDATE deal_tasks SET status='done', done_ts=%s WHERE id=%s", db.now(), t["id"])
            await asyncio.to_thread(note, t["deal_id"], role, f"Сделано: {t['text']}")
            await markup(None)
            await ask_step(bot, t["deal_id"])
            return "Готово"
        return None

    # --- сделки: p[1] — номер сделки
    i = int(p[1])
    d = await asyncio.to_thread(get_deal, i)
    if not d:
        return "Сделка не найдена"

    async def refresh():
        x = await asyncio.to_thread(get_deal, i)
        if is_card:
            await edit(await asyncio.to_thread(card_text, x), main_kb(x, role, True))
        else:
            await markup(main_kb(x, role))

    if act == "o":
        await send_card(bot, chat, role, i)
    elif act == "n":
        await send_card(bot, chat, role, i, full=True)
    elif act == "b":
        await refresh()
    elif act == "c":
        await ask(bot, chat, "note", i, f"💬 Комментарий к сделке «{esc(who(d))}». Видно только команде, девушке не уйдёт.")
    elif act == "t":
        if d["stage"] in CLOSED:
            return "Сделка закрыта"
        await ask(bot, chat, "task", i, f"📌 Что сделать по сделке «{esc(who(d))}»? Например: отправить договор.")
    elif act == "u":
        if role != "artem" or not waiting(d):
            await refresh()
            return "Денис уже принял сделку или она у тебя"
        await asyncio.to_thread(update, i, owner="artem", stage="agree", handed_ts=None, delivered=0)
        await asyncio.to_thread(run, "UPDATE deal_tasks SET owner='artem' WHERE deal_id=%s AND status IN ('pending','draft')", i)
        await asyncio.to_thread(note, i, role, "Отменил передачу")
        await refresh()
        if d["delivered"]:
            await tell(bot, "denis", f"Артём отменил передачу сделки «{esc(who(d))}» — делать ничего не нужно.")
        await ask_step(bot, i)
        return "Сделка снова у тебя"
    elif d["owner"] != role:
        await refresh()
        return f"Сделку ведёт {NAMES[d['owner']]}"
    elif act == "a":
        if not waiting(d):
            await refresh()
            return "Уже принята"
        await asyncio.to_thread(update, i, stage="accept", accepted_ts=db.now())
        await asyncio.to_thread(note, i, role, "Принял сделку")
        await refresh()
        await tell(bot, "artem", f"✅ Денис принял сделку «{esc(who(d))}».", kb([[("📇 Карточка", f"crm:o:{i}")]]))
        await ask_step(bot, i)
        return "Сделка твоя"
    elif act == "r":
        if role != "denis":
            return None
        await ask(bot, chat, "return", i, f"↩️ Почему возвращаешь сделку «{esc(who(d))}»? Артём увидит причину.")
    elif act == "ro":
        if d["stage"] in CLOSED:
            back_to = "contact" if role == "artem" else "accept"
            await asyncio.to_thread(update, i, stage=back_to, lost_reason=None)
            await asyncio.to_thread(note, i, role, "Вернул в работу")
        await refresh()
        await ask_step(bot, i)
        return "Сделка в работе"
    elif d["stage"] in CLOSED or waiting(d):
        await refresh()                 # старая кнопка
        return "Сначала прими сделку" if waiting(d) else "Сделка закрыта"
    elif act == "st":
        await markup(kb([[(("• " if s == d["stage"] else "") + STAGES[s], f"crm:ss:{i}:{s}")] for s in FLOW[role]] + [back(i)]))
    elif act == "ss":
        s = p[2]
        if s not in FLOW[role]:
            return None
        if s != d["stage"]:
            await asyncio.to_thread(update, i, stage=s)
            await asyncio.to_thread(note, i, role, f"Этап: {STAGES[s]}")
            if s == "live":
                await close_tasks(bot, i, role, d)
        await refresh()
        if s != d["stage"]:
            await ask_step(bot, i)
        return STAGES[s] + (". Можно передавать Денису" if s == "agree" else "")
    elif act == "ns":                           # «Не вышла на связь» после разговора
        await asyncio.to_thread(update, i, **({"stage": "contact"} if role == "artem" else {}))
        await asyncio.to_thread(note, i, role, "Не вышла на связь")
        await refresh()
        await ask_step(bot, i)
        return "Записал"
    elif act == "oh" and role == "artem":       # из списка: меню — на новой карточке, список остаётся
        await send_card(bot, chat, role, i, prefix="➡️ Передаём Денису. Какой вариант входа?", markup=offer_kb(i))
    elif act == "of":
        await send_card(bot, chat, role, i, prefix="🏁 Причина отказа или «Вернуться позже»?", markup=finish_kb(i, role))
    elif act == "h":
        if role == "artem":
            await markup(offer_kb(i))
            return "Выбери вариант входа"
    elif act == "ho":
        if role == "artem" and p[2] in OFFERS:
            await asyncio.to_thread(update, i, offer=p[2])
            await refresh()
            await ask(bot, chat, "handoff", i, f"➡️ Передаём Денису «{esc(who(d))}» · {OFFERS[p[2]]}.\nНапиши, о чём договорились.",
                      [("Без комментария", f"crm:hs:{i}")])
    elif act == "hs":
        if role == "artem":
            await asyncio.to_thread(run, "DELETE FROM crm_prompts WHERE chat_id=%s", chat)
            await markup(None)
            await handoff(bot, chat, i, "")
    elif act == "f":
        await markup(finish_kb(i, role))
        return "Выбери причину отказа или «Вернуться позже»"
    elif act == "fz":
        tid = await asyncio.to_thread(new_task, i, role, "Вернуться к разговору", 1)
        await refresh()
        await bot.send_message(chat, f"🕒 Когда вернуться к «{esc(who(d))}»?", reply_markup=date_kb(tid))
    elif act == "fl":
        reason = REASONS[int(p[2])]
        await asyncio.to_thread(update, i, stage="lost", lost_reason=reason)
        await asyncio.to_thread(note, i, role, f"Закрыл сделку: {reason}")
        await close_tasks(bot, i, role, d)
        await refresh()
        if d["slot_ts"] and d["slot_ts"] > time.time():
            await bot.send_message(chat, f"⚠️ У «{esc(who(d))}» осталась запись на {when(d['slot_ts'])} (МСК). CRM её не отменяет: "
                                         "бот напомнит девушке о разговоре. Предупреди её сам.")
        return "Сделка закрыта"
    return None


async def close_tasks(bot, deal_id, role, d):
    await asyncio.to_thread(run, "UPDATE deal_tasks SET status='cancelled' WHERE deal_id=%s AND status IN ('pending','draft')", deal_id)
    if role == "denis":
        x = await asyncio.to_thread(get_deal, deal_id)
        await tell(bot, "artem", f"🏁 Денис завершил сделку «{esc(who(d))}»: {esc(stage_text(x))}.", kb([[("📇 Карточка", f"crm:o:{deal_id}")]]))


# ---------------- связь с bot.py ----------------
async def owner_of(uid):
    """Кто ведёт сделку девушки: artem / denis. Ошибка или сделки нет — artem, как было до CRM."""
    try:
        d = await asyncio.to_thread(one, "SELECT owner FROM deals WHERE user_id=%s ORDER BY id DESC LIMIT 1", uid)
        return d["owner"] if d else "artem"
    except Exception as e:
        log.warning(f"чья сделка {uid}: {e}")
        return "artem"


async def lead_kb(uid):
    """Сделка по сохранённой заявке и кнопки для карточки Артёма. Любая ошибка — карточка уйдёт без кнопок, как раньше."""
    try:
        i = await asyncio.to_thread(sync_lead, uid)
        d = i and await asyncio.to_thread(get_deal, i)
        return main_kb(d, "artem") if d else None
    except Exception as e:
        log.warning(f"сделка по заявке {uid}: {e}")
        return None


async def tick(bot):
    """Напоминания о задачах, непринятые сделки, утренний список."""
    now = db.now()
    for t in await asyncio.to_thread(rows, "UPDATE deal_tasks SET reminded_ts=%s WHERE status='pending' AND due_ts<=%s "
                                           "AND reminded_ts IS NULL RETURNING *", now, now):
        d = await asyncio.to_thread(get_deal, t["deal_id"])
        ok = await tell(bot, t["owner"], f"⏰ <b>Задача</b>\n{task_line(t, d)}", task_kb(t))
        if ok is None:
            await asyncio.to_thread(run, "UPDATE deal_tasks SET reminded_ts=NULL WHERE id=%s AND reminded_ts=%s", t["id"], now)
        elif not ok and t["owner"] == "denis":
            await tell(bot, "artem", f"⚠️ Не смог напомнить Денису о задаче:\n{task_line(t, d)}")
    for x in await asyncio.to_thread(rows, "UPDATE deals SET nudged=1 WHERE owner='denis' AND accepted_ts IS NULL AND nudged=0 "
                                           "AND stage NOT IN ('live','lost') AND handed_ts<=%s RETURNING id", now - HANDOFF_WAIT):
        d = await asyncio.to_thread(get_deal, x["id"])
        await tell(bot, "denis", f"⏳ Сделка «{esc(who(d))}» ждёт тебя уже сутки.", main_kb(d, "denis"))
        await tell(bot, "artem", f"⏳ Денис сутки не принимает сделку «{esc(who(d))}».", main_kb(d, "artem"))
    # разговор начался полчаса назад: как прошёл? (этап уже сменили — не спрашиваем)
    for x in await asyncio.to_thread(rows, "UPDATE deals SET talk_asked=(SELECT l.slot_ts FROM leads l WHERE l.id=deals.lead_id), "
                                           "asked_ts=%s, reasked=0 WHERE stage NOT IN ('live','lost','later') AND id IN ("
                                           "SELECT d.id FROM deals d JOIN leads l ON l.id=d.lead_id WHERE l.status IN ('записана','перенесена') "
                                           "AND l.slot_ts<=%s AND l.slot_ts>%s AND (d.talk_asked IS NULL OR d.talk_asked<>l.slot_ts) "
                                           "AND ((d.owner='artem' AND d.stage='meet') OR (d.owner='denis' AND d.accepted_ts IS NOT NULL "
                                           "AND d.updated_ts<l.slot_ts))) RETURNING id", now, now - TALK_AFTER, now - 86400):
        d = await asyncio.to_thread(get_deal, x["id"])
        i = d["id"]
        b = [[("Думает", f"crm:ss:{i}:think"), ("Согласна", f"crm:ss:{i}:agree")]] if d["owner"] == "artem" else \
            [[("Созвон прошёл", f"crm:ss:{i}:call")]]
        await tell(bot, d["owner"], f"📞 <b>{esc(who(d))}</b>: как прошёл разговор в {msk(d['slot_ts']):%H:%M}?",
                   kb(b + [[("Не вышла на связь", f"crm:ns:{i}")], [("📇 Карточка", f"crm:o:{i}")]]))
    for x in await asyncio.to_thread(rows, "UPDATE deals SET reasked=1 WHERE reasked=0 AND asked_ts<=%s RETURNING id", now - REASK_AFTER):
        await ask_step(bot, x["id"], again=True)
    n = msk(now)
    if DIGEST_FROM <= n.hour * 60 + n.minute < DIGEST_TO:
        for role in ("artem", "denis"):
            key, day = f"crm_digest_{role}", f"{n:%Y-%m-%d}"
            if await asyncio.to_thread(staff_id, role) and await asyncio.to_thread(db.kv_get, key) != day:
                if await digest(bot, role) is not None:
                    await asyncio.to_thread(db.kv_set, key, day)


async def digest(bot, role):
    """Утренняя сводка: план на день, затем сделки без следующего шага. None — сбой сети, повторить."""
    ok = await tell(bot, role, *await asyncio.to_thread(tasks_view, role, True))
    idle = await asyncio.to_thread(idle_view, role) if ok else None
    if idle:
        await tell(bot, role, *idle)
    return ok


async def loop(bot):
    """Отдельный цикл: сбой CRM не останавливает напоминания девушкам."""
    try:
        if db.PG:       # Supabase: закрыть таблицы CRM от доступа через публичный API (бот ходит в базу напрямую)
            for t in ("deals", "deal_notes", "deal_tasks", "crm_prompts"):
                await asyncio.to_thread(run, f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
        n = await asyncio.to_thread(backfill)
        log.info(f"CRM: сделок по прежним заявкам заведено — {n}")
        for r in ("artem", "denis"):
            uid = await asyncio.to_thread(staff_id, r)
            if uid:
                await set_commands(bot, uid)
    except Exception as e:
        log.warning(f"CRM, запуск: {e}")
    try:
        await find_denis(bot)           # отдельно: Telegram не ответил о Денисе — остальное уже сделано, подключится по /start
    except Exception as e:
        log.warning(f"CRM, поиск Дениса: {e}")
    while True:
        try:
            await tick(bot)
        except Exception as e:
            log.warning(f"CRM, цикл: {e}")
        await asyncio.sleep(20)

"""Локальная проверка CRM на ТЕСТОВОМ боте. Запуск: python local_bot.py
Токен — в .env, строка TEST_BOT_TOKEN. База — файл local_test.sqlite3 на этом компьютере, боевая не используется.
С боевым @TeamUniverse_app (и прежним @Tik_Tok_team_bot) не запускается.
Бот отвечает и пишет только Артёму и Денису. Артём — тот, кто открыл одноразовую ссылку из окна программы; Денис — по нику.
Команды проверки: /demo — заявка-пример, /denis и /artem — сменить роль, /due — всё созрело (задачи, сутки ожидания), /morning — утренний список,
/girl — девушка из последнего примера написала боту."""
import asyncio
import os
import secrets
import sys

from dotenv import dotenv_values

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
TOKEN = (dotenv_values(".env").get("TEST_BOT_TOKEN") or "").strip()
# до импорта настроек: пустое значение в окружении сильнее .env, боевые данные сюда не попадут
os.environ.update(BOT_TOKEN=TOKEN, DATABASE_URL="", DB_PATH=os.path.join(HERE, "local_test.sqlite3"), SET_AVATAR="0", ARTEM_CHAT_ID="",
                  WORK_CHAT_ID="", LEADS_CHAT_ID="", ADMIN_IDS="", DENIS_CHAT_ID="", MEDIA_WARMUP_CHAT_ID="")

from aiogram import BaseMiddleware, Bot, Dispatcher, Router                      # noqa: E402
from aiogram.client.default import DefaultBotProperties             # noqa: E402
from aiogram.filters import Command                                 # noqa: E402
from aiogram.exceptions import TelegramConflictError                # noqa: E402
from aiogram.types import Message                                   # noqa: E402

import bot as B                                                     # noqa: E402
import crm                                                          # noqa: E402
import db                                                           # noqa: E402
import media                                                        # noqa: E402
import migrate                                                      # noqa: E402

PROD = {"teamuniverse_app", "tik_tok_team_bot"}
r = Router()
me = {"id": 0, "role": "artem", "code": secrets.token_hex(6), "denis": 0}
real_role, real_staff, real_tell = crm.role_of, crm.staff_id, crm.tell


def role_of(uid):
    return me["role"] if uid and uid == me["id"] else real_role(uid)


def staff_id(role):
    return real_staff(role) or (me["id"] if role == "denis" else None)      # настоящего Дениса нет — его роль играет Артём


async def tell(bot, role, text, markup=None):
    alone = real_staff("denis") in (None, me["id"])
    return await real_tell(bot, role, (f"👤 <i>Это сообщение видит {crm.NAMES[role]}:</i>\n" if alone else "") + text, markup)


async def on_start(bot, user):
    """Пришёл настоящий Денис: дальше его роль — у него, непринятые сделки приходят ему."""
    if (user.username or "").lower() == B.config.DENIS_USERNAME and not real_staff("denis"):
        crm.run("UPDATE deals SET delivered=0 WHERE owner='denis' AND accepted_ts IS NULL")
        await crm.register_denis(bot, user.id)


crm.role_of, crm.staff_id, crm.tell, crm.on_start = role_of, staff_id, tell, on_start


def become_artem(uid):
    me["id"] = B.config.ARTEM_CHAT_ID = uid
    B.config.ADMIN_IDS.add(uid)


def allowed():
    return {x for x in (me["id"], me["denis"], real_staff("denis")) if x}


def is_code(m):
    return bool(m and not me["id"] and m.text == f"/start {me['code']}")


class OnlyOurs(BaseMiddleware):
    """Входящие: всё, что не от Артёма и Дениса в личке, молча пропускаем — без ответа и без записи в базу."""
    async def __call__(self, handler, upd, data):
        ev = upd.message or upd.callback_query
        chat = upd.message.chat if upd.message else (upd.callback_query.message.chat if upd.callback_query and upd.callback_query.message else None)
        if not ev or not ev.from_user or not chat or chat.type != "private":
            return None
        if (ev.from_user.username or "").lower() == B.config.DENIS_USERNAME:
            me["denis"] = ev.from_user.id
        if ev.from_user.id in allowed() or is_code(upd.message):
            return await handler(upd, data)
        return None


async def only_ours_out(make_request, bot, method):
    """Исходящие: последний рубеж — отправить что-либо постороннему программа не может."""
    chat = getattr(method, "chat_id", None)
    if chat is not None and type(method).__name__ != "GetChatMember" and chat not in allowed():
        raise RuntimeError("тестовый бот пишет только Артёму и Денису — в боевом это ушло бы девушке")
    return await make_request(bot, method)


@r.message(is_code)
async def first(msg: Message):
    become_artem(msg.from_user.id)
    db.kv_set("local_artem", str(me["id"]))
    await crm.set_commands(msg.bot, me["id"])
    await msg.answer("🧪 Тестовая копия. Ты — Артём.\n\n/demo — прислать заявку-пример\n/denis — стать Денисом, /artem — обратно\n"
                     "/due — задачам и передаче «пришёл срок»\n/morning — утренний список\n/girl — девушка из последнего примера написала боту\n/deals и /tasks — сделки и задачи")


@r.message(Command("demo"), lambda m: m.from_user.id == me["id"])
async def demo(msg: Message):
    n = int(db.kv_get("local_demo") or 0) + 1
    db.kv_set("local_demo", str(n))
    uid = 1000 + n
    db.upsert_user(uid, None, f"{['Катя', 'Лена', 'Маша', 'Оля', 'Ира'][n % 5]} (пример {n})", "demo")
    s = B.new_session()
    s.update(br="partner", way="call", phone="+70000000000", ans={"Возраст": "21–24", "Часов в день": "4–6", "Желаемый доход": "100–300 тыс. ₽"})
    slots = B.free_slots(B.work_offsets(1)[0])
    await B.save_lead(msg.bot, uid, s, status="записана", notify=True, slot=int(slots[n % len(slots)].timestamp()))


@r.message(Command("artem", "denis"), lambda m: m.from_user.id == me["id"])
async def switch(msg: Message):
    me["role"] = msg.text[1:].split()[0].split("@")[0]
    await msg.answer(f"Теперь ты — {crm.NAMES[me['role']]}. /deals — его сделки.")


@r.message(Command("due"), lambda m: m.from_user.id == me["id"])
async def due(msg: Message):
    crm.run("UPDATE deal_tasks SET due_ts=%s WHERE status='pending' AND reminded_ts IS NULL", db.now() - 1)
    crm.run("UPDATE deals SET handed_ts=%s WHERE owner='denis' AND accepted_ts IS NULL", db.now() - 90000)
    crm.run("UPDATE deals SET asked_ts=%s WHERE reasked=0", db.now() - 4000)
    await msg.answer("Срок пришёл — напоминания будут в течение 20 секунд.")


@r.message(Command("girl"), lambda m: m.from_user.id == me["id"])
async def girl(msg: Message):
    uid = 1000 + int(db.kv_get("local_demo") or 0)
    if uid == 1000:
        return await msg.answer("Сначала /demo")
    await B.forward_if_lead(msg.bot, uid, "💬 Написала боту:\n«Привет! А когда можно начать?»")


@r.message(Command("morning"), lambda m: m.from_user.id == me["id"])
async def morning(msg: Message):
    await crm.digest(msg.bot, me["role"])


async def main():
    if not TOKEN:
        sys.exit(f"Нет токена тестового бота: впиши его в {os.path.join(HERE, '.env')}, строка TEST_BOT_TOKEN=")
    migrate.run()
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML", link_preview_is_disabled=True))
    info = await bot.get_me()
    stop = None
    if info.username.lower() in PROD:
        stop = f"Это токен @{info.username} — рабочий бот TeamUniverse, не запускаю. Нужен другой бот."
    elif (await bot.get_webhook_info()).url:
        stop = f"@{info.username} подключён к какому-то сервису (webhook) — не запускаю, чтобы его не сломать. Нужен другой бот."
    else:
        try:
            await bot.get_updates(offset=-1, limit=1, timeout=0)
        except TelegramConflictError:
            stop = f"@{info.username} уже запущен где-то ещё — сначала останови ту программу или возьми другого бота."
    if stop:
        await bot.session.close()
        sys.exit(stop)
    bot.session.middleware(only_ours_out)
    media.load()
    media.BOT_ID = bot.id
    if db.kv_get("local_artem"):
        become_artem(int(db.kv_get("local_artem")))
    dp = Dispatcher()
    dp.update.outer_middleware(OnlyOurs())
    dp.include_router(r)
    dp.include_router(crm.router)
    dp.include_router(B.router)
    asyncio.create_task(B.scheduler(bot))
    asyncio.create_task(crm.loop(bot))
    link = f"https://t.me/{info.username}" + ("" if me["id"] else f"?start={me['code']}")
    print(f"\nТестовый бот запущен. Открой ссылку и нажми «Начать»:\n{link}\nОстановить — Ctrl+C\n", flush=True)
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass

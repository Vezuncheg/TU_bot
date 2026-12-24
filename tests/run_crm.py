"""Проверка CRM без Telegram: сделки, комментарии, задачи, передача Денису. Запуск: python tests/run_crm.py
Стенд и заглушка Telegram — из run_flows.py (база — временный SQLite; TEST_PG=строка — Postgres)."""
import asyncio
import os
import sys
import time
from datetime import datetime

os.environ["DENIS_CHAT_ID"] = ""
import run_flows as T                                                # noqa: E402
from aiogram.types import (CallbackQuery, Chat, InlineKeyboardMarkup, Message, Update, User, Voice)   # noqa: E402

B, db, crm, C, bot, SENT = T.B, T.db, T.B.crm, T.C, T.bot, T.SENT
ART, DEN, GRP, KAT = 777, 888, -1001, 601
ok = T.expect
CHATS = {}

_real = T.FakeSession.make_request


async def fake(self, b, method, timeout=None):
    if type(method).__name__ == "GetChat" and method.chat_id in CHATS:
        return User(id=method.chat_id, is_bot=False, first_name="x", username=CHATS[method.chat_id])
    r = await _real(self, b, method, timeout)
    if isinstance(r, Message):
        SENT[-1][2]["_id"] = r.message_id
    return r
T.FakeSession.make_request = fake


async def go(upd):
    n = len(SENT)
    await T.dp.feed_update(bot, upd)
    await T.settle()
    T.check(SENT[n:])
    return SENT[n:]


def msgs(uid):
    return [p for ch, n, p, m in SENT if ch == uid and n == "SendMessage"]


def plain(t):
    return T.re.sub(r"<[^>]+>", "", t or "")


def as_msg(uid, p):
    rm = p.get("reply_markup") or {}
    return Message(message_id=p["_id"], date=datetime.now(), chat=Chat(id=uid, type="private"), text=plain(p.get("text")) or "x",
                   reply_markup=InlineKeyboardMarkup.model_validate(rm) if rm.get("inline_keyboard") else None)


def who(uid):
    return User(id=uid, is_bot=False, first_name="x", username={DEN: "Denis_TeamUniverse"}.get(uid, f"u{uid}"))


async def click(uid, data, p=None):
    """Нажать кнопку. p — сообщение, под которым она стоит (по умолчанию — последнее)."""
    T._upd[0] += 1
    return await go(Update(update_id=T._upd[0], callback_query=CallbackQuery(
        id=str(T._upd[0]), from_user=who(uid), chat_instance="c", data=data, message=as_msg(uid, p or msgs(uid)[-1]))))


async def say(uid, text=None, reply=None, voice=False, chat=None):
    T._upd[0] += 1
    return await go(Update(update_id=T._upd[0], message=Message(
        message_id=T._upd[0], date=datetime.now(), chat=Chat(id=chat or uid, type="supergroup" if chat else "private"), from_user=who(uid),
        text=text, voice=Voice(file_id="v", file_unique_id="u", duration=1) if voice else None,
        reply_to_message=as_msg(chat or uid, reply) if reply else None)))


def prompt(uid):
    return [p for p in msgs(uid) if (p.get("reply_markup") or {}).get("force_reply")][-1]


def btns(p):
    return {b["text"]: b.get("callback_data") for b in T.buttons(p)}


def said(out, uid, part):
    return any(ch == uid and part in plain(p.get("text")) for ch, n, p, m in out)


def deal(uid=KAT):
    return crm.one("SELECT * FROM deals WHERE user_id=%s ORDER BY id DESC", uid)


def ntext(i):
    return " | ".join(f"{n['author']}:{n['text']}" for n in crm.rows("SELECT * FROM deal_notes WHERE deal_id=%s ORDER BY id", i))


async def lead(uid, name="Катя <3", status="записана", slot=None):
    db.upsert_user(uid, f"girl{uid}", name.replace("<", ""), "post1")
    s = B.new_session()
    s.update(br="partner", way="call", phone="+79161234567", ans={"Опыт": "нет & немного"})
    n = len(SENT)
    await B.save_lead(bot, uid, s, status=status, notify=True, slot=slot)
    await T.settle()
    return SENT[n:]


async def main():
    if os.path.exists(T.DB_FILE):
        os.remove(T.DB_FILE)
    if db.PG:
        with db._Ctx() as c:
            c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    T.migrate.run(); T.migrate.run()
    slot = int(time.time()) + 2 * 86400

    print("\nЗаявка:")
    db.lead_save(500, status="записана", name="Старая", username="old", slot_ts=slot)
    crm.backfill()
    ok(deal(500)["stage"] == "meet" and crm.backfill() == 0, "прежние заявки получают сделки один раз")
    out = await lead(KAT, slot=slot)
    art = [p for ch, n, p, m in out if ch == ART][0]
    grp = [p for ch, n, p, m in out if ch == GRP][0]
    d = deal(); i = d["id"]
    ok(d["stage"] == "meet" and d["owner"] == "artem", "запись на разговор → сделка у Артёма, этап «Разговор назначен»")
    ok(f"crm:st:{i}" in btns(art).values(), "Артёму — карточка с кнопками сделки")
    ok(not grp.get("reply_markup") and grp["text"] == art["text"], "в рабочую группу — та же карточка без кнопок, как раньше")
    out = await say(ART, "Катя, привет!", reply=art)
    ok(said(out, KAT, "Катя, привет!") and said(out, ART, "Отправил"), "ответ на карточку заявки уходит девушке, как раньше")
    out = await say(9, "Из группы", reply=grp, chat=GRP)
    ok(said(out, KAT, "Из группы"), "ответ из рабочей группы уходит девушке, как раньше")

    print("\nЭтап и комментарий:")
    await click(ART, f"crm:st:{i}", art)
    out = await click(ART, f"crm:ss:{i}:think", art)
    ok(not said(out, ART, "Какой следующий шаг"), "разговор впереди — о следующем шаге не спрашивает")
    ok(deal()["stage"] == "think", "этап меняется кнопкой")
    n = len(SENT)
    await click(ART, f"crm:c:{i}", art)
    await say(ART, "Сомневается из-за <цены> & графика", reply=prompt(ART))
    ok("artem:Сомневается" in ntext(i) and not [x for x in SENT[n:] if x[0] in (KAT, GRP)], "комментарий сохранён, девушке и в группу не ушёл")
    await click(ART, f"crm:c:{i}", art)
    out = await say(ART, "Перезвонить вечером")
    ok("Перезвонить вечером" in ntext(i) and not said(out, KAT, ""), "комментарий без «Ответить» тоже сохраняется")
    await click(ART, f"crm:c:{i}", art)
    out = await say(ART, "Ответ на сам вопрос", reply=msgs(ART)[-2])
    ok("Ответ на сам вопрос" in ntext(i), "ответ на текст вопроса тоже сохраняется")
    await click(ART, f"crm:c:{i}", art)
    out = await say(ART, "Это девушке", reply=art)
    ok(said(out, KAT, "Это девушке") and "Это девушке" not in ntext(i), "ответ на карточку при открытом вопросе — девушке, не в комментарий")
    out = await say(ART, voice=True, reply=prompt(ART))
    ok(said(out, ART, "только текст"), "голосовое вместо комментария — понятный отказ")
    await click(ART, "crm:x")
    out = await say(ART, "просто текст")
    ok("просто текст" not in ntext(i), "после «Отмена» текст в комментарий не попадает")
    await click(ART, f"crm:o:{i}", art)
    card = msgs(ART)[-1]
    ok("Сомневается из-за &lt;цены&gt; &amp;" in card["text"], "карточка: комментарии видны, спецзнаки безопасны")
    out = await say(ART, "ответ на карточку сделки", reply=card)
    ok(said(out, ART, "никуда не ушло") and not said(out, KAT, ""), "ответ на карточку сделки никуда не уходит, бот предупреждает")

    print("\nЗадачи:")
    await click(ART, f"crm:t:{i}", card)
    await say(ART, "Отправить договор", reply=prompt(ART))
    tid = crm.one("SELECT id FROM deal_tasks ORDER BY id DESC LIMIT 1")["id"]
    await click(ART, f"crm:tc:{tid}")
    out = await say(ART, "32.13", reply=prompt(ART))
    ok(said(out, ART, "Не понял дату"), "неверная дата — просит ещё раз")
    await say(ART, "завтра 12:00", reply=prompt(ART))
    t = crm.open_tasks(i)[0]
    ok(crm.msk(t["due_ts"]).hour == 12 and t["owner"] == "artem", "задача со своей датой поставлена")
    crm.run("UPDATE deal_tasks SET due_ts=%s WHERE id=%s", db.now() - 5, tid)
    n = len(SENT); await crm.tick(bot); await crm.tick(bot)
    ok(sum("Отправить договор" in (p.get("text") or "") and "⏰" in p["text"] for ch, _, p, m in SENT[n:] if ch == ART) == 1, "напоминание приходит один раз")
    await click(ART, f"crm:tm:{tid}")
    out = await click(ART, f"crm:td:{tid}:3")
    menu = [p for ch, n_, p, m in out if n_ == "EditMessageText"][0]
    ok([b for b in btns(menu)][:5] == ["10:00", "13:00", "16:00", "19:00", "Своё время"], "после дня — выбор времени")
    await click(ART, btns(menu)["16:00"])
    ok(crm.msk(crm.open_tasks(i)[0]["due_ts"]).hour == 16, "быстрое время: 16:00 по Москве")
    await click(ART, f"crm:tm:{tid}"); await click(ART, btns(menu)["Своё время"])
    out = await say(ART, "25:00", reply=prompt(ART)); ok(said(out, ART, "Не понял время"), "неверное время — просит ещё раз")
    await say(ART, "14:35", reply=prompt(ART))
    ok(f"{crm.msk(crm.open_tasks(i)[0]['due_ts']):%H:%M}" == "14:35", "своё время: 14:35")
    await click(ART, f"crm:tc:{tid}")
    out = await say(ART, "послезавтра", reply=prompt(ART))
    ok("16:00" in btns(msgs(ART)[-1]), "своя дата без времени — бот спрашивает время")
    await click(ART, btns(msgs(ART)[-1])["10:00"])
    noon = datetime(2026, 12, 30, 15, 0, tzinfo=B.config.MSK)
    ok([b.text for r in crm.time_kb(1, noon.date(), noon).inline_keyboard for b in r][:3] == ["16:00", "19:00", "Своё время"],
       "на сегодня прошедшие часы не предлагает")
    ok(crm.open_tasks(i)[0]["due_ts"] > time.time() + 86400 and crm.open_tasks(i)[0]["reminded_ts"] is None, "«Перенести» — новый срок, напомнит снова")

    print("\nПередача Денису:")
    await click(ART, f"crm:h:{i}", card)
    await click(ART, f"crm:ho:{i}:prepay", card)
    out = await say(ART, "Готова внести 50 000 в январе. " + "Подробности. " * 60, reply=prompt(ART))
    ok(said(out, ART, "ещё не нажал /start") and deal()["owner"] == "denis", "Денис ещё не в боте — сделка закреплена, Артём предупреждён")
    CHATS[DEN] = "denis_teamuniverse"
    out = await say(DEN, "/start")
    got = [p for ch, _, p, m in out if ch == DEN and "передал тебе сделку" in (p.get("text") or "")]
    ok(len(got) == 1 and db.kv_get("crm_denis_id") == str(DEN), "Денис нажал /start — номер запомнен, карточка пришла")
    ok(got and got[0]["text"].count("Подробности.") == 60 and "Предоплата" in got[0]["text"] and "Отправить договор" in got[0]["text"],
       "в карточке Дениса: комментарий целиком, вариант входа, задача")
    ok(crm.open_tasks(i)[0]["owner"] == "denis", "задачи перешли Денису")
    await click(ART, f"crm:ss:{i}:new", card)
    ok(deal()["stage"] == "agree", "старая кнопка Артёма чужую сделку не меняет")
    crm.run("UPDATE deals SET handed_ts=%s WHERE id=%s", db.now() - 90000, i)
    n = len(SENT); await crm.tick(bot); await crm.tick(bot)
    x = SENT[n:]
    ok(sum("ждёт тебя уже сутки" in (p.get("text") or "") for ch, _, p, m in x if ch == DEN) == 1 and said(x, ART, "сутки не принимает"),
       "не принял за сутки — напоминание обоим, один раз")
    out = await click(DEN, f"crm:a:{i}", got[0])
    ok(deal()["stage"] == "accept" and said(out, ART, "принял сделку"), "Денис принял — Артёму сообщение")
    out = await click(DEN, f"crm:a:{i}", got[0])
    ok(not said(out, ART, "принял"), "повторное «Принял» ничего не дублирует")
    await click(DEN, f"crm:ss:{i}:contract", got[0])
    ok(deal()["stage"] == "contract", "Денис ведёт свои этапы")
    out = await click(ART, f"crm:c:{i}", card)
    out = await say(ART, "Проверь реквизиты", reply=prompt(ART))
    ok(said(out, DEN, "Проверь реквизиты"), "комментарий Артёма к сделке Дениса приходит Денису")
    out = await say(DEN, "понял", reply=[p for p in msgs(DEN)][-1])
    ok(said(out, DEN, "никуда не ушло"), "ответ Дениса на уведомление — подсказка, а не потеря")
    n = len(SENT); await B.forward_if_lead(bot, KAT, "💬 Когда <3 начнём?".replace("<", "&lt;")); await T.settle()
    x = SENT[n:]
    ok(said(x, DEN, "начнём") and not said(x, ART, "") and not said(x, GRP, ""), "сделка у Дениса — сообщение девушки только ему")
    out = await say(DEN, "Завтра созвонимся", reply=msgs(DEN)[-1])
    ok(said(out, KAT, "Завтра созвонимся") and said(out, DEN, "Отправил"), "Денис отвечает девушке через «Ответить»")
    T.FAIL_CHATS.add(DEN); n = len(SENT)
    await B.forward_if_lead(bot, KAT, "💬 Не потеряйте"); await T.settle(); T.FAIL_CHATS.discard(DEN)
    ok(said(SENT[n:], ART, "ему сообщение не дошло"), "Денису не дошло — сообщение не теряется, приходит Артёму")
    out = await click(DEN, f"crm:r:{i}", got[0])
    out = await say(DEN, "Просит неделю подумать", reply=prompt(DEN))
    ok(deal()["owner"] == "artem" and said(out, ART, "Просит неделю подумать"), "Денис вернул сделку с причиной")
    n = len(SENT); await B.forward_if_lead(bot, KAT, "💬 Снова привет"); await T.settle()
    ok(said(SENT[n:], ART, "Снова привет") and not said(SENT[n:], DEN, ""), "сделка вернулась — сообщения снова Артёму")

    print("\nЗавершение и списки:")
    await click(ART, f"crm:h:{i}", card); await click(ART, f"crm:ho:{i}:buyout", card)
    out = await click(ART, f"crm:hs:{i}")
    ok(said(out, DEN, "передал тебе сделку"), "передача «Без комментария»")
    out = await click(ART, f"crm:u:{i}", card)
    ok(deal()["owner"] == "artem" and said(out, DEN, "отменил передачу"), "передачу можно отменить, пока не принята")
    out = await click(ART, f"crm:f:{i}", card)
    await click(ART, f"crm:fz:{i}", card)
    tid = crm.one("SELECT id FROM deal_tasks WHERE status='draft'")["id"]
    out = await click(ART, f"crm:td:{tid}:7")
    await click(ART, btns([p for ch, n_, p, m in out if n_ == "EditMessageText"][0])["10:00"])
    ok(deal()["stage"] == "later" and any("Вернуться" in t["text"] for t in crm.open_tasks(i)), "«Вернуться позже» — этап и задача с датой")
    out = await click(ART, f"crm:fl:{i}:2", card)
    ok(deal()["stage"] == "lost" and not crm.open_tasks(i) and said(out, ART, "осталась запись"), "отказ: задачи сняты, о живой записи предупредил")
    ok(db.lead_get_open(KAT)["status"] == "записана", "саму запись на разговор CRM не трогает")
    await lead(KAT, status="перенесена", slot=slot + 86400)
    ok(deal()["stage"] == "meet" and crm.one("SELECT COUNT(*) AS n FROM deals WHERE user_id=%s", KAT)["n"] == 1, "снова записалась — та же сделка открылась")
    for k in range(10):
        await lead(700 + k, f"Девушка{k}", "анкета")
    for uid in (ART, DEN):
        out = await say(uid, "/deals"); ok(said(out, uid, "Мои сделки"), f"/deals работает ({uid})")
        out = await say(uid, "/tasks"); ok(said(out, uid, "Мои задачи"), f"/tasks работает ({uid})")
    out = await click(DEN, "crm:l:all:1")
    ed = [p for ch, nme, p, m in out if nme == "EditMessageText"]
    ok(ed and "Все сделки — 12" in ed[0]["text"].replace("</b>", ""), "Денис видит все сделки, листание работает")
    await click(ART, f"crm:n:{i}", card)
    ok(len(plain(msgs(ART)[-1]["text"])) < 4096, "длинная история помещается в сообщение")
    now_t = crm.msk(time.time())
    today = int(now_t.replace(hour=23, minute=59, second=0).timestamp())
    crm.run("UPDATE leads SET slot_ts=%s WHERE user_id=%s", today, KAT)
    crm.run("INSERT INTO deal_tasks(deal_id,owner,author,text,due_ts,status) VALUES(%s,'artem','artem','Уточнить график',%s,'pending')", i, today)
    j = deal(700)["id"]
    crm.run("UPDATE deal_tasks SET status='cancelled' WHERE author='bot'")
    crm.run("INSERT INTO deal_tasks(deal_id,owner,author,text,due_ts,status) VALUES(%s,'artem','artem','Старый долг',%s,'pending')", j, db.now() - 90000)
    n = len(SENT); await crm.digest(bot, "artem")
    plan, idle = [p for ch, n_, p, m in SENT[n:] if ch == ART]
    pt = plain(plan["text"])
    ok("Разговоры сегодня: 1" in pt and "23:59 · " in pt and "Уточнить график" in pt and "Просрочено: 1" in pt and "Старый долг" in pt,
       "сводка: разговоры и задачи со временем, просроченные")
    seen, page = set(), idle
    for k in range(5):
        seen |= {v.split(":")[2] for v in btns(page).values() if v.startswith("crm:o:")}
        if "▶" not in btns(page):
            break
        page = [p for ch, n_, p, m in await click(ART, btns(page)["▶"], page) if n_ == "EditMessageText"][0]
    want = {str(d["id"]) for d in crm.idle_deals("artem")}
    ok(seen == want and len(want) == 9 and str(j) not in want, "сделки без следующего шага — все, по страницам, у каждой кнопки")
    k9 = next(iter(want))
    acts = [b.get("callback_data") for b in T.buttons(idle)]
    ok(sum(a.startswith("crm:t:") for a in acts) == sum(a.startswith("crm:oh:") for a in acts) == sum(a.startswith("crm:of:") for a in acts) == 6,
       "кнопки: задача, передать, закрыть")
    out = await click(ART, f"crm:oh:{k9}", idle)
    ok(f"crm:ho:{k9}:prepay" in btns(msgs(ART)[-1]).values(), "из сводки: передать Денису — выбор варианта входа")
    await click(ART, f"crm:of:{k9}", idle); await click(ART, f"crm:fl:{k9}:0", msgs(ART)[-1])
    ok(crm.one("SELECT stage FROM deals WHERE id=%s", int(k9))["stage"] == "lost", "из сводки: закрыть с причиной")
    x9 = next(iter(want - {k9})); await click(ART, f"crm:t:{x9}", idle); await say(ART, "Позвонить", reply=prompt(ART))
    out = await click(ART, btns(msgs(ART)[-1])["Завтра"]); await click(ART, btns([p for ch, n_, p, m in out if n_ == "EditMessageText"][0])["13:00"])
    ok(x9 not in {str(d["id"]) for d in crm.idle_deals("artem")}, "из сводки: поставлена задача — сделка ушла из списка")
    real_msk = crm.msk
    for h, m_, want_n in ((8, 59, 0), (9, 0, 2), (9, 1, 0)):
        crm.msk = lambda ts, h=h, m_=m_: real_msk(ts).replace(hour=h, minute=m_) if abs(ts - time.time()) < 5 else real_msk(ts)
        n = len(SENT); await crm.tick(bot); await T.settle()
        ok(sum("Доброе утро" in (p.get("text") or "") for ch, n_, p, m in SENT[n:]) == want_n, f"сводка в {h}:{m_:02d} — {want_n} (Артёму и Денису)")
    crm.msk = real_msk

    print("\nПравило «сделка не висит»:")
    sent = lambda n, uid=ART: [p for ch, n_, p, m in SENT[n:] if ch == uid and n_ == "SendMessage"]      # noqa: E731
    await lead(801, "Новенькая", "анкета"); a = deal(801)["id"]
    t1 = crm.open_tasks(a)
    ok(len(t1) == 1 and t1[0]["text"] == "Связаться" and 0 < t1[0]["due_ts"] - time.time() <= 14 * 3600, "заявка без записи — задача «Связаться»")
    await lead(801, "Новенькая", "анкета")
    ok(len(crm.open_tasks(a)) == 1, "повторная анкета вторую задачу не ставит")
    await lead(801, "Новенькая", "записана", slot + 5000)
    ok(not crm.open_tasks(a) and deal(801)["stage"] == "meet", "записалась — «Связаться» снята")
    D = lambda h, m=0: datetime(2026, 12, 30, h, m, tzinfo=B.config.MSK)      # noqa: E731
    ok([f"{crm.msk(crm.contact_due(D(h, 30))):%d %H:%M}" for h in (15, 20, 23, 3, 8, 9)] ==
       ["30 16:30", "31 10:00", "31 10:00", "30 10:00", "30 10:00", "30 10:30"], "«Связаться»: через час, ночью — на 10:00")
    crm.run("UPDATE leads SET slot_ts=%s WHERE user_id=801", db.now() - 1700); n = len(SENT); await crm.tick(bot)
    ok(not any("как прошёл" in (p.get("text") or "") for p in sent(n)), "раньше 30 минут о разговоре не спрашивает")
    crm.run("UPDATE leads SET slot_ts=%s WHERE user_id=801", db.now() - 1900); n = len(SENT); await crm.tick(bot); await crm.tick(bot)
    q = [p for p in sent(n) if "как прошёл разговор" in (p.get("text") or "")]
    ok(len(q) == 1 and list(btns(q[0]))[:3] == ["Думает", "Согласна", "Не вышла на связь"], "через 30 минут: «Как прошёл разговор?», один раз")
    out = await click(ART, btns(q[0])["Думает"], q[0])
    ok(deal(801)["stage"] == "think" and said(out, ART, "Какой следующий шаг?"), "ответ — этап меняется, сразу вопрос о следующем шаге")
    crm.run("UPDATE deals SET asked_ts=%s WHERE id=%s", db.now() - 3700, a); n = len(SENT); await crm.tick(bot); await crm.tick(bot)
    ok(sum("всё ещё без следующего шага" in (p.get("text") or "") for p in sent(n)) == 1, "не ответил — одно напоминание через час")
    await click(ART, f"crm:t:{a}"); await say(ART, "Перезвонить", reply=prompt(ART))
    out = await click(ART, btns(msgs(ART)[-1])["Завтра"]); await click(ART, btns([p for ch, n_, p, m in out if n_ == "EditMessageText"][0])["10:00"])
    out = await click(ART, f"crm:ss:{a}:agree", q[0])
    ok(deal(801)["stage"] == "agree" and not said(out, ART, "Какой следующий шаг"), "задача есть — после смены этапа не спрашивает")
    out = await click(ART, f"crm:tk:{crm.open_tasks(a)[0]['id']}")
    ok(said(out, ART, "Какой следующий шаг?"), "задача выполнена — спрашивает следующий шаг")
    await click(ART, f"crm:ho:{a}:partner"); out = await click(ART, f"crm:hs:{a}")
    ok(not said(out, ART, "Какой следующий") and not said(out, DEN, "Какой следующий"), "передана Денису — не спрашивает")
    out = await click(DEN, f"crm:a:{a}")
    ok(said(out, DEN, "Какой следующий шаг?") and not said(out, ART, "Какой следующий"), "Денис принял — спрашивает Дениса")
    await click(DEN, f"crm:r:{a}"); out = await say(DEN, "не готова", reply=prompt(DEN))
    ok(said(out, ART, "Какой следующий шаг?") and not said(out, DEN, "Какой следующий"), "Денис вернул — спрашивает Артёма")
    for u, st in ((810, db.now() - 2000), (811, db.now() + 86400), (812, None)):
        db.lead_save(u, status="записана" if st else "анкета", name="Прежняя", username="old", slot_ts=st)
    crm.backfill()
    crm.run("UPDATE leads SET slot_ts=%s WHERE user_id=811", db.now() - 2000); crm.run("UPDATE deals SET talk_asked=%s WHERE user_id=811", db.now() - 2000)
    n = len(SENT); await crm.tick(bot)
    ok(not any("Прежняя" in (p.get("text") or "") for p in sent(n)) and not crm.open_tasks(deal(812)["id"])
       and {deal(u)["id"] for u in (810, 811, 812)} <= {d["id"] for d in crm.idle_deals("artem")}, "прежние заявки — без вопросов и задач, только в сводке")

    print("\nЗащита:")
    db.upsert_user(950, None, "<3 Катя", "x")
    s = B.new_session(); s.update(br="team", way="call", phone="<b", ans={"О себе": "люблю <эфиры> & людей"})
    n = len(SENT); await B.save_lead(bot, 950, s, status="записана", notify=True, slot=slot + 70000); await T.settle()
    await say(950, "привет <3")
    await B.notify_team(bot, 950, B.staff_reminder(db.lead_get_open(950), "rem2", B.msk(slot)))
    tx = [p["text"] for ch, _, p, m in SENT[n:] if ch == ART and p.get("text")]
    ok(len(tx) == 3 and all("&lt;" in t and not T.re.search(r"<(?!/?(b|i|a)\b)", t) for t in tx), "«<» в имени, ответах и сообщении — карточки корректны")
    out = await click(KAT, f"crm:fl:{i}:1", card)
    ok(deal()["stage"] == "meet", "посторонний кнопкой CRM ничего не меняет")
    out = await say(KAT, "/deals")
    ok(not said(out, KAT, "сделки"), "девушке /deals ничего не показывает")
    real = crm.sync_lead
    crm.sync_lead = lambda uid: 1 / 0
    out = await lead(990, "Сбой", slot=slot + 90000)
    crm.sync_lead = real
    ok(said(out, ART, "ЗАПИСЬ") and said(out, GRP, "ЗАПИСЬ"), "CRM сломалась — заявка всё равно дошла Артёму и в группу")
    now = datetime(2026, 12, 30, 15, 0, tzinfo=B.config.MSK)
    f = lambda s: (lambda x: x and f"{x[0]:%d.%m.%Y} {x[1]}")(crm.parse_date(s, now))     # noqa: E731
    got = [f(x) for x in ("28.12 15:00", "31.12", "завтра 12:00", "18:00", "14:00", "05.01.27 9:30", "абв", "", "сегодня")]
    ok(got == ["28.12.2027 15:00", "31.12.2026 None", "31.12.2026 12:00", "30.12.2026 18:00", None, "05.01.2027 09:30", None, None,
               "30.12.2026 None"], f"даты: {got}")
    errs = crm.rows("SELECT details FROM events WHERE event='error'")
    ok(not errs, f"ошибок в журнале нет {errs[:3] if errs else ''}")
    print("\nИТОГ:", "всё прошло ✅" if not T.PROBLEMS else f"проблем: {len(T.PROBLEMS)}")
    for p in T.PROBLEMS:
        print("  •", p)
    return 1 if T.PROBLEMS else 0

if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

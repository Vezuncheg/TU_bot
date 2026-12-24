-- CRM в боте (24.12.2026): сделки, комментарии, задачи. Только добавляет, таблицу leads не меняет.
-- Повторный запуск безопасен. Паспортные данные и сканы договоров сюда не вносим.

CREATE TABLE IF NOT EXISTS deals(
    id SERIAL PRIMARY KEY,
    lead_id BIGINT, user_id BIGINT,
    owner TEXT,                  -- artem / denis
    stage TEXT,                  -- этапы — crm.py, STAGES
    offer TEXT,                  -- вариант входа — crm.py, OFFERS
    lost_reason TEXT,
    created_ts BIGINT, updated_ts BIGINT,
    handed_ts BIGINT,            -- передана Денису
    accepted_ts BIGINT,          -- Денис нажал «Принял»
    delivered BIGINT DEFAULT 0,  -- карточка передачи дошла до Дениса
    nudged BIGINT DEFAULT 0      -- напомнили, что сделка не принята сутки
);
-- Правило «у каждой открытой сделки есть следующий шаг»
ALTER TABLE deals ADD COLUMN IF NOT EXISTS asked_ts BIGINT;       -- когда спросили «Какой следующий шаг?»
ALTER TABLE deals ADD COLUMN IF NOT EXISTS reasked BIGINT;        -- 0 — можно напомнить один раз, 1 — уже напомнили
ALTER TABLE deals ADD COLUMN IF NOT EXISTS talk_asked BIGINT;     -- о каком разговоре (slot_ts) уже спросили «Как прошёл?»
CREATE UNIQUE INDEX IF NOT EXISTS deals_lead_idx ON deals(lead_id);

-- Комментарии и история: видны только команде
CREATE TABLE IF NOT EXISTS deal_notes(
    id SERIAL PRIMARY KEY,
    deal_id BIGINT, ts BIGINT, author TEXT,
    kind TEXT,                   -- note (комментарий) / log (что произошло)
    text TEXT
);
CREATE INDEX IF NOT EXISTS deal_notes_idx ON deal_notes(deal_id, ts);

CREATE TABLE IF NOT EXISTS deal_tasks(
    id SERIAL PRIMARY KEY,
    deal_id BIGINT, owner TEXT, author TEXT, text TEXT,
    due_ts BIGINT,
    status TEXT,                 -- draft (срок не выбран) / pending / done / cancelled
    later BIGINT DEFAULT 0,      -- 1 — задача «вернуться позже»
    reminded_ts BIGINT, created_ts BIGINT, done_ts BIGINT
);
CREATE INDEX IF NOT EXISTS deal_tasks_due_idx ON deal_tasks(status, due_ts);
CREATE INDEX IF NOT EXISTS deal_tasks_deal_idx ON deal_tasks(deal_id, status);

-- Вопросы бота «напиши текст»: переживают перезапуск
CREATE TABLE IF NOT EXISTS crm_prompts(
    chat_id BIGINT, message_id BIGINT,
    kind TEXT,                   -- note / task / date / handoff / return
    ref BIGINT, ts BIGINT,
    PRIMARY KEY(chat_id, message_id)
);

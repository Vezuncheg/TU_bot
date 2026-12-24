"""Боевая база — только чтение. python prod_db.py backup — копия всех таблиц в backup/; python prod_db.py check — проверка CRM после выкладки.
Подключение — .env, PROD_DATABASE_URL. Имена, телефоны и саму строку подключения не печатает."""
import csv
import json
import os
import sys
import time

import psycopg2
from dotenv import dotenv_values

HERE = os.path.dirname(os.path.abspath(__file__))
csv.field_size_limit(2 ** 30)


def connect():
    url = (os.getenv("PROD_DB_TEST") or dotenv_values(os.path.join(HERE, ".env")).get("PROD_DATABASE_URL") or "").strip()
    if not url:
        sys.exit(f"Нет строки подключения: {os.path.join(HERE, '.env')}, PROD_DATABASE_URL=")
    try:
        c = psycopg2.connect(url, connect_timeout=15)
    except Exception as e:
        sys.exit(f"Не подключился: {type(e).__name__}")       # текст ошибки может содержать адрес базы
    c.set_session(readonly=True, isolation_level="REPEATABLE READ")
    return c


def backup(c):
    out = os.path.join(HERE, "backup", time.strftime("%Y-%m-%d_%H%M%S"))
    os.makedirs(out)
    q = c.cursor()
    q.execute("SELECT table_name, json_agg(json_build_array(column_name, data_type, column_default) ORDER BY ordinal_position) "
              "FROM information_schema.columns WHERE table_schema='public' AND table_name IN (SELECT table_name FROM "
              "information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE') GROUP BY 1 ORDER BY 1")
    schema, bad = dict(q.fetchall()), 0
    json.dump(schema, open(os.path.join(out, "_schema.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    for t in schema:
        q.execute(f'SELECT count(*) FROM public."{t}"')
        n, p = q.fetchone()[0], os.path.join(out, t + ".csv")
        with open(p, "w", encoding="utf-8", newline="") as f:
            q.copy_expert(f'COPY public."{t}" TO STDOUT WITH (FORMAT csv, HEADER)', f)
        with open(p, encoding="utf-8", newline="") as f:
            got = sum(1 for _ in csv.reader(f)) - 1
        bad += got != n
        print(f"{'ok' if got == n else 'НЕ СОШЛОСЬ'}  {t}: в базе {n}, в копии {got}")
    print("Копия:", out)
    return 1 if bad or not schema else 0


def check(c):
    q = c.cursor()

    def v(sql):
        q.execute(sql)
        return q.fetchone()[0]
    if not v("SELECT to_regclass('public.deals') IS NOT NULL"):
        print("Таблиц CRM нет — новая версия ещё не запустилась")
        return 1
    print("заявок:", v("SELECT count(*) FROM leads"), "· сделок:", v("SELECT count(*) FROM deals"),
          "· заявок без сделки:", v("SELECT count(*) FROM leads l WHERE status<>'не актуально' AND NOT EXISTS (SELECT 1 FROM deals d WHERE d.lead_id=l.id)"))
    print("задач:", v("SELECT count(*) FROM deal_tasks WHERE status='pending'"), "· записей в истории:", v("SELECT count(*) FROM deal_notes"))
    den = v("SELECT (SELECT v FROM kv WHERE k='crm_denis_id')")
    print("Денис:", "бот узнал" if den else "ещё не подключён")
    print("последнее событие бота, минут назад:", v("SELECT round((extract(epoch FROM now())-max(ts))/60) FROM events"))
    q.execute("SELECT left(details,150), count(*) FROM events WHERE event='error' AND ts>extract(epoch FROM now())-3600 GROUP BY 1")
    print("ошибки за час:", q.fetchall() or "нет")
    return 0


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode not in ("backup", "check"):
        sys.exit(__doc__)
    sys.exit((backup if mode == "backup" else check)(connect()))

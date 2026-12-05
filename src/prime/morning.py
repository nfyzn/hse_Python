"""Недельная утренняя выручка: PostgreSQL, ClickHouse и курсы ЦБ."""
import argparse
from contextlib import contextmanager, closing
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
from time import perf_counter, sleep
from xml.etree import ElementTree

from dotenv import load_dotenv

log = logging.getLogger("prime.morning")
CBR = "https://www.cbr.ru/scripts/XML_daily.asp"
PG_SQL = """
select (paid_at at time zone 'UTC')::date,
       count(*), count(*) filter (where status = 'success'),
       coalesce(sum(amount::numeric) filter (where status = 'success'), 0) * 100
from prime.payments
where paid_at >= :start and paid_at < :finish
group by 1
"""
CH_SQL = """
select toDate(paid_at, 'UTC'), count(), countIf(status = 'success'),
       sumIf(toDecimal128(toString(amount), 6), status = 'success') * 100
from prime.payments
where paid_at >= {start:DateTime('UTC')} and paid_at < {finish:DateTime('UTC')}
group by 1
"""


def period(variant):
    if variant < 1:
        raise ValueError("Номер варианта должен быть положительным")
    first = date(2025, 4, 7) + timedelta(days=variant - 1)
    return [first + timedelta(days=i) for i in range(7)], ("USD", "CNY", "JPY")[(variant - 1) % 3]


@contextmanager
def payment_reader(backend, days):
    bounds = {"start": datetime.combine(days[0], time.min, timezone.utc),
              "finish": datetime.combine(days[-1] + timedelta(days=1), time.min, timezone.utc)}
    if backend == "postgres":
        from sqlalchemy import text
        from prime.config import get_engine

        engine = get_engine()
        try:
            with engine.connect() as conn:
                yield lambda: conn.execute(text(PG_SQL), bounds).fetchall()
        finally:
            engine.dispose()
        return

    import clickhouse_connect

    settings = ("CH_HOST", "CH_PORT", "CH_PASSWORD")
    missing = [key for key in settings if not os.getenv(key)]
    username = os.getenv("CH_USER") or os.getenv("CH_USERNAME")
    if not username:
        missing.append("CH_USER")
    if missing:
        raise ValueError("Не настроены: " + ", ".join(missing))
    with closing(clickhouse_connect.get_client(
        host=os.environ["CH_HOST"], port=int(os.environ["CH_PORT"]),
        username=username, password=os.environ["CH_PASSWORD"],
        database=os.getenv("CH_DATABASE") or os.getenv("CH_DB") or "prime", secure=True,
    )) as client:
        yield lambda: client.query(CH_SQL, parameters=bounds).result_rows


def daily_rows(rows, days):
    values = {}
    for day, attempts, successful, amount in rows:
        if amount != int(amount):
            raise ValueError("Сумма платежей содержит дробные копейки")
        values[day] = (int(attempts), int(successful), int(amount))
    return [[day.isoformat(), *values.get(day, (0, 0, 0))] for day in days]


def check_equal(postgres, clickhouse):
    for pg, ch in zip(postgres, clickhouse, strict=True):
        if pg != ch:
            raise ValueError(f"{pg[0]}: PostgreSQL {pg[1:]}, ClickHouse {ch[1:]}")


def fetch_rate(session, day, currency, pause=sleep):
    import requests

    for attempt in range(1, 4):
        retry = False
        try:
            response = session.get(CBR, params={"date_req": day.strftime("%d/%m/%Y")}, timeout=5)
            code = response.status_code
            if code != 200:
                reason, retry = f"HTTP {code}", code == 429 or 500 <= code < 600
            else:
                xml = ElementTree.fromstring(response.content)
                rate_day = datetime.strptime(xml.attrib["Date"], "%d.%m.%Y").date()
                item = next(item for item in xml.findall("Valute") if item.findtext("CharCode") == currency)
                unit = item.findtext("VunitRate")
                if unit:
                    rate = Decimal(unit.replace(",", "."))
                else:
                    rate = Decimal(item.findtext("Value").replace(",", ".")) / Decimal(item.findtext("Nominal"))
                if not rate.is_finite() or rate <= 0 or rate_day > day:
                    raise ValueError("Некорректный курс или дата")
                return (rate_day.isoformat(), str(rate)), None
        except (requests.Timeout, requests.ConnectionError) as exc:
            reason, retry = type(exc).__name__, True
        except (requests.RequestException, ElementTree.ParseError, KeyError, ValueError,
                ArithmeticError, StopIteration, AttributeError) as exc:
            reason = f"Ошибка ответа ЦБ ({type(exc).__name__})"
        log.warning("ЦБ %s %s, попытка %d: %s", day, currency, attempt, reason)
        if not retry or attempt == 3:
            return None, reason
        pause(attempt)


def add_rates(rows, currency, cache, session, pause=sleep):
    cache.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(cache)) as db, db:
        db.execute("""create table if not exists rates (
                   requested_day text, currency text, rate_day text not null, rate text not null,
                   primary key (requested_day, currency))""")
        result = []
        for day, attempts, successful, kopecks in rows:
            rate = db.execute("select rate_day, rate from rates where requested_day=? and currency=?",
                              (day, currency)).fetchone()
            reason = None
            if rate is None:
                rate, reason = fetch_rate(session, date.fromisoformat(day), currency, pause)
                if rate is not None:
                    db.execute("insert or ignore into rates values (?, ?, ?, ?)", (day, currency, *rate))
            rate_day, unit = rate or (None, None)
            foreign = format(Decimal(kopecks) / 100 / Decimal(unit), ".2f") if rate else None
            result.append([day, attempts, successful, kopecks, currency, rate_day, unit, foreign, reason])
    return result


def peak_mib():
    if sys.platform == "win32":
        import psutil
        return psutil.Process().memory_info().peak_wset / 2**20
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (2**20 if sys.platform == "darwin" else 2**10)


def measure(backend, days, repeats):
    with payment_reader(backend, days) as read:
        read()
        times = []
        for _ in range(repeats):
            start = perf_counter()
            rows = read()
            times.append((perf_counter() - start) * 1000)
        memory = peak_mib()
    return {"rows": daily_rows(rows, days), "ms": times,
            "median_ms": statistics.median(times), "peak_mib": memory}


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["report", "benchmark", "_measure"])
    parser.add_argument("--variant", type=int, required=True)
    parser.add_argument("--backend", choices=["postgres", "clickhouse"], default="postgres")
    parser.add_argument("--cache", type=Path, default=Path("data/cbr.sqlite3"))
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.variant < 1:
        parser.error("--variant должен быть положительным")
    days, currency = period(args.variant)
    if args.repeats < 3:
        parser.error("--repeats должен быть не меньше 3")
    try:
        if args.command == "_measure":
            print(json.dumps(measure(args.backend, days, args.repeats)))
        elif args.command == "benchmark":
            measurements = {}
            for backend in ("postgres", "clickhouse"):
                child = subprocess.run(
                    [sys.executable, "-m", "prime.morning", "_measure", "--backend", backend,
                     "--variant", str(args.variant), "--repeats", str(args.repeats)],
                    stdout=subprocess.PIPE, text=True, check=True,
                )
                measurements[backend] = json.loads(child.stdout)
            try:
                check_equal(*(measurements[key]["rows"] for key in ("postgres", "clickhouse")))
            except ValueError as exc:
                log.error("Расхождение сверки: %s", exc)
                return 1
            print("| Хранилище | Повторы, мс | Медиана, мс | Пик RSS, МиБ |")
            print("|---|---|---:|---:|")
            for name, result in measurements.items():
                timings = ", ".join(f"{ms:.2f}" for ms in result["ms"])
                print(f"| {name} | {timings} | {result['median_ms']:.2f} | {result['peak_mib']:.2f} |")
            print(f"Все семь дат совпали. Период UTC: {days[0]} — {days[-1]}. Клиент: {sys.platform}.")
        else:
            import requests

            with payment_reader(args.backend, days) as read:
                rows = daily_rows(read(), days)
            with requests.Session() as session:
                result = add_rates(rows, currency, args.cache, session)
            print("| Дата UTC | Попытки | Успехи | Выручка, коп. | Валюта | Дата курса | ₽ за единицу | Сумма в валюте | Причина |")
            print("|---|---:|---:|---:|---|---|---:|---:|---|")
            for row in result:
                print("| " + " | ".join("" if value is None else str(value) for value in row) + " |")
    except Exception as exc:
        # Сообщения драйверов могут содержать DSN и параметры соединения.
        log.error("%s (%s): %s", args.command, args.backend, type(exc).__name__)
        settings = ("CH_HOST", "CH_PORT", "CH_PASSWORD")
        if args.backend == "clickhouse":
            missing = [name for name in settings if not os.getenv(name)]
            if not (os.getenv("CH_USER") or os.getenv("CH_USERNAME")):
                missing.append("CH_USER")
            if missing:
                log.error("Отсутствуют настройки: %s", ", ".join(missing))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

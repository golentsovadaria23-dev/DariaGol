"""Команды отчёта, замеров и обновления одного курса."""

import argparse
import logging
import sqlite3
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from prime.hw4.payments import PaymentDay, StorageError, payment_calendar, postgres_query


FIRST_VARIANT_DAY = date(2025, 4, 7)
CURRENCIES = ("USD", "CNY", "JPY")
DEFAULT_CACHE = Path("data/hw4-rates.sqlite3")


def variant_period(variant: int, days: int = 7) -> tuple[date, date, str]:
    offset = variant - 1
    first_day = FIRST_VARIANT_DAY + timedelta(days=offset)
    return first_day, first_day + timedelta(days=days), CURRENCIES[offset % len(CURRENCIES)]


def render_report(rows: list[PaymentDay], currency: str, rates: dict, errors: dict) -> str:
    lines = [
        "| day (UTC) | attempts | successful | revenue_kopecks | currency | rate_day | rub_per_unit | revenue_currency | Курс |",
        "|---|---:|---:|---:|---|---|---:|---:|---|",
    ]
    for row in rows:
        if row.day in rates:
            rate_day, rate = rates[row.day]
            converted = (Decimal(row.revenue_kopecks) / 100 / rate).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP,
            )
            fx_cells = f"{rate_day} | {rate:f} | {converted:.2f} | "
        else:
            fx_cells = f" |  |  | {errors[row.day]}"
        lines.append(
            f"| {row.day} | {row.attempts} | {row.successful} | {row.revenue_kopecks} | "
            f"{currency} | {fx_cells} |"
        )
    return "\n".join(lines)


def report(first_day: date, stop_day: date, currency: str, cache: Path) -> str:
    from prime.hw4.rates import load_week_rates

    with postgres_query(first_day, stop_day) as (query, _):
        rows = payment_calendar(query(), first_day, stop_day)
    rates, errors = load_week_rates(cache, first_day, stop_day, currency)
    return render_report(rows, currency, rates, errors)


def refresh_rate(cache: Path, day: date, currency: str) -> str:
    import requests

    from prime.hw4.rates import RateUnavailable, fetch_rate, open_cache, save_rate

    with requests.Session() as session:
        try:
            rate = fetch_rate(session, day, currency)
        except RateUnavailable as error:
            raise StorageError(f"ЦБ {day} {currency}: {error}") from None
    with open_cache(cache) as connection:
        save_rate(connection, day, currency, rate, replace=True)
    return f"Обновлён курс {currency} для {day}, действует с {rate.rate_day}, {rate.rub_per_unit:f} руб. за единицу."


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("нужно целое число больше нуля")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="prime", description="Утренняя выручка ПРАЙМ")
    commands = parser.add_subparsers(dest="command", required=True)
    report_cmd = commands.add_parser("report", help="недельный отчёт по платежам и курсам ЦБ")
    report_cmd.add_argument("--variant", type=positive_int, required=True)
    report_cmd.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    bench_cmd = commands.add_parser("benchmark", help="сверить PostgreSQL и ClickHouse и замерить запросы")
    bench_cmd.add_argument("--variant", type=positive_int, required=True)
    bench_cmd.add_argument("--repeats", type=positive_int, default=5)
    bench_cmd.add_argument("--days", type=positive_int, default=7)
    refresh_cmd = commands.add_parser("refresh-rate", help="обновить один курс ЦБ в локальной базе")
    refresh_cmd.add_argument("--date", type=date.fromisoformat, required=True)
    refresh_cmd.add_argument("--currency", choices=CURRENCIES, required=True)
    refresh_cmd.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    args = parser.parse_args(argv)
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s")

    try:
        if args.command == "report":
            first_day, stop_day, currency = variant_period(args.variant)
            print(report(first_day, stop_day, currency, args.cache))
        elif args.command == "benchmark":
            from prime.hw4.benchmark import run_benchmark

            if args.repeats < 3:
                bench_cmd.error("нужно минимум три замера")
            first_day, stop_day, _ = variant_period(args.variant, args.days)
            print(run_benchmark(first_day, stop_day, args.repeats))
        else:
            print(refresh_rate(args.cache, args.date, args.currency))
    except OverflowError:
        parser.error("номер варианта или длина периода выходят за допустимые даты")
    except StorageError as error:
        logging.error("%s", error)
        return 1
    except (sqlite3.Error, OSError) as error:
        logging.error("Ошибка локального файла или процесса (%s)", type(error).__name__)
        return 1
    return 0

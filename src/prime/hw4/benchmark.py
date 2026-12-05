"""Измерения времени запросов и пика памяти клиентских процессов."""

import json
import logging
import platform
import subprocess
import sys
from datetime import date
from statistics import median
from time import perf_counter

from prime.hw4.payments import (
    PaymentDay,
    StorageError,
    clickhouse_query,
    compare_payments,
    payment_calendar,
    postgres_query,
)


STORAGES = {"PostgreSQL": postgres_query, "ClickHouse": clickhouse_query}


def peak_mib() -> float:
    """Пиковый объём памяти процесса в МиБ."""
    if sys.platform == "win32":
        import psutil

        return psutil.Process().memory_info().peak_wset / 2**20

    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == "darwin" else 2**10)


def measure(storage: str, first_day: date, stop_day: date, repeats: int) -> dict:
    with STORAGES[storage](first_day, stop_day) as (query, host):
        query()
        times = []
        for _ in range(repeats):
            start = perf_counter()
            rows = query()
            times.append((perf_counter() - start) * 1000)
        peak = peak_mib()

    days = payment_calendar(rows, first_day, stop_day)
    return {
        "host": host,
        "times_ms": times,
        "peak_mib": peak,
        "days": [(day.day.isoformat(), *day[1:]) for day in days],
    }


def run_benchmark(first_day: date, stop_day: date, repeats: int) -> str:
    results = {}
    days = {}
    for storage in STORAGES:
        worker = subprocess.run(
            [sys.executable, "-m", "prime.hw4.benchmark", storage,
             first_day.isoformat(), stop_day.isoformat(), str(repeats)],
            stdout=subprocess.PIPE, encoding="utf-8", check=False,
        )
        if worker.returncode:
            raise StorageError(f"Замер {storage} прерван")
        result = json.loads(worker.stdout)
        results[storage] = result
        days[storage] = [PaymentDay(date.fromisoformat(day), *metrics)
                         for day, *metrics in result["days"]]

    compare_payments(days["PostgreSQL"], days["ClickHouse"])
    lines = [
        "| Хранилище | Повторы, мс | Медиана, мс | Пик памяти клиента, МиБ |",
        "|---|---|---:|---:|",
    ]
    for storage, result in results.items():
        times = result["times_ms"]
        measurements = ", ".join(f"{ms:.2f}" for ms in times)
        lines.append(f"| {storage} | {measurements} | {median(times):.2f} | {result['peak_mib']:.2f} |")

    calendar = days["PostgreSQL"]
    locations = ", ".join(f"{storage} — {result['host']}" for storage, result in results.items())
    lines.extend([
        "",
        f"Период (UTC) {calendar[0].day} — {calendar[-1].day}. "
        f"Сверены {len(calendar)} дат и {sum(day.attempts for day in calendar)} попыток оплаты.",
        f"Клиент Python {platform.python_version()}, {platform.system()} {platform.machine()}. "
        f"Серверы: {locations}.",
    ])
    return "\n".join(lines)


def main() -> int:
    storage, first, stop, repeats = sys.argv[1:]
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("clickhouse_connect").setLevel(logging.CRITICAL + 1)
    try:
        result = measure(storage, date.fromisoformat(first), date.fromisoformat(stop), int(repeats))
    except StorageError as error:
        logging.error("%s", error)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

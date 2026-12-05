"""Агрегация платежей на серверах и сверка по календарю UTC."""

import os
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, time, timedelta
from typing import NamedTuple


POSTGRES_SQL = """
    SELECT (paid_at AT TIME ZONE 'UTC')::date AS day,
           count(*) AS attempts,
           count(*) FILTER (WHERE status = 'success') AS successful,
           round(coalesce(sum(amount) FILTER (WHERE status = 'success'), 0) * 100)::bigint
               AS revenue_kopecks
    FROM prime.payments
    WHERE paid_at >= :start_at AND paid_at < :stop_at
    GROUP BY 1
    ORDER BY 1
"""

CLICKHOUSE_SQL = """
    SELECT toDate(paid_at, 'UTC') AS day,
           count() AS attempts,
           countIf(status = 'success') AS successful,
           toInt64(round(sumIf(amount, status = 'success') * 100, 0)) AS revenue_kopecks
    FROM prime.payments
    WHERE paid_at >= toDateTime({start_at:UInt32}, 'UTC')
      AND paid_at < toDateTime({stop_at:UInt32}, 'UTC')
    GROUP BY day
    ORDER BY day
"""


class StorageError(RuntimeError):
    """Сообщение о сбое, которое можно записать в журнал."""


class PaymentDay(NamedTuple):
    day: date
    attempts: int
    successful: int
    revenue_kopecks: int


def payment_calendar(rows, first_day: date, stop_day: date) -> list[PaymentDay]:
    by_day = {row[0]: PaymentDay(*row) for row in rows}
    days = (first_day + timedelta(days=i) for i in range((stop_day - first_day).days))
    return [by_day.get(day, PaymentDay(day, 0, 0, 0)) for day in days]


def compare_payments(postgres: list[PaymentDay], clickhouse: list[PaymentDay]) -> None:
    for left, right in zip(postgres, clickhouse, strict=True):
        if left != right:
            raise StorageError(
                f"Расхождение за {left.day}: попытки, успехи, копейки — "
                f"PostgreSQL {left[1:]}, ClickHouse {right[1:]}"
            )


def utc_midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


@contextmanager
def postgres_query(first_day: date, stop_day: date):
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError

    from prime.config import get_engine

    sql = text(POSTGRES_SQL)
    params = {"start_at": utc_midnight(first_day), "stop_at": utc_midnight(stop_day)}
    engine = None
    try:
        engine = get_engine(connect_timeout=5)
        with engine.connect() as connection:
            yield lambda: connection.execute(sql, params).all(), engine.url.host
    except SQLAlchemyError as error:
        cause = getattr(error, "orig", None) or error
        code = getattr(cause, "sqlstate", None)
        detail = f", SQLSTATE {code}" if code else ""
        raise StorageError(f"PostgreSQL: {type(cause).__name__}{detail}") from None
    except (RuntimeError, ValueError) as error:
        raise StorageError(f"PostgreSQL: проверьте PRIME_DSN ({type(error).__name__})") from None
    finally:
        if engine is not None:
            engine.dispose()


@contextmanager
def clickhouse_query(first_day: date, stop_day: date):
    from dotenv import find_dotenv, load_dotenv

    load_dotenv(find_dotenv(usecwd=True))
    host = os.getenv("CH_HOST")
    port = os.getenv("CH_PORT")
    user = os.getenv("CH_USER") or os.getenv("CH_USERNAME")
    password = os.getenv("CH_PASSWORD")
    if not all((host, port, user, password)):
        raise StorageError("ClickHouse: заполните CH_HOST, CH_PORT, CH_USER и CH_PASSWORD в .env")
    if not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise StorageError("ClickHouse: CH_PORT должен быть номером порта от 1 до 65535")

    import clickhouse_connect
    from clickhouse_connect.driver.exceptions import ClickHouseError
    from urllib3.exceptions import HTTPError

    params = {"start_at": int(utc_midnight(first_day).timestamp()),
              "stop_at": int(utc_midnight(stop_day).timestamp())}
    try:
        with closing(clickhouse_connect.get_client(
            host=host, port=int(port), username=user, password=password,
            database=os.getenv("CH_DATABASE") or "prime", secure=True,
            connect_timeout=5, send_receive_timeout=120, query_retries=0,
        )) as client:
            yield lambda: client.query(CLICKHOUSE_SQL, parameters=params).result_rows, host
    except (ClickHouseError, HTTPError, OSError, ValueError) as error:
        raise StorageError(f"ClickHouse: {type(error).__name__}") from None

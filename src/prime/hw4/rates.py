"""Курсы ЦБ на запрошенные даты и локальное хранение в SQLite."""

import logging
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal, DecimalException
from pathlib import Path
from time import sleep
from typing import NamedTuple
from xml.etree import ElementTree as ET

import requests


CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
ATTEMPTS = 3
TIMEOUT = (3, 10)
LOG = logging.getLogger(__name__)

CREATE_RATES = """
    CREATE TABLE IF NOT EXISTS rates (
        request_day TEXT NOT NULL,
        currency TEXT NOT NULL,
        rate_day TEXT NOT NULL,
        rub_per_unit TEXT NOT NULL,
        PRIMARY KEY (request_day, currency)
    )
"""
INSERT_RATE = "INSERT INTO rates VALUES (?, ?, ?, ?) ON CONFLICT (request_day, currency)"


class Rate(NamedTuple):
    rate_day: date
    rub_per_unit: Decimal


class RateUnavailable(RuntimeError):
    """За день нет пригодного ответа ЦБ."""


def parse_rate(xml: bytes, currency: str) -> Rate:
    try:
        root = ET.fromstring(xml)
        rate_day = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
    except (ET.ParseError, KeyError, ValueError, LookupError):
        raise RateUnavailable("некорректный XML или дата курса") from None

    if root.tag != "ValCurs":
        raise RateUnavailable("неожиданный формат ответа ЦБ")
    for row in root.findall("Valute"):
        if row.findtext("CharCode") == currency:
            try:
                unit = row.findtext("VunitRate", "").strip()
                if unit:
                    rate = Decimal(unit.replace(",", "."))
                else:
                    value = Decimal(row.findtext("Value", "").replace(",", "."))
                    nominal = int(row.findtext("Nominal", ""))
                    if nominal <= 0:
                        raise ValueError("некорректный номинал")
                    rate = value / nominal
            except (DecimalException, ValueError):
                raise RateUnavailable(f"некорректный курс {currency}") from None
            if not rate.is_finite() or rate <= 0:
                raise RateUnavailable(f"некорректный курс {currency}")
            return Rate(rate_day, rate)
    raise RateUnavailable(f"валюта {currency} отсутствует в XML")


def fetch_rate(session: requests.Session, day: date, currency: str) -> Rate:
    for attempt in range(1, ATTEMPTS + 1):
        try:
            response = session.get(CBR_URL, params={"date_req": day.strftime("%d/%m/%Y")},
                                   timeout=TIMEOUT, allow_redirects=False)
        except (requests.Timeout, requests.ConnectionError,
                requests.exceptions.ChunkedEncodingError) as error:
            reason = type(error).__name__
        except requests.RequestException as error:
            raise RateUnavailable(type(error).__name__) from None
        else:
            status = response.status_code
            if status == 200:
                return parse_rate(response.content, currency)
            reason = f"HTTP {status}"
            if status != 429 and not 500 <= status < 600:
                raise RateUnavailable(reason)

        if attempt < ATTEMPTS:
            delay = 2 ** (attempt - 1)
            LOG.warning("ЦБ %s %s, попытка %d: %s. Повтор через %d с",
                        day, currency, attempt, reason, delay)
            sleep(delay)

    raise RateUnavailable(f"{reason} после {ATTEMPTS} попыток")


@contextmanager
def open_cache(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(CREATE_RATES)
        yield connection


def read_rates(connection: sqlite3.Connection, first_day: date, stop_day: date,
               currency: str) -> dict[date, Rate]:
    rows = connection.execute(
        """SELECT request_day, rate_day, rub_per_unit FROM rates
           WHERE request_day >= ? AND request_day < ? AND currency = ?""",
        (first_day.isoformat(), stop_day.isoformat(), currency),
    )
    return {
        date.fromisoformat(request_day): Rate(date.fromisoformat(rate_day), Decimal(value))
        for request_day, rate_day, value in rows
    }


def save_rate(connection: sqlite3.Connection, day: date, currency: str, rate: Rate,
              *, replace: bool = False) -> None:
    conflict = ("DO UPDATE SET rate_day = excluded.rate_day, rub_per_unit = excluded.rub_per_unit"
                if replace else "DO NOTHING")
    with connection:
        connection.execute(
            f"{INSERT_RATE} {conflict}",
            (day.isoformat(), currency, rate.rate_day.isoformat(), str(rate.rub_per_unit)),
        )


def load_week_rates(path: Path, first_day: date, stop_day: date,
                    currency: str) -> tuple[dict[date, Rate], dict[date, str]]:
    errors = {}
    with open_cache(path) as connection, requests.Session() as session:
        saved = read_rates(connection, first_day, stop_day, currency)
        for offset in range((stop_day - first_day).days):
            day = first_day + timedelta(days=offset)
            if day in saved:
                continue
            try:
                rate = fetch_rate(session, day, currency)
            except RateUnavailable as error:
                errors[day] = str(error)
                LOG.warning("ЦБ %s %s: %s", day, currency, error)
            else:
                save_rate(connection, day, currency, rate)
        return read_rates(connection, first_day, stop_day, currency), errors

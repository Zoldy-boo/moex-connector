"""
MOEX connector for Claude.

Этот маленький сервер даёт Claude доступ к данным Московской биржи (MOEX).
Данные берутся с открытого сервиса биржи (ISS) — бесплатно, без регистрации.
Важно: котировки по акциям идут с задержкой ~15 минут (это ограничение биржи).
"""

import datetime as dt
from typing import Optional

import requests
from fastmcp import FastMCP

# Создаём сервер и даём ему имя
mcp = FastMCP("MOEX Данные")

BASE = "https://iss.moex.com/iss"
# Биржа иногда отклоняет запросы без "представления" браузера — добавляем его
HEADERS = {"User-Agent": "moex-claude-connector/1.0"}


def _get(url: str, params: Optional[dict] = None) -> dict:
    """Вспомогательная функция: сходить на биржу и вернуть ответ."""
    params = params or {}
    params["iss.meta"] = "off"  # убираем лишние технические поля
    resp = requests.get(url, params=params, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    return resp.json()


def _table(data: dict, name: str) -> list[dict]:
    """Превращаем ответ биржи в удобный список строк (список словарей)."""
    block = data.get(name, {})
    cols = block.get("columns", [])
    rows = block.get("data", [])
    return [dict(zip(cols, row)) for row in rows]


def _get_all(url: str, params: dict, table: str, max_rows: int = 5000) -> list[dict]:
    """
    Дочитать ВСЕ строки таблицы, а не только первую страницу.

    Биржа отдаёт данные страницами по 100 строк. Если пришло меньше 100 —
    значит это последняя страница, и лишний запрос делать не нужно
    (лишние запросы биржа часто отклоняет по таймауту).
    """
    page_size = 100
    all_rows: list[dict] = []
    offset = 0
    while True:
        page_params = dict(params)
        page_params["start"] = offset  # с какой строки продолжать
        page = _table(_get(url, page_params), table)
        if not page:
            break
        all_rows.extend(page)
        # Страница неполная — данные закончились, больше не спрашиваем
        if len(page) < page_size:
            break
        offset += len(page)
        if len(all_rows) >= max_rows:
            break
    return all_rows


@mcp.tool()
def get_quote(ticker: str) -> dict:
    """
    Получить текущую цену акции на Московской бирже.

    ticker — код бумаги, например SBER (Сбербанк), GAZP (Газпром), LKOH (Лукойл).
    Возвращает последнюю цену, цену открытия, максимум и минимум за день.
    Внимание: данные с задержкой около 15 минут.
    """
    ticker = ticker.strip().upper()
    url = f"{BASE}/engines/stock/markets/shares/securities/{ticker}.json"
    data = _get(url)
    rows = _table(data, "marketdata")
    if not rows:
        return {"ошибка": f"Не нашёл данные по бумаге '{ticker}'. Проверьте код."}

    # Берём строку основного режима торгов (TQBR) если она есть
    row = next((r for r in rows if r.get("BOARDID") == "TQBR"), rows[0])
    return {
        "тикер": ticker,
        "последняя_цена": row.get("LAST"),
        "открытие": row.get("OPEN"),
        "максимум_дня": row.get("HIGH"),
        "минимум_дня": row.get("LOW"),
        "изменение_%": row.get("LASTTOPREVPRICE"),
        "объём_сделок": row.get("VALTODAY"),
        "время_обновления": row.get("TIME"),
        "примечание": "Цена с задержкой ~15 минут",
    }


@mcp.tool()
def get_history(
    ticker: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> dict:
    """
    Получить историю цен акции по дням (цена закрытия за каждый торговый день).

    ticker — код бумаги, например SBER.
    start — дата начала в формате ГГГГ-ММ-ДД (например 2024-01-01). Можно не указывать.
    end — дата конца в формате ГГГГ-ММ-ДД. Можно не указывать (тогда до сегодня).
    """
    ticker = ticker.strip().upper()
    if not end:
        end = dt.date.today().isoformat()
    if not start:
        # по умолчанию — последние 90 дней
        start = (dt.date.today() - dt.timedelta(days=90)).isoformat()

    url = f"{BASE}/history/engines/stock/markets/shares/boards/TQBR/securities/{ticker}.json"
    rows = _get_all(url, {"from": start, "till": end}, "history")
    if not rows:
        return {"ошибка": f"Нет истории по '{ticker}' за этот период."}

    result = [
        {
            "дата": r.get("TRADEDATE"),
            "закрытие": r.get("CLOSE"),
            "открытие": r.get("OPEN"),
            "максимум": r.get("HIGH"),
            "минимум": r.get("LOW"),
            "объём": r.get("VOLUME"),
        }
        for r in rows
        if r.get("BOARDID") == "TQBR" or r.get("BOARDID") is None
    ]
    return {"тикер": ticker, "период": f"{start} — {end}", "дней": len(result), "данные": result}


@mcp.tool()
def get_candles(ticker: str, interval: int = 24, days_back: int = 30) -> dict:
    """
    Получить свечи (цены за равные промежутки времени) для построения графиков.

    ticker — код бумаги, например GAZP.
    interval — размер свечи: 1 = минута, 10 = 10 минут, 60 = час, 24 = день,
               7 = неделя, 31 = месяц. По умолчанию день (24).
    days_back — за сколько последних дней взять данные. По умолчанию 30.
    """
    ticker = ticker.strip().upper()
    end = dt.date.today()
    start = end - dt.timedelta(days=days_back)
    url = f"{BASE}/engines/stock/markets/shares/securities/{ticker}/candles.json"
    rows = _get_all(
        url,
        {"interval": interval, "from": start.isoformat(), "till": end.isoformat()},
        "candles",
    )
    if not rows:
        return {"ошибка": f"Нет свечей по '{ticker}'."}

    candles = [
        {
            "время": r.get("begin"),
            "открытие": r.get("open"),
            "закрытие": r.get("close"),
            "максимум": r.get("high"),
            "минимум": r.get("low"),
            "объём": r.get("volume"),
        }
        for r in rows
    ]
    return {"тикер": ticker, "интервал": interval, "свечей": len(candles), "данные": candles}


@mcp.tool()
def search_ticker(query: str) -> dict:
    """
    Найти код (тикер) бумаги по названию компании.

    query — часть названия, например "сбер", "газпром", "яндекс".
    Возвращает список подходящих бумаг с их кодами.
    """
    url = f"{BASE}/securities.json"
    data = _get(url, {"q": query, "engine": "stock", "market": "shares"})
    rows = _table(data, "securities")
    found = [
        {
            "тикер": r.get("secid"),
            "название": r.get("name") or r.get("shortname"),
            "тип": r.get("type"),
        }
        for r in rows[:15]
    ]
    if not found:
        return {"ошибка": f"Ничего не нашёл по запросу '{query}'."}
    return {"запрос": query, "найдено": found}


@mcp.tool()
def compute_indicators(ticker: str, days_back: int = 120) -> dict:
    """
    Посчитать простые технические индикаторы по акции: скользящие средние и RSI.
    Полезно, чтобы Claude получал готовые цифры для анализа стратегии.

    ticker — код бумаги, например SBER.
    days_back — за сколько дней брать историю для расчёта. По умолчанию 120.
    """
    ticker = ticker.strip().upper()
    end = dt.date.today()
    start = end - dt.timedelta(days=days_back)
    url = f"{BASE}/history/engines/stock/markets/shares/boards/TQBR/securities/{ticker}.json"
    rows = _get_all(url, {"from": start.isoformat(), "till": end.isoformat()}, "history")
    closes = [r["CLOSE"] for r in rows if r.get("CLOSE") is not None]
    if len(closes) < 20:
        return {"ошибка": f"Слишком мало данных по '{ticker}' для расчёта."}

    def sma(values, n):
        if len(values) < n:
            return None
        return round(sum(values[-n:]) / n, 2)

    def rsi(values, n=14):
        if len(values) < n + 1:
            return None
        gains, losses = [], []
        for i in range(-n, 0):
            change = values[i] - values[i - 1]
            gains.append(max(change, 0))
            losses.append(max(-change, 0))
        avg_gain = sum(gains) / n
        avg_loss = sum(losses) / n
        if avg_loss == 0:
            return 100.0
        rs = avg_gain / avg_loss
        return round(100 - (100 / (1 + rs)), 1)

    return {
        "тикер": ticker,
        "последняя_цена": closes[-1],
        "SMA_20": sma(closes, 20),
        "SMA_50": sma(closes, 50),
        "RSI_14": rsi(closes, 14),
        "подсказка": "SMA — средняя цена за N дней. RSI выше 70 — возможна перекупленность, ниже 30 — перепроданность.",
    }


if __name__ == "__main__":
    # Запуск сервера так, чтобы к нему можно было подключиться из интернета
    import os

    port = int(os.environ.get("PORT", 8000))
    # host_origin_protection=False — разрешаем подключение с адреса хостинга (Render).
    # Это безопасно: сервер отдаёт только открытые данные биржи, без паролей и действий.
    mcp.run(
        transport="http",
        host="0.0.0.0",
        port=port,
        host_origin_protection=False,
    )

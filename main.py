import asyncio
import os
import re
import time
from typing import Dict, Optional
from config import token

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message
from aiogram.types import (
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Message,
)


TOKEN = os.getenv("BOT_TOKEN", token)

router = Router()

# Переменные величин
LENGTH_TO_M = {"mm": 0.001, "cm": 0.01, "m": 1.0, "km": 1000.0, "mi": 1609.344, "ft": 0.3048}
WEIGHT_TO_G = {"mg": 0.001, "g": 1.0, "kg": 1000.0, "lb": 453.59237, "oz": 28.349523125}

# Приоритетные ID для популярных тикеров при коллизиях
PREFERRED_COIN_IDS: Dict[str, str] = {
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "USDT": "tether",
    "USDC": "usd-coin",
    "BNB": "binancecoin",
    "SOL": "solana",
    "XRP": "ripple",
    "TON": "the-open-network",
    "DOGE": "dogecoin",
    "ADA": "cardano",
    "TRX": "tron",
    "LTC": "litecoin",
}

# Кэш списка монет CoinGecko: {symbol_upper: coin_id}
_coins_cache: Dict[str, str] = {}
_coins_cache_ts: float = 0.0
COINS_CACHE_TTL = 3600.0  # 1 час

# Настройка формата
EXPR_RE = re.compile(
    r"^\s*(\d+(?:[.,]\d+)?)\s*([a-zA-Zа-яА-Я0-9_-]+)\s*(?:=|->|в|to)\s*([a-zA-Zа-яА-Я0-9_-]+)\s*$",
    re.IGNORECASE,
)


async def get_coin_map(session: aiohttp.ClientSession) -> Dict[str, str]:
    global _coins_cache, _coins_cache_ts
    now = time.monotonic()
    if _coins_cache and (now - _coins_cache_ts) < COINS_CACHE_TTL:
        return _coins_cache

    url = "https://api.coingecko.com/api/v3/coins/list"
    try:
        async with session.get(url, timeout=15) as resp:
            if resp.status == 200:
                coins = await resp.json()
                mapping: Dict[str, str] = {}
                for item in coins:
                    sym = (item.get("symbol") or "").upper()
                    cid = item.get("id") or ""
                    if sym and cid and sym not in mapping:
                        mapping[sym] = cid
                for sym, cid in PREFERRED_COIN_IDS.items():
                    mapping[sym] = cid
                if mapping:
                    _coins_cache = mapping
                    _coins_cache_ts = now
    except Exception:
        pass

    return _coins_cache


async def fetch_fiat_rate(session: aiohttp.ClientSession, src: str, dst: str) -> Optional[float]:
    src, dst = src.upper(), dst.upper()
    if src == dst:
        return 1.0

    url = "https://api.frankfurter.app/latest"
    try:
        async with session.get(url, params={"from": src, "to": dst}, timeout=5) as resp:
            if resp.status == 200:
                data = await resp.json()
                rate = data.get("rates", {}).get(dst)
                if rate:
                    return float(rate)
    except Exception:
        pass

    fb_url = f"https://open.er-api.com/v6/latest/{src}"
    try:
        async with session.get(fb_url, timeout=5) as resp:
            if resp.status == 200:
                data = await resp.json()
                if data.get("result") == "success":
                    rate = data.get("rates", {}).get(dst)
                    if rate:
                        return float(rate)
    except Exception:
        pass

    return None


async def fetch_rate(session: aiohttp.ClientSession, src: str, dst: str) -> Optional[float]:
    src, dst = src.upper(), dst.upper()
    if src == dst:
        return 1.0

    coin_map = await get_coin_map(session)
    src_id = coin_map.get(src)
    dst_id = coin_map.get(dst)

    if src_id or dst_id:
        ids_to_query = [cid for cid in (src_id, dst_id) if cid]
        vs_currencies = {dst.lower(), src.lower(), "usd"}
        url = "https://api.coingecko.com/api/v3/simple/price"
        params = {"ids": ",".join(ids_to_query), "vs_currencies": ",".join(vs_currencies)}
        try:
            async with session.get(url, params=params, timeout=7) as resp:
                if resp.status == 200:
                    data = await resp.json()

                    # Прямой курс крипта -> валюта/крипта
                    if src_id and dst.lower() in data.get(src_id, {}):
                        return float(data[src_id][dst.lower()])

                    # Крипта -> любая фиатная валюта через USD
                    if src_id and "usd" in data.get(src_id, {}):
                        src_usd = float(data[src_id]["usd"])
                        if dst == "USD":
                            return src_usd
                        usd_to_dst = await fetch_fiat_rate(session, "USD", dst)
                        if usd_to_dst:
                            return src_usd * usd_to_dst

                    # Фиат/крипта -> крипта
                    if dst_id and "usd" in data.get(dst_id, {}):
                        dst_usd = float(data[dst_id]["usd"])
                        if dst_usd > 0:
                            if src == "USD":
                                return 1.0 / dst_usd
                            if src_id and "usd" in data.get(src_id, {}):
                                return float(data[src_id]["usd"]) / dst_usd
                            src_to_usd = await fetch_fiat_rate(session, src, "USD")
                            if src_to_usd:
                                return src_to_usd / dst_usd
        except Exception:
            pass

    return await fetch_fiat_rate(session, src, dst)


def convert_unit(amount: float, src: str, dst: str) -> Optional[float]:
    s, d = src.lower(), dst.lower()
    if s in LENGTH_TO_M and d in LENGTH_TO_M:
        return amount * LENGTH_TO_M[s] / LENGTH_TO_M[d]
    if s in WEIGHT_TO_G and d in WEIGHT_TO_G:
        return amount * WEIGHT_TO_G[s] / WEIGHT_TO_G[d]
    return None


def format_number(val: float) -> str:
    if abs(val) < 0.01 and val != 0:
        return f"{val:.8f}".rstrip("0").rstrip(".")
    return f"{val:.4f}".rstrip("0").rstrip(".")


async def evaluate_expression(text: str) -> Optional[str]:
    match = EXPR_RE.match(text)
    if not match:
        return None

    amount_str, raw_src, raw_dst = match.groups()
    amount = float(amount_str.replace(",", "."))

    # 1. Единицы измерения
    unit_res = convert_unit(amount, raw_src, raw_dst)
    if unit_res is not None:
        return f"{amount:g} {raw_src.lower()} = {unit_res:g} {raw_dst.lower()}"

    # 2. Курсы валют / крипты
    async with aiohttp.ClientSession() as session:
        rate = await fetch_rate(session, raw_src, raw_dst)
        if rate is None:
            return None
        total = amount * rate
        return f"{amount:g} {raw_src.lower()} = {format_number(total)} {raw_dst.lower()}"


# --- INLINE MODE HANDLER ---
@router.inline_query()
async def handle_inline_query(inline_query: InlineQuery):
    text = inline_query.query.strip()
    if not text:
        return

    result_text = await evaluate_expression(text)
    if not result_text:
        return

    item = InlineQueryResultArticle(
        id="calc_res",
        title=result_text,
        description="Нажмите, чтобы отправить результат в чат",
        input_message_content=InputTextMessageContent(message_text=result_text),
    )

    await inline_query.answer(results=[item], cache_time=10)


# Команды и ответы
@router.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "Добро пожаловать!\n"
        "All In One Calculator - это проект с открытым исходным кодом, который позволяет легко и просто считать практически любые валюты и величины.\n"
        "\n"
        "Как использовать?\n"
        "Внутри бота необходимо всего лишь написать сообщение в формате: кол-во из = в. Например:\n"
        "`20 ton = rub`\n"
        "\n"
        "Если вы хотите использовать бота в личных чатах/группах/каналах используйте сообщение прямо в чате (добавлять бота не нужно): @calcallinone\_bot кол-во из = в. Например:\n"
        "`@calcallinone_bot 1 ton = rub`\n"
        "\n"
        "Сейчас бот находится в разработке, могут быть ошибки и баги. Вы можете сообщить об этом создателю @qiaelel или создать issue в GitHub.\n"        
        "Beta v.1.0",
        parse_mode="Markdown",
    )


@router.message(F.chat.type.in_({"private", "group", "supergroup"}), F.text)
async def handle_chat_message(message: Message):
    res = await evaluate_expression(message.text)
    if res:
        await message.answer(res)


@router.channel_post(F.text)
async def handle_channel_post(post: Message):
    res = await evaluate_expression(post.text)
    if res:
        await post.reply(res)




async def main():
    bot = Bot(token=TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(
        bot,
        allowed_updates=["message", "callback_query", "channel_post", "inline_query"],
    )


if __name__ == "__main__":
    asyncio.run(main())
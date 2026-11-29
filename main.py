#!/usr/bin/env -S uv run --with-requirements requirements.txt
# spanish-elections-bot
# Copyright (C) 2019, Sergio Conde Gomez <skgsergio@gmail.com>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

import asyncio
import hashlib
import logging
import os

import aiohttp
import telebot
from telebot import types
from telebot.async_telebot import AsyncTeleBot
from telebot.asyncio_helper import ApiTelegramException

import elections

CACHE_TIME = 30

DATA_ERRORS = (elections.FetchError, LookupError, TypeError, ValueError)
TELEGRAM_ERRORS = (ApiTelegramException, aiohttp.ClientError, TimeoutError)


logger = telebot.logger
logger.setLevel(logging.INFO)

token = os.environ.get("BOT_TOKEN", "").strip()

if not token:
    raise SystemExit("Define la variable de entorno BOT_TOKEN")

bot = AsyncTeleBot(token)

username = None


@bot.message_handler(commands=["start", "help"])
async def i_am_inline(message):
    await bot.reply_to(
        message,
        f"Soy un bot inline, escribe en cualquier chat @{username} y te saldrá un menú.\n\nNo necesito estar en grupo para funcionar.",
    )


@bot.message_handler(content_types=["new_chat_members"])
async def i_dont_like_groups(message):
    try:
        logger.info(f"Leaving: {message.chat.title} ({message.chat.id})")
        await bot.leave_chat(message.chat.id)

    except TELEGRAM_ERRORS as error:
        logger.error(error)


async def answer_places(section, places):
    if section == "avances":
        fetches = [elections.getAV(scope_id) for scope_id in places]

    else:
        fetches = [elections.getResults(scope_id, section) for scope_id in places]

    outcomes = await asyncio.gather(*fetches, return_exceptions=True)

    articles = []
    errors = []

    for (scope_id, place), outcome in zip(places.items(), outcomes):
        if isinstance(outcome, Exception):
            errors.append(outcome)
            continue

        title = f"{place['name']} ({scope_id.lstrip('0')})"
        articles.append(
            types.InlineQueryResultArticle(
                hashlib.sha256(
                    section.encode("utf-8") + title.encode("utf-8")
                ).hexdigest(),
                title,
                format_av(place, outcome)
                if section == "avances"
                else format_res(section, place, outcome),
                description=f"{place['level']}",
            )
        )

    if errors:
        logger.error(f"{len(errors)}/{len(places)} lugares fallaron: {errors[0]}")

    if errors and not articles:
        raise errors[0]

    return articles


@bot.inline_handler(lambda inline_query: True)
async def query_elections(inline_query):
    try:
        words = inline_query.query.split(" ")
        section = words[0]
        place_query = " ".join(words[1:])

        if section not in elections.CODES and section != "avances":
            await bot.answer_inline_query(
                inline_query.id,
                [
                    types.InlineQueryResultArticle(
                        "None",
                        "Escribe que dato quieres consultar:",
                        types.InputTextMessageContent(
                            f"No has especificado el dato a consultar: {', '.join(elections.CODES.keys())}, avances"
                        ),
                        description=f"{', '.join(elections.CODES.keys())}, avances",
                    )
                ],
            )

        else:
            places = await elections.getPlaces(place_query)
            user = inline_query.from_user

            logger.info(
                f"[{user.id}][{user.first_name} {user.last_name} @{user.username}]: {section} {place_query} - Results: {[place['name'] for place in places.values()]}"
            )

            await bot.answer_inline_query(
                inline_query.id,
                await answer_places(section, places),
                cache_time=CACHE_TIME,
            )

    except (*DATA_ERRORS, *TELEGRAM_ERRORS) as error:
        logger.error(error)

        try:
            await bot.answer_inline_query(
                inline_query.id,
                [
                    types.InlineQueryResultArticle(
                        "unavailable",
                        "Datos no disponibles ahora",
                        types.InputTextMessageContent(
                            "La web de resultados no responde en este momento, inténtalo de nuevo en un rato."
                        ),
                        description="Inténtalo de nuevo en un rato",
                    )
                ],
                cache_time=5,
            )

        except TELEGRAM_ERRORS as fallback_error:
            logger.error(fallback_error)


def num(number, sign=False):
    number = round(number, 2)

    if number == int(number):
        number = int(number)

    text = f"{number:{'+' if sign else ''},}"
    return text.replace(",", "\0").replace(".", ",").replace("\0", ".")


def format_delta(delta, suffix=""):
    return f" [<i>{num(delta, True)}{suffix}</i>]" if delta else ""


def format_res(section, place, result):
    totals, party_results, candidates = result

    link = f'<a href="{elections.getLink(section, place)}">Ver datos</a>'

    if not totals["counted"]:
        text = f"Resultados <i>{section}</i> en <b>{place['name']}</b> (<i>{place['level']}</i>)\n\nAún no ha comenzado el escrutinio.\n\n{link}"
        return types.InputTextMessageContent(text, parse_mode="HTML")

    text = f"Resultados <i>{section}</i> en <b>{place['name']}</b> (<i>{place['level']}</i>) al <b>{num(totals['counted'])}%</b> escrutado\n\n"

    text += f"<b>Participación</b>: {num(totals['turnout'])}%{format_delta(totals['turnout_delta'], ' pp')}\n\n"

    text += f"<b>Abstención</b>: {num(totals['abstention'])}%{format_delta(totals['abstention_delta'], ' pp')}\n"
    text += f"<b>Nulos</b>: {num(totals['null'])}%{format_delta(totals['null_delta'], ' pp')}\n"
    text += f"<b>En Blanco</b>: {num(totals['blank'])}%{format_delta(totals['blank_delta'], ' pp')}\n"

    if candidates:
        text += f"\nLos <b>{len(candidates)}</b> candidatos más votados:\n"

        for candidate in candidates:
            text += f"\n<b>{candidate['name']}</b> (<i>{candidate['party']}</i>): {num(candidate['votes'])} ({num(candidate['percentage'])}%)"

    else:
        ranking = "con más escaños" if totals["seats_total"] else "más votadas"
        text += f"\nLas <b>{len(party_results)}</b> candidaturas {ranking}:\n"

        for party in party_results:
            seats = (
                f"{num(party['seats'])}{format_delta(party['seats_delta'])} | "
                if totals["seats_total"]
                else ""
            )
            text += f"\n<b>{party['party']}</b>: {seats}{num(party['votes'])} ({num(party['percentage'])}%){format_delta(party['percentage_delta'], ' pp')}"

    text += f"\n\n{link}"

    return types.InputTextMessageContent(text, parse_mode="HTML")


def format_av(place, advances):
    text = f"Avances de participación en <b>{place['name']}</b>\n"

    if advances:
        for advance in advances:
            deltas = (advance.get("avancesAnt") or [{}])[0].get("deltas") or {}
            text += f"\n• {advance['hora']}: {num(elections.val(advance['votos']))} ({num(elections.val(advance['participacion']))}%)"

            if deltas:
                text += f" [<i>{num(deltas['votos'], True)}</i> (<i>{num(deltas['participacion'], True)}</i>)]"
    else:
        text += "\n• Aún no hay avances de participación"

    return types.InputTextMessageContent(text, parse_mode="HTML")


async def main():
    global username

    username = (await bot.get_me()).username

    logger.info(f"Bot: @{username}")

    try:
        await bot.infinity_polling()

    finally:
        await elections.close()


asyncio.run(main())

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
import difflib
import json
import os
import time
import unicodedata

import aiohttp

SITE_BASE = "https://resultados.29neleccionesgenerales.es"
API = SITE_BASE + "/backend-difu"
NOMENCLATOR = API + "/nomenclator/getNomenclator"
PARTIES = API + "/nomenclator/getPartidosColorAgrup"
SCOPE = API + "/scope/data/getScopeData/{scope}/{order}/{election}/{moment}/0"
LINK = SITE_BASE + "/{section}/{slug}/{index}"
CONVOCATORIA = "11-26"
TOTAL_NAME = "España"

USER_AGENT = (
    os.environ.get("USER_AGENT", "").strip()
    or "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)

CACHE_TTL = 60
ERROR_TTL = 10
TIMEOUT = 15
NOMENCLATOR_TIMEOUT = 90
RESULTS_LIMIT = 15

CODES = {
    "congreso": (2, 1, "congreso"),
    "senado": (3, 2, "senado"),
}

SECTIONS = {
    "avances": "avances",
    "congreso": "escrutinio",
    "senado": "escrutinio",
}

SEARCH_LEVELS = {1, 20, 30, 70, 90}

loaded = False
places = {}
names = {}
parties = {}

cache = {}
failures = {}
pending = {}
nomenclator_lock = asyncio.Lock()
_session = None


class FetchError(Exception):
    pass


def session():
    global _session

    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(headers={"User-Agent": USER_AGENT})

    return _session


async def close():
    if _session is not None and not _session.closed:
        await _session.close()


def normalize(text):
    return "".join(
        char
        for char in unicodedata.normalize("NFD", text.lower())
        if unicodedata.category(char) != "Mn"
    )


def prune(now):
    for store in (cache, failures):
        for url in [url for url, (expires, _) in store.items() if expires <= now]:
            del store[url]


async def fetch(url, timeout, ttl):
    try:
        async with session().get(
            url, timeout=aiohttp.ClientTimeout(total=timeout)
        ) as response:
            if response.status != 200:
                raise FetchError(
                    f"Error descargando {url}. HTTP Status: {response.status} (WAF: {response.headers.get('x-amzn-waf-action')})"
                )

            data = json.loads(await response.read())

        now = time.monotonic()
        prune(now)
        failures.pop(url, None)

        if ttl:
            cache[url] = (now + ttl, data)

        return data

    except (aiohttp.ClientError, TimeoutError, ValueError, FetchError) as error:
        message = str(error) or type(error).__name__
        now = time.monotonic()
        prune(now)
        failures[url] = (now + ERROR_TTL, message)
        raise FetchError(message) from error

    finally:
        pending.pop(url, None)


async def get(url, timeout=TIMEOUT, ttl=CACHE_TTL):
    now = time.monotonic()
    cached = cache.get(url)

    if cached and cached[0] > now:
        return cached[1]

    failure = failures.get(url)

    if failure and failure[0] > now:
        raise FetchError(failure[1])

    task = pending.get(url)

    if task is None:
        task = asyncio.ensure_future(fetch(url, timeout, ttl))
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        pending[url] = task

    return await asyncio.shield(task)


async def loadNomenclator():
    global loaded

    if loaded:
        return

    async with nomenclator_lock:
        if loaded:
            return

        nomenclator, parties_data = await asyncio.gather(
            get(NOMENCLATOR, timeout=NOMENCLATOR_TIMEOUT, ttl=0), get(PARTIES, ttl=0)
        )

        level_names = {
            level["l"]: level["n"].capitalize() for level in nomenclator["levels"]
        }

        congreso_election = CODES["congreso"][0]
        scopes = next(
            election
            for election in nomenclator["amb"]
            if election["elec"] == congreso_election
        )["ambitos"]

        new_places = {}
        new_names = {}

        for scope in scopes:
            if scope["l"] in SEARCH_LEVELS:
                new_places[scope["c"]] = {
                    "name": scope["n"],
                    "level": level_names[scope["l"]],
                    "index": scope["i"],
                }
                new_names.setdefault(normalize(scope["n"]), []).append(scope["c"])

        new_parties = {}

        for election in parties_data["elecciones"]:
            convocatoria = election["convocatoria"].get(CONVOCATORIA, {"partidos": {}})
            new_parties[election["eleccion"]] = {
                code: party["siglas"]
                for code, party in convocatoria["partidos"].items()
            }

        places.clear()
        places.update(new_places)
        names.clear()
        names.update(new_names)
        parties.clear()
        parties.update(new_parties)

        loaded = True


def getLink(section, place):
    return LINK.format(
        section=SECTIONS[section],
        slug=CODES.get(section, CODES["congreso"])[2],
        index=place["index"],
    )


def matchPlaces(name, limit, max_results):
    query = normalize(name or TOTAL_NAME)

    matched = [candidate for candidate in names if candidate == query]
    matched += [
        candidate
        for candidate in names
        if candidate.startswith(query) and candidate not in matched
    ]

    if name:
        matched += [
            candidate
            for candidate in difflib.get_close_matches(
                query, names.keys(), n=limit, cutoff=0.7
            )
            if candidate not in matched
        ]

    scope_ids = [scope_id for candidate in matched for scope_id in names[candidate]]

    return {scope_id: places[scope_id] for scope_id in scope_ids[:max_results]}


async def getPlaces(name, limit=4, max_results=10):
    await loadNomenclator()

    return await asyncio.to_thread(matchPlaces, name, limit, max_results)


async def getScope(scope_id, section, moment):
    election, order, _ = CODES[section]
    url = SCOPE.format(scope=scope_id, order=order, election=election, moment=moment)

    return (await get(url))["scope"]


def val(value):
    return value["def"] if value and value.get("def") else (value or {}).get("pro", 0)


def phase(field):
    return "def" if field.get("def") and field["def"] != field.get("pro") else "pro"


def delta_vs_previous(field, previous_field):
    if not field or not previous_field:
        return None

    key = phase(field)

    return round(field[key] - previous_field[key], 2)


async def getResults(scope_id, section, limit=RESULTS_LIMIT):
    scope = await getScope(scope_id, section, 1)
    scrutiny = scope["escrutinio"]
    previous = (scrutiny.get("escrutinioAnt") or [{}])[0]
    party_names = parties[CODES[section][0]]

    party_results = []

    for party in scrutiny["partidos"] or []:
        if party["codigo"] in ("00", "9998"):
            continue

        delta = (party.get("partidosEnfrentamiento") or [{}])[0].get("delta")

        party_results.append(
            {
                "party": party_names.get(party["codigo"], party["codigo"]),
                "seats": val(party["cargos"]),
                "votes": val(party["votos"]),
                "percentage": val(party["porcentaje"]),
                "seats_delta": val(delta["cargos"]) if delta else None,
                "percentage_delta": val(delta["votosPorc"]) if delta else None,
            }
        )

    candidates = []

    for candidate in scrutiny.get("candidaturas") or []:
        party_code = candidate["partido"]["codigo"]

        candidates.append(
            {
                "party": party_names.get(party_code, party_code),
                "name": f"{candidate['nombre']} {candidate['apellido1']}",
                "votes": val(candidate["votos"]),
                "percentage": val(candidate["porcentaje"]),
                "elected": bool(candidate.get("cargo")),
            }
        )

    party_results.sort(key=lambda row: (row["seats"], row["votes"]), reverse=True)
    candidates.sort(key=lambda row: (row["elected"], row["votes"]), reverse=True)

    totals = {
        "counted": val(scrutiny["porcMesasEscrutadas"]),
        "seats_total": scrutiny.get("cargos") or 0,
        "turnout": val(scrutiny["participacion"]),
        "turnout_delta": delta_vs_previous(
            scrutiny["participacion"], previous.get("participacion")
        ),
        "abstention": val(scrutiny["porcAbstencion"]),
        "abstention_delta": delta_vs_previous(
            scrutiny["porcAbstencion"], previous.get("porcAbstencion")
        ),
        "null": val(scrutiny["porcVotosNulos"]),
        "null_delta": delta_vs_previous(
            scrutiny["porcVotosNulos"], previous.get("porcVotosNulos")
        ),
        "blank": val(scrutiny["porcVotosBlancos"]),
        "blank_delta": delta_vs_previous(
            scrutiny["porcVotosBlancos"], previous.get("porcVotosBlancos")
        ),
    }

    return (
        totals,
        party_results[:limit],
        candidates[:limit] if scope.get("flagVotaCandidato") else [],
    )


async def getAV(scope_id):
    scope = await getScope(scope_id, "congreso", 0)

    return (scope.get("avances") or {}).get("avances") or []

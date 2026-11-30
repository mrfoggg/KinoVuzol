import json
import logging
from datetime import date
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

from django.utils.translation import gettext as _
from django.views.decorators.debug import sensitive_variables

from .company_import import tvdb_companies
from .imdb_ids import normalize_imdb_id
from .landscape_images import supports_image_language
from .movie_finances import movie_amount
from .production_countries import origin_countries, provider_countries
from .provider_credentials import ProviderCredentialsError, get_provider_credentials


LANGUAGE_CODES = {"ru": "rus", "uk": "ukr", "en": "eng"}
ARTWORK_ORIGIN = "https://artworks.thetvdb.com"
SERIES_CLEARLOGO = 23
MOVIE_CLEARLOGO = 25
SEASON_POSTER = 7
SERIES_POSTER = 2
SERIES_STATUS = {"Continuing": "Returning Series", "Upcoming": "Planned", "Ended": "Ended"}
logger = logging.getLogger(__name__)


class TVDBError(Exception):
    pass


class TVDBInvalidSeasonEpisodes(TVDBError):
    pass


def imdb_remote_id(payload, *, person=False):
    rows = payload.get("remoteIds")
    if not isinstance(rows, list):
        return ""
    ids = {
        normalize_imdb_id(row.get("id"), person=person)
        for row in rows
        if isinstance(row, dict) and str(row.get("sourceName", "")).casefold() == "imdb"
    } - {""}
    return next(iter(ids)) if len(ids) == 1 else ""


def get_person_imdb_id(external_id):
    payload = _request(f"people/{external_id}/extended", token=_login())
    if not isinstance(payload, dict) or payload.get("id") != external_id:
        raise TVDBError(_("Не удалось загрузить IMDb ID человека."))
    return imdb_remote_id(payload, person=True)


def search_people(query, *, language):
    return _search("person", query, language=language, year=None)


def search_series(query, *, language, year=None):
    return _search("series", query, language=language, year=year)


def search_movies(query, *, language, year=None):
    return _search("movie", query, language=language, year=year)


@sensitive_variables("token")
def _search(media_type, query, *, language, year):
    section = {"series": "series", "movie": "movies", "person": "people"}[media_type]
    token = _login()
    params = {"query": query, "type": media_type}
    if year is not None:
        params["year"] = year
    data = _request(f"search?{urlencode(params)}", token=token, data_type=list, missing_ok=True)
    code = LANGUAGE_CODES[language]
    results = []
    for record in data or []:
        external_id = str(record.get("tvdb_id", "")) if isinstance(record, dict) else ""
        if not external_id.isascii() or not external_id.isdecimal() or len(external_id) > 10:
            continue
        external_id = int(external_id)
        if not 1 <= external_id <= 2147483647:
            continue
        title = record.get("name") or ""
        slug = record.get("slug")
        results.append({
            "id": external_id,
            "name": (record.get("translations") or {}).get(code) or title,
            "original_name": title,
            "overview": (record.get("overviews") or {}).get(code) or record.get("overview"),
            "first_air_date": str(record.get("year") or record.get("first_air_time") or ""),
            "photo": artwork_url(record.get("image_url")) if media_type == "person" else "",
            "source_url": f"https://www.thetvdb.com/{section}/{quote(slug, safe='')}" if slug else "",
        })
    return results


@sensitive_variables("token")
def parse_credits(characters):
    # Пустой список допустим. Отсутствующее поле не должно стирать сохранённые титры.
    # An empty list is valid. A missing field must not erase saved credits.
    if not isinstance(characters, list) or any(not isinstance(row, dict) for row in characters):
        raise TVDBError(_("TheTVDB вернул некорректные данные титров."))
    rows = []
    for index, row in enumerate(characters):
        person_id = row.get("peopleId")
        name = row.get("personName")
        role = row.get("peopleType")
        if type(person_id) is not int or person_id <= 0 or not isinstance(name, str) or not name.strip():
            continue
        if not isinstance(role, str) or not role.strip():
            continue
        role = role.strip()
        character = row.get("name")
        is_actor = role.casefold() in {"actor", "actress", "guest star", "guest actor", "voice actor"}
        order = row.get("sort")
        rows.append((
            str(person_id), name.strip()[:255], artwork_url(row.get("personImgURL")),
            character[:500] if is_actor and isinstance(character, str) else "",
            "" if is_actor else role[:500], "",
            order if type(order) is int and 0 <= order <= 2147483647 else index,
        ))
    return rows


@sensitive_variables("token")
def fetch_credits(section, external_id):
    payload = _request(f"{section}/{external_id}/extended", token=_login())
    if payload.get("id") != external_id:
        raise TVDBError(_("TheTVDB вернул некорректные данные титров."))
    return parse_credits(payload.get("characters"))


def get_movie(external_id, *, credit_data=None, company_data=None):
    token = _login()
    payload = _request(f"movies/{external_id}/extended?meta=translations", token=token)
    if credit_data is not None:
        try:
            credit_data["rows"] = parse_credits(payload.get("characters"))
        except TVDBError:
            # Без достоверного списка сохраняем метаданные фильма и прежние титры.
            logging.getLogger(__name__).warning("TheTVDB: некорректные титры фильма #%s.", external_id)
    try:
        if company_data is not None:
            company_data.update(tvdb_companies(payload, artwork_url))
        title = payload["name"]
        runtime = payload.get("runtime")
        if payload["id"] != external_id or not isinstance(title, str) or not title.strip():
            raise ValueError
        if runtime is not None and (type(runtime) is not int or not 0 <= runtime <= 2147483647):
            raise ValueError
        original_language = payload.get("originalLanguage") or ""
        released = (payload.get("first_release") or {}).get("date")
        slug = payload.get("slug") or ""
        fields = {
            "imdb_id": imdb_remote_id(payload),
            "original_title": title,
            "original_language": original_language,
            "production_countries": provider_countries(
                payload.get("production_countries"), country_key="country",
            ),
            "origin_countries": origin_countries(payload.get("originalCountry")),
            "release_date": date.fromisoformat(released) if released else None,
            "runtime": runtime,
            "budget": movie_amount(payload.get("budget")),
            "box_office": movie_amount(payload.get("boxOffice")),
            "poster_url": artwork_url(payload.get("image")),
            **_image_fields(payload.get("artworks"), logo_type=MOVIE_CLEARLOGO),
            "source_url": f"https://www.thetvdb.com/movies/{quote(slug, safe='')}" if slug else "",
        }
        embedded = payload.get("translations") or {}
        titles = _translations(embedded.get("nameTranslations") or [], "name")
        overviews = _translations(embedded.get("overviewTranslations") or [], "overview")
        titles.setdefault(original_language, title)
        genres = [
            {"id": row["id"], "name": row["name"]}
            for row in payload.get("genres") or []
            if isinstance(row, dict) and type(row.get("id")) is int and isinstance(row.get("name"), str)
        ]
        translations = {}
        for code, remote in LANGUAGE_CODES.items():
            name, overview = titles.get(remote, ""), overviews.get(remote, "")
            if (
                (not name and remote in (payload.get("nameTranslations") or []))
                or (not overview and remote in (payload.get("overviewTranslations") or []))
            ):
                entry = _request(f"movies/{external_id}/translations/{remote}", token=token, missing_ok=True)
                if entry and entry.get("language") == remote and not entry.get("isAlias"):
                    name = name or entry.get("name") or ""
                    overview = overview or entry.get("overview") or ""
            if name or overview:
                translations[code] = {"title": name, "overview": overview, "genres": genres}
        return fields, translations
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise TVDBError(_("TheTVDB вернул некорректные данные фильма.")) from error


def get_series(external_id, *, credit_data=None, company_data=None):
    token = _login()
    payload = _request(f"series/{external_id}/extended?meta=translations", token=token)
    if credit_data is not None:
        credit_data.extend(parse_credits(payload.get("characters")))
    try:
        if company_data is not None:
            company_data.update(tvdb_companies(payload, artwork_url))
        title = payload["name"]
        if payload["id"] != external_id or not isinstance(title, str) or not title.strip():
            raise ValueError
        original_language = payload.get("originalLanguage") or ""
        first_air_date = payload.get("firstAired")
        last_air_date = payload.get("lastAired")
        status = (payload.get("status") or {}).get("name")
        slug = payload.get("slug") or ""
        card = {
            "imdb_id": imdb_remote_id(payload),
            "original_title": title,
            "original_language": original_language,
            "production_countries": provider_countries(
                payload.get("production_countries"), country_key="country",
            ),
            "origin_countries": origin_countries(payload.get("originalCountry") or payload.get("country")),
            "first_air_date": date.fromisoformat(first_air_date) if first_air_date else None,
            "last_air_date": date.fromisoformat(last_air_date) if last_air_date else None,
            "status": SERIES_STATUS.get(status, ""),
            "poster_url": artwork_url(payload.get("image")),
            **_image_fields(payload.get("artworks"), logo_type=SERIES_CLEARLOGO, poster_type=SERIES_POSTER),
            "source_url": f"https://www.thetvdb.com/series/{quote(slug, safe='')}" if slug else "",
        }

        translated = payload.get("translations") or {}
        titles = _translations(translated.get("nameTranslations") or [], "name")
        overviews = _translations(translated.get("overviewTranslations") or [], "overview")
        # Исходный текст добавляем только в его язык, чтобы не выдавать его за перевод.
        # Store the original text only under its own language to preserve translation accuracy.
        titles.setdefault(original_language, title)
        overviews.setdefault(original_language, payload.get("overview") or "")
        genres = [
            {"id": genre["id"], "name": genre["name"]}
            for genre in payload.get("genres") or []
            if isinstance(genre, dict) and type(genre.get("id")) is int and isinstance(genre.get("name"), str)
        ]
        translations = {
            code: {"title": titles.get(remote, ""), "overview": overviews.get(remote, ""), "genres": genres}
            for code, remote in LANGUAGE_CODES.items()
            if titles.get(remote) or overviews.get(remote)
        }
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise TVDBError(_("TheTVDB вернул некорректные данные сериала.")) from error
    return card, translations


@sensitive_variables("token")
def get_aired_seasons(external_id):
    token = _login()
    series = _request(f"series/{external_id}/extended?short=true", token=token)
    try:
        if series["id"] != external_id or not isinstance(series["seasons"], list):
            raise ValueError

        seasons = {}
        numbers = set()
        for row in series["seasons"]:
            # У одного сериала могут быть эфирный, DVD и другие порядки сезонов.
            # A series can have aired, DVD, and other season orders.
            if (row.get("type") or {}).get("type") != "official":
                continue
            season_id, number = row["id"], row["number"]
            if (
                row.get("seriesId") != external_id
                or type(season_id) is not int or season_id <= 0 or season_id in seasons
                or type(number) is not int or not 0 <= number <= 2147483647 or number in numbers
            ):
                raise ValueError
            fields, translations = get_aired_season(external_id, season_id, number, token=token)
            seasons[season_id] = (number, fields, translations)
            numbers.add(number)
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise TVDBError(_("TheTVDB вернул некорректные данные сезонов.")) from error
    if not seasons:
        raise TVDBError(_("В TheTVDB нет сезонов в эфирном порядке для этого сериала."))
    return seasons


@sensitive_variables("token")
def get_aired_season(series_id, season_id, number, *, token=None):
    token = token or _login()
    try:
        return _season_metadata(_aired_season_record(series_id, season_id, number, token=token), token=token)
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise TVDBError(_("TheTVDB вернул некорректные данные сезонов.")) from error


@sensitive_variables("token")
def _aired_season_record(series_id, season_id, number, *, token):
    details = _request(f"seasons/{season_id}/extended", token=token)
    # Проверяем эфирный порядок, поскольку DVD-нумерация может отличаться.
    if (details["id"], details["seriesId"], details["number"]) != (
        season_id, series_id, number
    ) or (details.get("type") or {}).get("type") != "official":
        raise ValueError
    return details


@sensitive_variables("token")
def get_aired_season_episodes(series_id, season_id, number, *, target_number=None, episode_credits=None):
    token = _login()
    try:
        details = _aired_season_record(series_id, season_id, number, token=token)
        rows = details.get("episodes")
        if rows is None:
            return {}
        if not isinstance(rows, list):
            logger.warning("TVDB series=%s season=%s (S%s): invalid episode list", series_id, season_id, number)
            raise TVDBInvalidSeasonEpisodes(_("TheTVDB вернул некорректные данные сезонов."))
        episodes = {}
        numbers = set()
        episode_ids = set()
        for row in rows:
            episode_id, episode_number = row["id"], row["number"]
            invalid_id = type(episode_id) is not int or episode_id <= 0
            invalid_number = type(episode_number) is not int or not 0 <= episode_number <= 2147483647
            reason = next((reason for invalid, reason in (
                (invalid_id, "invalid episode ID"),
                (invalid_number, "invalid episode number"),
                (not invalid_id and episode_id in episode_ids, "duplicate episode ID"),
                (not invalid_number and episode_number in numbers, "duplicate episode number"),
                (row.get("seriesId") not in (None, series_id), "episode belongs to another series"),
            ) if invalid), None)
            if reason:
                logger.warning(
                    "TVDB series=%s season=%s (S%s): %s; episode ID=%s, number=%s",
                    series_id, season_id, number, reason,
                    episode_id if not invalid_id else None, episode_number if not invalid_number else None,
                )
                raise TVDBInvalidSeasonEpisodes(_("TheTVDB вернул некорректные данные сезонов."))
            numbers.add(episode_number)
            episode_ids.add(episode_id)
            # Для привязки одного эпизода запрашиваем переводы только для него.
            if target_number is None or episode_number == target_number:
                fields, translations = _episode_metadata(row, token=token)
                episodes[episode_id] = (episode_number, fields, translations)
                if episode_credits is not None:
                    # Ответ сезона не содержит полных титров эпизода.
                    payload = _request(f"episodes/{episode_id}/extended", token=token)
                    if payload.get("id") != episode_id or payload.get("seriesId") != series_id:
                        raise TVDBError(_("TheTVDB вернул некорректные данные титров."))
                    fields["imdb_id"] = imdb_remote_id(payload)
                    if payload.get("characters") is not None:
                        episode_credits[episode_id] = parse_credits(payload["characters"])
        return episodes
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise TVDBError(_("TheTVDB вернул некорректные данные сезонов.")) from error


@sensitive_variables("token")
def _season_metadata(details, *, token):
    episodes = details.get("episodes")
    if episodes is not None and not isinstance(episodes, list):
        raise ValueError
    air_dates = [
        date.fromisoformat(episode["aired"])
        for episode in episodes or []
        if episode.get("aired")
    ]
    fields = {
        "air_date": min(air_dates, default=None),
        "episode_count": len(episodes) if episodes is not None else None,
        "poster_url": artwork_url(details.get("image")),
        **_image_fields(details.get("artwork"), poster_type=SEASON_POSTER),
    }
    translated = details.get("translations") or []
    titles = _translations(translated, "name")
    overviews = _translations(translated, "overview")
    advertised_titles = details.get("nameTranslations") or []
    advertised_overviews = details.get("overviewTranslations") or []
    translations = {}
    for code, remote in LANGUAGE_CODES.items():
        title = titles.get(remote, "")
        overview = overviews.get(remote, "")
        if (remote in advertised_titles and not title) or (remote in advertised_overviews and not overview):
            record = _request(
                f"seasons/{details['id']}/translations/{remote}", token=token, missing_ok=True
            )
            if record and record.get("language") == remote and not record.get("isAlias"):
                title = title or record.get("name") or ""
                overview = overview or record.get("overview") or ""
        if title or overview:
            translations[code] = {"title": title, "overview": overview}
    return fields, translations


def _translations(entries, field):
    values = {}
    for entry in entries:
        language = entry.get("language")
        value = entry.get(field)
        if isinstance(language, str) and isinstance(value, str) and value.strip() and not entry.get("isAlias"):
            if entry.get("isPrimary") or language not in values:
                values[language] = value
    return values


def _image_fields(artworks, *, logo_type=None, poster_type=None):
    backgrounds = {}
    logos = {}
    posters = {}
    for entry in artworks if isinstance(artworks, list) else []:
        if not isinstance(entry, dict):
            continue
        width, height = entry.get("width"), entry.get("height")
        provider_type = entry.get("type")
        if poster_type is not None and provider_type == poster_type:
            records, image_type = posters, "poster"
        elif not supports_image_language(entry.get("language"), provider_codes=LANGUAGE_CODES):
            continue
        elif provider_type in (SERIES_CLEARLOGO, MOVIE_CLEARLOGO):
            if provider_type != logo_type:
                continue
            records, image_type = logos, "logo"
        else:
            # Фоны TheTVDB имеют формат 16:9 для фильмов, сериалов и сезонов.
            # TheTVDB backgrounds use 16:9 for movies, series, and seasons.
            if type(width) is not int or type(height) is not int or height <= 0 or width * 9 != height * 16:
                continue
            records, image_type = backgrounds, "background"
        url = artwork_url(entry.get("image"))
        if not url or url in records:
            continue
        records[url] = {
            "url": url,
            "type": image_type,
            "provider_type": provider_type,
            "provider_id": entry.get("id"),
            "language": entry.get("language"),
            "width": width,
            "height": height,
            "includes_text": entry.get("includesText"),
            "rating": entry.get("score"),
            "thumbnail_url": artwork_url(entry.get("thumbnail")),
            "tags": entry.get("tagOptions"),
        }
    fields = {"landscape_images": list(backgrounds.values())}
    if logo_type is not None:
        fields["logo_images"] = list(logos.values())
    if poster_type is not None:
        fields["poster_images"] = list(posters.values())
    return fields


def artwork_url(value):
    if not isinstance(value, str) or not value or len(value) > 500:
        return ""
    try:
        url = urlsplit(value)
    except ValueError:
        return ""
    if f"{url.scheme}://{url.netloc}" == ARTWORK_ORIGIN and url.path.startswith("/banners/"):
        return value
    return ""


@sensitive_variables()
def _login():
    try:
        saved = get_provider_credentials("TVDB_API_KEY", "TVDB_PIN")
    except ProviderCredentialsError as error:
        raise TVDBError(str(error)) from error
    if not saved["TVDB_API_KEY"]:
        raise TVDBError(_("Укажите ключ TheTVDB в настройках KinoVuzol."))
    credentials = {"apikey": saved["TVDB_API_KEY"]}
    if saved["TVDB_PIN"]:
        credentials["pin"] = saved["TVDB_PIN"]
    token = _request("login", payload=credentials).get("token")
    if not isinstance(token, str) or not token:
        raise TVDBError(_("TheTVDB не вернул токен доступа."))
    return token


@sensitive_variables()
def _request(path, *, payload=None, token=None, missing_ok=False, data_type=dict, with_links=False):
    request = Request(
        f"https://api4.thetvdb.com/v4/{path}",
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers={"Accept": "application/json"},
    )
    if payload is not None:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urlopen(request, timeout=8) as response:
            envelope = json.load(response)
            data = envelope["data"]
        # При поиске по внешнему ID пустое поле data означает отсутствие совпадений.
        # An empty data field in a remote ID lookup means there are no matches.
        if data is None and missing_ok and path.startswith("search/remoteid/"):
            return None
        if not isinstance(data, data_type):
            raise ValueError(f"TheTVDB data: expected {data_type.__name__}, got {type(data).__name__}")
        return (data, (envelope.get("links") or {}).get("next")) if with_links else data
    except HTTPError as error:
        if error.code in (401, 403):
            raise TVDBError(_("TheTVDB отклонил авторизацию. Проверьте ключ API и PIN.")) from error
        if error.code == 404:
            if missing_ok:
                return None
            if path.startswith("movies/"):
                raise TVDBError(_("Фильм с этим ID не найден в TheTVDB.")) from error
            if path.startswith("people/"):
                raise TVDBError(_("Человек с этим ID не найден в TheTVDB.")) from error
            message = (
                _("Сезон с этим ID не найден в TheTVDB.")
                if path.startswith("seasons/") else _("Сериал с этим ID не найден в TheTVDB.")
            )
            raise TVDBError(message) from error
        if error.code == 429:
            raise TVDBError(_("TheTVDB ограничил частоту запросов. Повторите позже.")) from error
        raise TVDBError(_("Не удалось получить данные из TheTVDB. Повторите позже.")) from error
    except (URLError, TimeoutError, KeyError, TypeError, ValueError, AttributeError) as error:
        raise TVDBError(_("Не удалось получить данные из TheTVDB. Повторите позже.")) from error


def iter_calendar_updates(kind, since):
    token = _login()
    page = 0
    while True:
        query = urlencode({"type": kind, "since": since, "page": page})
        rows, next_page = _request(f"updates?{query}", token=token, data_type=list, with_links=True)
        yield from rows
        if not next_page:
            return
        page += 1


@sensitive_variables("token")
def get_episode(external_id, show_id, season_id, season_number, number, *, credits=None):
    token = _login()
    payload = _request(f"episodes/{external_id}/extended", token=token)
    try:
        seasons = payload.get("seasons") or []
        if (
            (payload["id"], payload["seriesId"], payload["seasonNumber"], payload["number"])
            != (external_id, show_id, season_number, number)
            or not any(season.get("id") == season_id for season in seasons)
        ):
            raise ValueError
        if credits is not None:
            credits.extend(parse_credits(payload.get("characters")))
        fields, translations = _episode_metadata(payload, token=token)
        fields["imdb_id"] = imdb_remote_id(payload)
        return fields, translations
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise TVDBError(_("Эпизод TheTVDB не соответствует привязкам сериала и сезона или их нумерации.")) from error


@sensitive_variables("token")
def _episode_metadata(payload, *, token):
    runtime = payload.get("runtime")
    if runtime is not None and (type(runtime) is not int or not 0 <= runtime <= 2147483647):
        raise ValueError
    aired = payload.get("aired")
    fields = {
        "air_date": date.fromisoformat(aired) if aired else None,
        "runtime": runtime,
        "still_path": artwork_url(payload.get("image")),
    }
    advertised = set(payload.get("nameTranslations") or []) | set(payload.get("overviewTranslations") or [])
    translations = {}
    for code, remote in LANGUAGE_CODES.items():
        if remote in advertised:
            entry = _request(f"episodes/{payload['id']}/translations/{remote}", token=token, missing_ok=True)
            if entry and entry.get("language") == remote and not entry.get("isAlias"):
                translations[code] = {"title": entry.get("name") or "", "overview": entry.get("overview") or ""}
    return fields, translations


def get_person_filmography(external_id):
    return _request(f"people/{external_id}/extended", token=_login())


@sensitive_variables("token")
def iter_filmography_titles(targets):
    token = _login()
    for work_id, section, external_id in targets:
        yield work_id, get_filmography_titles(section, external_id, token=token)


@sensitive_variables("token")
def get_filmography_titles(section, external_id, *, token):
    query = "meta=translations&short=true" if section == "series" else "meta=translations"
    payload = _request(f"{section}/{external_id}/extended?{query}", token=token, missing_ok=True)
    if payload is None:
        return {}
    if payload.get("id") != external_id:
        raise TVDBError(_("Провайдер вернул некорректные данные фильмографии."))
    embedded = payload.get("translations")
    entries = embedded.get("nameTranslations") if isinstance(embedded, dict) else None
    titles = _translations([entry for entry in entries or [] if isinstance(entry, dict)], "name")
    original_language = payload.get("originalLanguage")
    if isinstance(original_language, str) and payload.get("name"):
        titles.setdefault(original_language, payload["name"])
    available = set(payload.get("nameTranslations") or [])
    if section == "episodes":
        available.update(payload.get("overviewTranslations") or [])
    for remote in LANGUAGE_CODES.values():
        if remote in available and not titles.get(remote):
            entry = _request(f"{section}/{external_id}/translations/{remote}", token=token, missing_ok=True)
            if entry and entry.get("language") == remote and not entry.get("isAlias"):
                titles[remote] = entry.get("name")
    return {code: titles.get(remote) for code, remote in LANGUAGE_CODES.items()}


@sensitive_variables("token")
def get_company_details_and_works(external_id):
    token = _login()
    profile = _request(f"companies/{external_id}", token=token, missing_ok=True)
    if not profile or profile.get("id") != external_id or not isinstance(profile.get("name"), str) or not profile["name"].strip():
        raise TVDBError(_("Провайдер вернул некорректные данные компании."))
    results = {}
    for media_type in ("movie", "series"):
        offset = 0
        rows = []
        while offset < 5000:
            params = {"company": profile["name"], "type": media_type, "limit": 100, "offset": offset}
            page = _request(f"search?{urlencode(params)}", token=token, data_type=list)
            rows.extend(page)
            if len(page) < 100:
                break
            offset += len(page)
        results[media_type] = rows
    return profile, results

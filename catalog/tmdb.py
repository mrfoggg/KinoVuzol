import json
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.utils.translation import gettext as _
from django.views.decorators.debug import sensitive_variables

from kinovuzol.languages import TMDB_LANGUAGES

from .company_import import tmdb_companies
from .imdb_ids import normalize_imdb_id
from .landscape_images import supports_image_language
from .movie_finances import movie_amount
from .production_countries import origin_countries, provider_countries
from .provider_credentials import ProviderCredentialsError, get_provider_credentials


class TMDBSearchError(Exception):
    pass


def search_people(query, *, language):
    return _search("person", query, "1", language=language)["results"]


def search_tv_shows(query, page, *, language, year=None):
    return _search("tv", query, page, language=language, year=year)


def search_movies(query, page, *, language, year=None):
    response = _search("movie", query, page, language=language, year=year)
    response["results"] = [
        {
            **movie,
            "name": movie.get("title"),
            "original_name": movie.get("original_title"),
            "first_air_date": movie.get("release_date") or "",
        }
        for movie in response["results"]
    ]
    return response


def _search(media_type, query, page, *, language, year=None):
    if len(query) > 200:
        raise TMDBSearchError(_("Название должно содержать не более 200 символов."))
    if not (len(page) <= 3 and page.isascii() and page.isdecimal() and 1 <= int(page) <= 500):
        raise TMDBSearchError(_("Номер страницы должен быть от 1 до 500."))
    page = int(page)

    params = {
        "query": query,
        "language": TMDB_LANGUAGES[language],
        "include_adult": "false",
        "page": page,
    }
    if year is not None:
        params["first_air_date_year" if media_type == "tv" else "primary_release_year"] = year
    payload = _get_json(f"search/{media_type}", params)
    try:
        results = payload["results"]
        total_pages = payload["total_pages"]
        if not (
            isinstance(results, list)
            and isinstance(total_pages, int)
            and all(
                isinstance(show, dict)
                and type(show.get("id")) is int
                and 1 <= show["id"] <= 2147483647
                for show in results
            )
        ):
            raise ValueError
    except (ValueError, TypeError, KeyError) as error:
        raise TMDBSearchError(_("Не удалось получить результаты от TMDB. Повторите позже.")) from error

    return {
        "results": results,
        "page": page,
        "previous_page": page - 1 if page > 1 else None,
        "next_page": page + 1 if page < min(total_pages, 500) else None,
    }


def video_language_params(original_language=""):
    languages = list(TMDB_LANGUAGES)
    if original_language and re.fullmatch(r"[a-z]{2}", original_language) and original_language not in languages:
        languages.append(original_language)
    return {"include_video_language": ",".join(languages)}


def video_records(payload, external_id):
    if not isinstance(payload, dict) or payload.get("id", external_id) != external_id:
        return None
    results = payload.get("results")
    if not isinstance(results, list):
        return None

    records = {}
    for item in results:
        if not isinstance(item, dict):
            continue
        site, key = item.get("site"), item.get("key")
        if not isinstance(key, str) or not (
            (site == "YouTube" and re.fullmatch(r"[A-Za-z0-9_-]{11}", key))
            or (site == "Vimeo" and re.fullmatch(r"[0-9]{1,20}", key))
        ):
            continue
        language = item.get("iso_639_1")
        records.setdefault((site, key), {
            "site": site,
            "key": key,
            "name": item["name"][:500] if isinstance(item.get("name"), str) else "",
            "type": item["type"][:40] if isinstance(item.get("type"), str) else "",
            "language": language if isinstance(language, str) and re.fullmatch(r"[a-z]{2}", language) else "",
            "official": item.get("official") is True,
        })
    return list(records.values())


def get_media_videos(path, external_id, *, original_language=""):
    params = {"language": "en-US", **video_language_params(original_language)}
    records = video_records(_get_json(f"{path}/videos", params), external_id)
    if records is None:
        raise TMDBSearchError(_("TMDB вернул некорректные данные роликов."))
    return records


def appended_video_fields(payload, path, external_id):
    records = video_records(payload.get("videos"), external_id)
    if records is None:
        return {}
    original_language = payload.get("original_language")
    if isinstance(original_language, str) and re.fullmatch(r"[a-z]{2}", original_language) and original_language not in TMDB_LANGUAGES:
        # Язык оригинала становится известен после первого запроса деталей.
        # The original language is known after the initial details request.
        records = get_media_videos(path, external_id, original_language=original_language)
    return {"video_records": records}


def get_tv_show(external_id, *, language, credit_data=None, company_data=None, include_images=False, include_videos=False):
    params = {"language": TMDB_LANGUAGES[language], "append_to_response": "external_ids"}
    if credit_data is not None:
        params["append_to_response"] += ",aggregate_credits"
    if include_videos:
        params["append_to_response"] += ",videos"
        params.update(video_language_params())
    path = f"tv/{external_id}"
    payload = _get_json(path, params)
    if credit_data is not None:
        credit_data.extend(parse_credits(payload.get("aggregate_credits")))
    try:
        if company_data is not None:
            company_data.update(tmdb_companies(payload, _image_url))
        title = payload["name"]
        if payload["id"] != external_id or not isinstance(title, str) or not title.strip():
            raise ValueError
        first_air_date = payload.get("first_air_date")
        last_air_date = payload.get("last_air_date")
        card_fields = {
            "imdb_id": normalize_imdb_id((payload.get("external_ids") or {}).get("imdb_id")),
            "original_title": payload.get("original_name") or "",
            "original_language": payload.get("original_language") or "",
            "production_countries": provider_countries(
                payload.get("production_countries"), country_key="iso_3166_1",
            ),
            "origin_countries": origin_countries(payload.get("origin_country")),
            "first_air_date": date.fromisoformat(first_air_date) if first_air_date else None,
            "status": payload.get("status") or "",
            "last_air_date": date.fromisoformat(last_air_date) if last_air_date else None,
            "season_count": payload.get("number_of_seasons"),
            "episode_count": payload.get("number_of_episodes"),
            "vote_count": payload.get("vote_count"),
        }
        if any(
            count is not None and (type(count) is not int or not 0 <= count <= 2147483647)
            for count in (card_fields["season_count"], card_fields["episode_count"], card_fields["vote_count"])
        ):
            raise ValueError
        card_fields["vote_average"] = vote_average(payload, card_fields["vote_count"])
        if not isinstance(card_fields["status"], str) or len(card_fields["status"]) > 64:
            raise ValueError
        if include_images:
            card_fields.update(_media_image_fields(f"tv/{external_id}", payload, include_posters=True))
        if include_videos:
            card_fields.update(appended_video_fields(payload, path, external_id))
        return card_fields, _translation_fields(payload, title)
    except (InvalidOperation, KeyError, TypeError, ValueError) as error:
        raise TMDBSearchError(_("TMDB вернул неполные данные сериала.")) from error


def get_movie(external_id, *, language, credit_data=None, company_data=None, include_images=False, include_videos=False):
    params = {"language": TMDB_LANGUAGES[language]}
    if credit_data is not None:
        params["append_to_response"] = "credits"
    if include_videos:
        params["append_to_response"] = "credits,videos" if credit_data is not None else "videos"
        params.update(video_language_params())
    path = f"movie/{external_id}"
    payload = _get_json(path, params)
    if credit_data is not None:
        credit_data.extend(parse_credits(payload.get("credits")))
    try:
        if company_data is not None:
            company_data.update(tmdb_companies(payload, _image_url))
        title = payload["title"]
        if payload["id"] != external_id or not isinstance(title, str) or not title.strip():
            raise ValueError
        release_date = payload.get("release_date")
        runtime = payload.get("runtime")
        vote_count = payload.get("vote_count")
        if any(
            value is not None and (type(value) is not int or not 0 <= value <= 2147483647)
            for value in (runtime, vote_count)
        ):
            raise ValueError
        card_fields = {
            "tmdb_collection_id": movie_collection_id(payload),
            "imdb_id": normalize_imdb_id(payload.get("imdb_id")),
            "original_title": payload.get("original_title") or "",
            "original_language": payload.get("original_language") or "",
            "production_countries": provider_countries(
                payload.get("production_countries"), country_key="iso_3166_1",
            ),
            "origin_countries": origin_countries(payload.get("origin_country")),
            "release_date": date.fromisoformat(release_date) if release_date else None,
            "runtime": runtime,
            "budget": movie_amount(payload.get("budget")),
            "box_office": movie_amount(payload.get("revenue")),
            "vote_average": vote_average(payload, vote_count),
            "vote_count": vote_count,
        }
        if include_images:
            card_fields.update(_media_image_fields(f"movie/{external_id}", payload))
        if include_videos:
            card_fields.update(appended_video_fields(payload, path, external_id))
        return card_fields, _translation_fields(payload, title)
    except (InvalidOperation, KeyError, TypeError, ValueError) as error:
        raise TMDBSearchError(_("TMDB вернул неполные данные фильма.")) from error


def movie_collection_id(payload):
    collection = payload.get("belongs_to_collection")
    if collection is None:
        return None
    collection_id = collection.get("id") if isinstance(collection, dict) else None
    if type(collection_id) is not int or collection_id <= 0:
        raise TMDBSearchError(_("TMDB вернул неполные данные фильма."))
    return collection_id


def get_movie_collection_id(movie_id):
    payload = _get_json(f"movie/{movie_id}", {"language": "en-US"})
    if not isinstance(payload, dict) or payload.get("id") != movie_id:
        raise TMDBSearchError(_("TMDB вернул неполные данные фильма."))
    return movie_collection_id(payload)


def get_movie_collection(collection_id, language):
    payload = _get_json(f"collection/{collection_id}", {"language": TMDB_LANGUAGES[language]})
    if (
        not isinstance(payload, dict) or payload.get("id") != collection_id
        or not isinstance(payload.get("name"), str) or not isinstance(payload.get("parts"), list)
    ):
        raise TMDBSearchError(_("TMDB вернул некорректные данные коллекции."))
    parts = {}
    for part in payload["parts"]:
        if not isinstance(part, dict) or type(part.get("id")) is not int or part["id"] <= 0:
            raise TMDBSearchError(_("TMDB вернул некорректные данные коллекции."))
        title = next((
            part[key] for key in ("title", "name", "original_title", "original_name")
            if isinstance(part.get(key), str) and part[key].strip()
        ), "")
        release_date = part.get("release_date")
        parts[str(part["id"])] = {
            "title": title,
            "poster": _image_url(part.get("poster_path")),
            "date": release_date if isinstance(release_date, str) else "",
        }
    return {
        "name": payload["name"],
        "poster": _image_url(payload.get("poster_path")),
        "parts": parts,
    }


def get_tvdb_id(external_id):
    payload = _get_json(f"tv/{external_id}/external_ids", {})
    tvdb_id = payload.get("tvdb_id") if isinstance(payload, dict) else None
    if type(tvdb_id) is int and tvdb_id > 0:
        return tvdb_id
    return None


def vote_average(payload, vote_count):
    average = payload.get("vote_average")
    if average is not None:
        average = Decimal(str(average))
        if not average.is_finite() or not 0 <= average <= 10:
            raise ValueError
    return average if vote_count != 0 else None


def _media_image_fields(path, details, *, include_posters=False):
    # Загружаем изображения одним запросом без языкового фильтра API.
    # Fetch images in one request without an API language filter.
    images = _get_json(f"{path}/images", {})
    backdrops = images.get("backdrops") if isinstance(images, dict) else None
    logos = images.get("logos", []) if isinstance(images, dict) else []
    if not isinstance(backdrops, list) or not isinstance(logos, list):
        raise TMDBSearchError(_("TMDB вернул некорректные данные изображений."))
    fields = {
        "landscape_images": _image_records(backdrops, "backdrop", primary_path=details.get("backdrop_path")),
        "logo_images": _image_records(logos, "logo"),
    }
    if include_posters:
        posters = images.get("posters", [])
        if not isinstance(posters, list):
            raise TMDBSearchError(_("TMDB вернул некорректные данные изображений."))
        fields["poster_images"] = _image_records(posters, "poster", all_languages=True)
    return fields


def _image_records(entries, image_type, *, primary_path=None, all_languages=False):
    primary = _image_url(primary_path)
    records = {primary: {"url": primary, "type": image_type}} if primary else {}
    for entry in entries:
        if not isinstance(entry, dict) or not (url := _image_url(entry.get("file_path"))):
            continue
        if not all_languages and not supports_image_language(entry.get("iso_639_1")):
            records.pop(url, None)
            continue
        records[url] = {
            "url": url,
            "type": image_type,
            "language": entry.get("iso_639_1"),
            "width": entry.get("width"),
            "height": entry.get("height"),
            "aspect_ratio": entry.get("aspect_ratio"),
            "rating": entry.get("vote_average"),
            "vote_count": entry.get("vote_count"),
        }
    return list(records.values())


def _image_url(path):
    if isinstance(path, str) and re.fullmatch(r"/[A-Za-z0-9_-]{1,200}\.[A-Za-z0-9]{1,5}", path):
        return f"https://image.tmdb.org/t/p/original{path}"
    return ""


def _translation_fields(payload, title):
    genres = payload.get("genres") or []
    if not isinstance(genres, list) or not all(
        isinstance(genre, dict)
        and type(genre.get("id")) is int
        and isinstance(genre.get("name"), str)
        for genre in genres
    ):
        raise ValueError
    return {
        "title": title,
        "overview": payload.get("overview") or "",
        "poster_path": payload.get("poster_path") or "",
        "genres": [{"id": genre["id"], "name": genre["name"]} for genre in genres],
    }


def get_season_posters(show_id, season_number):
    payload = _get_json(f"tv/{show_id}/season/{season_number}/images", {})
    posters = payload.get("posters") if isinstance(payload, dict) else None
    if not isinstance(posters, list):
        raise TMDBSearchError(_("TMDB вернул некорректные данные изображений."))
    return _image_records(posters, "poster", all_languages=True)


def get_tv_seasons(external_id, *, language):
    payload = _get_json(f"tv/{external_id}", {"language": TMDB_LANGUAGES[language]})
    try:
        entries = payload["seasons"]
        if payload["id"] != external_id or not isinstance(entries, list):
            raise ValueError
        seasons = {}
        numbers = set()
        for entry in entries:
            season_id = entry["id"]
            number = entry["season_number"]
            count = entry.get("episode_count")
            if (
                type(season_id) is not int or season_id <= 0 or season_id in seasons
                or type(number) is not int or not 0 <= number <= 2147483647 or number in numbers
                or (count is not None and (type(count) is not int or not 0 <= count <= 2147483647))
            ):
                raise ValueError
            air_date = entry.get("air_date")
            seasons[season_id] = (
                number,
                {
                    "air_date": date.fromisoformat(air_date) if air_date else None,
                    "episode_count": count,
                    "vote_average": vote_average(entry, entry.get("vote_count")) or None,
                },
                {
                    "title": entry.get("name") or "",
                    "overview": entry.get("overview") or "",
                    "poster_path": entry.get("poster_path") or "",
                },
            )
            numbers.add(number)
        return seasons
    except (InvalidOperation, KeyError, TypeError, ValueError, AttributeError) as error:
        raise TMDBSearchError(_("TMDB вернул некорректные данные сезонов.")) from error


def get_tv_episodes(show_id, season_id, season_number, *, language, credit_data=None):
    params = {"language": TMDB_LANGUAGES[language]}
    if credit_data is not None:
        params["append_to_response"] = "aggregate_credits"
    payload = _get_json(f"tv/{show_id}/season/{season_number}", params)
    try:
        entries = payload["episodes"]
        if (
            payload["id"] != season_id or payload["season_number"] != season_number
            or not isinstance(entries, list)
        ):
            raise ValueError
        episodes = {}
        numbers = set()
        for entry in entries:
            episode_id = entry["id"]
            number = entry["episode_number"]
            runtime = entry.get("runtime")
            if (
                type(episode_id) is not int or episode_id <= 0 or episode_id in episodes
                or type(number) is not int or not 0 <= number <= 2147483647 or number in numbers
                or entry["season_number"] != season_number
                or (runtime is not None and (type(runtime) is not int or not 0 <= runtime <= 2147483647))
            ):
                raise ValueError
            air_date = entry.get("air_date")
            episodes[episode_id] = (
                number,
                {
                    "air_date": date.fromisoformat(air_date) if air_date else None,
                    "runtime": runtime,
                    "vote_average": vote_average(entry, entry.get("vote_count")) or None,
                    "still_path": entry.get("still_path") or "",
                },
                {"title": entry.get("name") or "", "overview": entry.get("overview") or ""},
            )
            if credit_data is not None and "guest_stars" in entry and "crew" in entry:
                credit_data["episodes"][episode_id] = parse_credits({"cast": [], **entry})
            numbers.add(number)
        if credit_data is not None:
            credit_data["season"] = parse_credits(payload.get("aggregate_credits"))
        return episodes
    except (AttributeError, InvalidOperation, KeyError, TypeError, ValueError) as error:
        raise TMDBSearchError(_("TMDB вернул некорректные данные эпизодов.")) from error


@sensitive_variables()
def _get_json(path, params):
    try:
        token = get_provider_credentials("TMDB_READ_ACCESS_TOKEN")["TMDB_READ_ACCESS_TOKEN"]
    except ProviderCredentialsError as error:
        raise TMDBSearchError(str(error)) from error
    if not token:
        raise TMDBSearchError(_("Укажите токен TMDB в настройках KinoVuzol."))
    request = Request(
        f"https://api.themoviedb.org/3/{path}?{urlencode(params)}",
        headers={"Accept": "application/json"},
    )
    # Не передаём токен при перенаправлении на другой адрес.
    # Do not forward the token when redirected to another address.
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urlopen(request, timeout=5) as response:
            return json.load(response)
    except HTTPError as error:
        if error.code in (401, 403):
            raise TMDBSearchError(_("TMDB отклонил токен. Проверьте API Read Access Token.")) from error
        if error.code == 429:
            raise TMDBSearchError(_("TMDB ограничил частоту запросов. Повторите поиск позже.")) from error
        raise TMDBSearchError(_("TMDB не смог выполнить запрос. Повторите позже.")) from error
    except (URLError, TimeoutError, ValueError) as error:
        raise TMDBSearchError(_("Не удалось получить результаты от TMDB. Повторите позже.")) from error


def iter_changed_ids(kind, start, end):
    page = 1
    while True:
        data = _get_json(f"{kind}/changes", {"start_date": start, "end_date": end, "page": page})
        try:
            results, total = data["results"], data["total_pages"]
            if not isinstance(results, list) or type(total) is not int or total < 0:
                raise ValueError
            ids = [str(row["id"]) for row in results]
        except (KeyError, TypeError, ValueError) as error:
            raise TMDBSearchError(_("TMDB вернул некорректные данные.")) from error
        yield from ids
        if page >= total:
            return
        page += 1


def fetch_credits(path, *, remote_language):
    return parse_credits(_get_json(path, {"language": remote_language}))


def parse_credits(payload):
    try:
        rows = []
        cast = payload["cast"] + payload.get("guest_stars", [])
        for section, entries in (("cast", cast), ("crew", payload["crew"])):
            if not isinstance(entries, list):
                raise ValueError
            for index, entry in enumerate(entries):
                if type(entry["id"]) is not int or entry["id"] <= 0 or not entry["name"]:
                    raise ValueError
                profile = entry.get("profile_path") or ""
                photo = f"https://image.tmdb.org/t/p/w185{profile}" if profile.startswith("/") else ""
                order = entry.get("order", index)
                if type(order) is not int or not 0 <= order <= 2147483647:
                    order = index
                if section == "cast":
                    roles = entry.get("roles") or [entry]
                    for role in roles:
                        rows.append((str(entry["id"]), entry["name"][:255], photo, (role.get("character") or "")[:500], "", "", order))
                else:
                    for job in entry.get("jobs") or [entry]:
                        if job.get("job"):
                            rows.append((str(entry["id"]), entry["name"][:255], photo, "", job["job"][:500], (entry.get("department") or "")[:255], order))
        return rows
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise TMDBSearchError(_("TMDB вернул некорректные данные титров.")) from error


def episode_still_paths(images, episode_id):
    stills = images.get("stills") if isinstance(images, dict) and images.get("id", episode_id) == episode_id else None
    if not isinstance(stills, list):
        raise TMDBSearchError(_("TMDB вернул некорректные данные эпизодов."))

    paths = {}
    for still in stills:
        path = still.get("file_path") if isinstance(still, dict) else None
        if not isinstance(path, str) or not re.fullmatch(r"/[a-zA-Z0-9_-]+\.[a-zA-Z0-9]+", path):
            raise TMDBSearchError(_("TMDB вернул некорректные данные эпизодов."))
        paths[path] = None
    return list(paths)


def get_episode_images(show_id, season_number, number, *, episode_id):
    images = _get_json(f"tv/{show_id}/season/{season_number}/episode/{number}/images", {})
    if not isinstance(images, dict) or images.get("id") != episode_id:
        raise TMDBSearchError(_("TMDB вернул некорректные данные эпизодов."))
    return episode_still_paths(images, episode_id)


def get_episode(
    show_id, season_number, number, *, language, include_images=False, include_videos=False, original_language="",
):
    params = {"language": TMDB_LANGUAGES[language], "append_to_response": "external_ids"}
    if include_images:
        params["append_to_response"] += ",images"
        params["include_image_language"] = ",".join([*TMDB_LANGUAGES, "null"])
    if include_videos:
        params["append_to_response"] += ",videos"
        params.update(video_language_params(original_language))
    payload = _get_json(f"tv/{show_id}/season/{season_number}/episode/{number}", params)
    try:
        external_id = payload["id"]
        runtime = payload.get("runtime")
        if (
            type(external_id) is not int or external_id <= 0
            or (payload["season_number"], payload["episode_number"]) != (season_number, number)
            or (runtime is not None and (type(runtime) is not int or not 0 <= runtime <= 2147483647))
        ):
            raise ValueError
        aired = payload.get("air_date")
        fields = {
            "imdb_id": normalize_imdb_id((payload.get("external_ids") or {}).get("imdb_id")),
            "air_date": date.fromisoformat(aired) if aired else None,
            "runtime": runtime,
            "vote_average": vote_average(payload, payload.get("vote_count")) or None,
            "still_path": payload.get("still_path") or "",
        }
        if include_images:
            try:
                fields["gallery_still_paths"] = episode_still_paths(payload.get("images"), external_id)
            except TMDBSearchError:
                # Метаданные можно сохранить, даже если подзапрос галереи не удался.
                # Metadata can still be saved if the gallery subrequest failed.
                pass
        if include_videos and (records := video_records(payload.get("videos"), external_id)) is not None:
            fields["video_records"] = records
        return external_id, fields, {"title": payload.get("name") or "", "overview": payload.get("overview") or ""}
    except (InvalidOperation, KeyError, TypeError, ValueError) as error:
        raise TMDBSearchError(_("TMDB вернул некорректные данные эпизодов.")) from error



def get_person_imdb_id(external_id):
    payload = _get_json(f"person/{external_id}/external_ids", {})
    if not isinstance(payload, dict) or payload.get("id") != external_id:
        raise TMDBSearchError(_("Не удалось загрузить IMDb ID человека."))
    return normalize_imdb_id(payload.get("imdb_id"), person=True)


def get_person_details(external_id, language):
    payload = _get_json(f"person/{external_id}", {"language": TMDB_LANGUAGES[language]})
    if not isinstance(payload, dict) or payload.get("id") != external_id:
        raise TMDBSearchError(_("TMDB вернул некорректные данные человека."))
    return payload


def get_person_biography(external_id, language):
    payload = get_person_details(external_id, language)
    value = payload.get("biography")
    return value.strip() if isinstance(value, str) else ""


def get_person_filmography(external_id, *, language="en"):
    return _get_json(f"person/{external_id}/combined_credits", {"language": TMDB_LANGUAGES[language]})


def get_recommendations(media_type, external_id, *, language):
    payload = _get_json(
        f"{media_type}/{external_id}/recommendations",
        {"language": TMDB_LANGUAGES[language], "page": 1},
    )
    rows = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise TMDBSearchError(_("Не удалось получить результаты от TMDB. Повторите позже."))
    return rows


def get_company_details(namespace, external_id):
    return _get_json(f"{namespace}/{external_id}", {})


def discover_company_works(namespace, external_id, media_type, language):
    filter_name = "with_companies" if namespace == "company" else "with_networks"
    params = {filter_name: external_id, "language": TMDB_LANGUAGES[language], "include_adult": "false"}
    for page in range(1, 501):
        payload = _get_json(f"discover/{media_type}", {**params, "page": page})
        if not isinstance(payload, dict):
            raise TMDBSearchError(_("Провайдер вернул некорректные данные компании."))
        rows, total = payload.get("results"), payload.get("total_pages")
        if not isinstance(rows, list) or type(total) is not int or total < 0:
            raise TMDBSearchError(_("Провайдер вернул некорректные данные компании."))
        yield from rows
        if page >= total:
            break

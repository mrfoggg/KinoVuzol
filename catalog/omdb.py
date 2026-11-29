import json
import re
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.debug import sensitive_variables

from .imdb_ids import normalize_imdb_id
from .models import MetacriticRating
from .provider_credentials import get_provider_credentials


class OMDbError(Exception):
    pass


class OMDbAccessError(OMDbError):
    pass


@sensitive_variables()
def refresh_omdb_ratings(imdb_id):
    if not normalize_imdb_id(imdb_id):
        raise OMDbError(_("Введите корректный IMDb ID."))
    key = get_provider_credentials("OMDB_API_KEY")["OMDB_API_KEY"]
    if not key:
        raise OMDbAccessError(_("Сначала сохраните API-ключ OMDb."))
    try:
        url = "https://www.omdbapi.com/?" + urlencode({"i": imdb_id, "apikey": key})
        with urlopen(url, timeout=10) as response:
            data = json.load(response)
    except HTTPError as error:
        if error.code in {401, 403, 429}:
            raise OMDbAccessError(_("OMDb отклонил запрос. Проверьте ключ API и дневной лимит.")) from None
        raise OMDbError(_("Не удалось получить данные от OMDb.")) from None
    except (OSError, ValueError):
        # Исключения сетевой библиотеки могут содержать URL с ключом.
        raise OMDbError(_("Не удалось получить данные от OMDb.")) from None
    if isinstance(data, dict) and data.get("Response") == "False":
        error_message = str(data.get("Error", "")).casefold()
        if "limit" in error_message or "api key" in error_message:
            raise OMDbAccessError(_("OMDb отклонил запрос. Проверьте ключ API и дневной лимит."))
    if not isinstance(data, dict) or data.get("Response") != "True" or data.get("imdbID") != imdb_id:
        raise OMDbError(_("Не удалось получить данные от OMDb."))
    value = data.get("Metascore")
    if value in (None, "", "N/A"):
        score = None
    elif isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 3 and int(value) <= 100:
        score = int(value)
    else:
        raise OMDbError(_("Не удалось получить данные от OMDb."))
    ratings = data.get("Ratings")
    tomatoes = None
    if isinstance(ratings, list):
        for rating in ratings:
            if not isinstance(rating, dict) or rating.get("Source") != "Rotten Tomatoes":
                continue
            value = rating.get("Value")
            if isinstance(value, str) and re.fullmatch(r"(?:100|[0-9]{1,2})%", value):
                tomatoes = int(value[:-1])
                break

    MetacriticRating.objects.update_or_create(
        imdb_id=imdb_id, defaults={
            "score": score, "rotten_tomatoes_score": tomatoes, "checked_at": timezone.now(),
        },
    )
    return score, tomatoes

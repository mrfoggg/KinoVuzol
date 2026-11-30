from babel import Locale
from babel.core import get_global


def normalize_country(value):
    if not isinstance(value, str):
        return None
    code = value.strip().upper()
    aliases = get_global("territory_aliases").get(code, ())
    # Не превращаем исторический код в одну из нескольких современных стран.
    # Do not turn a historical code into one of several modern countries.
    if len(aliases) == 1:
        code = aliases[0]
    if len(code) == 2 and code in Locale("en").territories and code != "ZZ":
        return code
    return None


def provider_countries(production, *, country_key, origin):
    codes = [
        entry.get(country_key) for entry in production if isinstance(entry, dict)
    ] if isinstance(production, list) else []
    countries = list(dict.fromkeys(filter(None, map(normalize_country, codes))))
    if countries:
        return countries
    if not isinstance(origin, list):
        origin = [origin]
    return list(dict.fromkeys(filter(None, map(normalize_country, origin))))


def country_names(codes, language):
    language = language.lower().split("-", 1)[0]
    labels = Locale(language if language in {"ru", "uk", "en"} else "en").territories
    return {code: labels.get(code) or code for code in codes}

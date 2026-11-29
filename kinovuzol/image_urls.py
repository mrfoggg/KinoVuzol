from urllib.parse import urlsplit

from catalog.tvdb import artwork_url


def preview_image(url, thumbnail_url="", *, tmdb_size):
    tmdb_original = "https://image.tmdb.org/t/p/original/"
    if isinstance(url, str) and url.startswith(tmdb_original):
        thumbnail = url
        if not urlsplit(url).path.lower().endswith(".svg"):
            thumbnail = url.replace(tmdb_original, f"https://image.tmdb.org/t/p/{tmdb_size}/", 1)
        return {"url": url, "thumbnail": thumbnail}
    if original := artwork_url(url):
        return {"url": original, "thumbnail": artwork_url(thumbnail_url) or original}
    return None


def company_logo_image(cards):
    return next((image for card in cards if (image := preview_image(card.logo_url, tmdb_size="w185"))), None)

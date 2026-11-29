import re

from django.utils.html import format_html
from django.utils.translation import gettext


def normalize_imdb_id(value, *, person=False):
    prefix = "nm" if person else "tt"
    if isinstance(value, str) and re.fullmatch(rf"{prefix}[0-9]{{7,18}}", value):
        return value
    return ""


def imdb_link(card, *, person=False):
    imdb_id = normalize_imdb_id(card.imdb_id, person=person)
    if imdb_id:
        section = "name" if person else "title"
        return format_html(
            '<a href="https://www.imdb.com/{}/{}/" target="_blank" rel="noopener">{}</a>',
            section, imdb_id, imdb_id,
        )


def check_imdb_link(media, provider, imdb_id, error_type):
    # Сравниваем заполненные ID только при новой привязке. Обновление сохраняет данные для проверки.
    if not imdb_id:
        return
    imdb_card = getattr(media.item, "imdb_card", None)
    if (imdb_card and imdb_card.imdb_id != imdb_id) or media.provider_cards.exclude(provider=provider).exclude(
        imdb_id__in=("", imdb_id),
    ).exists():
        raise error_type(gettext("У карточек разные IMDb ID. Проверьте привязку."))

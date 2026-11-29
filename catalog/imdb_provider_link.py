from django.db import IntegrityError, transaction
from django.utils.translation import gettext as _

from . import tmdb, tvdb
from .company_import import save_company_credits
from .episode_import import refresh_episode
from .imdb_ids import check_imdb_link, normalize_imdb_id
from .models import Episode, MetadataProvider, Movie
from .provider_relink import RelinkError, fetch_card


class IMDbMatchUnavailable(RelinkError):
    pass


def linked_imdb_id(media, *, include_jellyfin=False):
    card = getattr(media.item, "imdb_card", None)
    if card:
        return normalize_imdb_id(card.imdb_id)
    ids = {normalize_imdb_id(source.imdb_id) for source in media.provider_cards.all()} - {""}
    if include_jellyfin:
        ids.update(normalize_imdb_id(card.provider_ids.get("imdb")) for card in media.item.jellyfin_cards.all())
        ids.discard("")
    return next(iter(ids)) if len(ids) == 1 else ""


def find_provider_id(media, provider, imdb_id):
    if provider == MetadataProvider.TMDB:
        key = "movie_results" if isinstance(media, Movie) else "tv_episode_results" if isinstance(media, Episode) else "tv_results"
        payload = tmdb._get_json(f"find/{imdb_id}", {"external_source": "imdb_id"})
        entries = payload.get(key) if isinstance(payload, dict) else None
    else:
        key = "movie" if isinstance(media, Movie) else "episode" if isinstance(media, Episode) else "series"
        rows = tvdb._request(f"search/remoteid/{imdb_id}", token=tvdb._login(), data_type=list, missing_ok=True)
        entries = [row.get(key) for row in rows or [] if isinstance(row, dict)]
    ids = {
        row["id"] for row in (entries if isinstance(entries, list) else []) if isinstance(row, dict)
        and type(row.get("id")) is int and row["id"] > 0
    }
    if len(ids) != 1:
        raise IMDbMatchUnavailable(_("Провайдер не вернул единственное совпадение по IMDb ID."))
    return ids.pop()


def link_provider_by_imdb(media, provider, *, language, include_jellyfin=False):
    imdb_id = linked_imdb_id(media, include_jellyfin=include_jellyfin)
    if not imdb_id or media.provider_cards.filter(provider=provider).exists():
        raise RelinkError(_("Привязка изменилась. Откройте поиск снова."))

    external_id = find_provider_id(media, provider, imdb_id)
    if isinstance(media, Episode):
        refresh_episode(media, provider, external_id, expected_imdb_id=imdb_id)
        return

    attach_provider_card(media, provider, external_id, language, expected_imdb_id=imdb_id,
                         include_jellyfin=include_jellyfin)


def attach_provider_card(media, provider, external_id, language, *, expected_imdb_id="", include_jellyfin=False, jellyfin_imdb_id=""):
    fields, translations, companies = fetch_card(media, provider, external_id, language)
    fields = {**fields, "metadata_loaded": not isinstance(media, Movie)}
    if (expected_imdb_id and fields.get("imdb_id") != expected_imdb_id) or (
        jellyfin_imdb_id and fields.get("imdb_id") not in (None, "", jellyfin_imdb_id)
    ):
        raise RelinkError(_("У карточек разные IMDb ID. Проверьте привязку."))
    try:
        with transaction.atomic():
            media = type(media).objects.select_for_update().get(pk=media.pk)
            if media.provider_cards.filter(provider=provider).exists() or (
                expected_imdb_id and linked_imdb_id(media, include_jellyfin=include_jellyfin) != expected_imdb_id
            ):
                raise RelinkError(_("Привязка изменилась. Откройте поиск снова."))
            check_imdb_link(media, provider, fields.get("imdb_id"), RelinkError)
            # Уникальный внешний ID защищает от привязки к двум объектам одновременно.
            card = media.provider_cards.create(provider=provider, external_id=str(external_id), **fields)
            for code, values in translations.items():
                card.translations.create(language=code, **values)
            save_company_credits(card, companies)
    except IntegrityError as error:
        raise RelinkError(_("Привязки изменились или выбранный ID уже используется.")) from error

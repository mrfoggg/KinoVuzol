from django.db import IntegrityError, transaction
from django.utils.translation import gettext as _

from . import tmdb, tvdb
from .company_import import save_company_credits
from .media_import import _fetch_with_companies
from .models import CastCredit, CompanyCredit, EpisodeProviderMetadata, MetadataProvider, ProviderCardHistory, Season, SeasonProviderMetadata, TVShow


class RelinkError(Exception):
    pass


def fetch_card(media, provider, external_id, language):
    is_show = isinstance(media, TVShow)
    if provider == MetadataProvider.TVDB:
        fetch = tvdb.get_series if is_show else tvdb.get_movie
        companies = {}
        fields, translations = fetch(external_id, company_data=companies)
        return fields, translations, companies
    fetch = tmdb.get_tv_show if is_show else tmdb.get_movie
    updates, companies = _fetch_with_companies(fetch, external_id)
    return updates[language][0], {code: entry[1] for code, entry in updates.items()}, companies


def _fields(obj, excluded):
    return {
        field.attname: getattr(obj, field.attname)
        for field in obj._meta.concrete_fields
        if not field.primary_key and field.name not in excluded
    }


def _snapshot(card, owner):
    return {
        "fields": _fields(card, {owner, "provider"}),
        # Роли сохраняются на каждом уровне вместе с карточкой провайдера.
        # Archive credits alongside the provider card at each level.
        "cast": [
            _fields(credit, {"movie_card", "show_card", "season_card", "episode_card"})
            for credit in card.cast_credits.all()
        ],
        "translations": {
            row.language: _fields(row, {"card", "language"}) for row in card.translations.all()
        },
    }


def _restore(manager, snapshot, **related):
    fields = snapshot["fields"].copy()
    fields.setdefault("metadata_loaded", bool(snapshot["translations"]))
    # Старые архивы хранят адреса без метаданных.
    # Older archives store URLs without metadata.
    if "landscape_url" in fields or "landscape_urls" in fields:
        url = fields.pop("landscape_url", "")
        urls = fields.pop("landscape_urls", [url] if url else [])
        provider = related.get("provider", fields.get("provider"))
        image_type = "backdrop" if provider == MetadataProvider.TMDB else "background"
        fields.setdefault("landscape_images", [{"url": url, "type": image_type} for url in urls])
    card = manager.create(**related, **fields)
    for language, fields in snapshot["translations"].items():
        card.translations.create(language=language, **fields)
    return card


def replace_card(media, provider, expected_card_id, external_id, *, fetched=None, archive_id=None):
    try:
        with transaction.atomic():
            return _replace_card(media, provider, expected_card_id, external_id, fetched, archive_id)
    except IntegrityError as error:
        raise RelinkError(_("Привязки изменились или выбранный ID уже используется.")) from error


def _replace_card(media, provider, expected_card_id, external_id, fetched, archive_id):
    media = type(media).objects.select_for_update().get(pk=media.pk)
    current = media.provider_cards.select_for_update().filter(provider=provider).first()
    if current is None or current.pk != expected_card_id or current.external_id == external_id:
        raise RelinkError(_("Привязка изменилась. Откройте поиск снова."))
    if media.provider_cards.model.objects.filter(provider=provider, external_id=external_id).exists():
        raise RelinkError(_("Привязки изменились или выбранный ID уже используется."))

    owner = "movie"
    related = {}
    if isinstance(media, TVShow):
        owner = "show"
        # Блокируем сезоны, чтобы параллельная загрузка эпизодов не изменила снимок.
        # Lock seasons so a concurrent episode import cannot change the snapshot.
        list(Season.objects.select_for_update().filter(show=media).order_by("pk"))
        related = {
            "season": SeasonProviderMetadata.objects.filter(season__show=media, provider=provider),
            "episode": EpisodeProviderMetadata.objects.filter(episode__season__show=media, provider=provider),
        }

    previous = _snapshot(current, owner)
    previous["companies"] = list(current.company_credits.values("company_card_id", "role", "source_type"))
    for relation, cards in related.items():
        previous[relation] = [_snapshot(card, None) for card in cards.select_for_update(of=("self",)).order_by("pk").prefetch_related("translations")]
        cards.delete()
    ProviderCardHistory.objects.create(
        item_id=media.pk, provider=provider, external_id=current.external_id, snapshot=previous,
    )
    current.delete()

    if archive_id is not None:
        archive = ProviderCardHistory.objects.filter(
            pk=archive_id, item_id=media.pk, provider=provider, external_id=external_id,
        ).first()
        if archive is None:
            raise RelinkError(_("Привязка изменилась. Откройте поиск снова."))
        snapshot = archive.snapshot
        for relation, cards in related.items():
            for entry in snapshot.get(relation, []):
                # Восстанавливаем метаданные только в исходный сезон или эпизод этого сериала.
                # Restore metadata only to the original season or episode of this series.
                key = f"{relation}_id"
                field = cards.model._meta.get_field(relation)
                parents = field.related_model.objects
                parent = parents.filter(pk=entry["fields"][key])
                parent = parent.filter(show=media) if relation == "season" else parent.filter(season__show=media)
                if not parent.exists():
                    raise RelinkError(_("Исходный сезон или эпизод больше недоступен."))
                restored = _restore(cards.model.objects, entry)
                _restore_credits(restored, relation, entry)
        archive.delete()
    else:
        fields, translations, *company_data = fetched
        snapshot = {"fields": {"external_id": external_id, **fields, "metadata_loaded": owner != "movie"}, "translations": translations}
    card = _restore(media.provider_cards, snapshot, provider=provider)
    _restore_credits(card, owner, snapshot)
    if archive_id is None and company_data:
        save_company_credits(card, company_data[0])
    CompanyCredit.objects.bulk_create([
        CompanyCredit(**{f"{owner}_card": card}, **fields)
        for fields in snapshot.get("companies", [])
    ])


def _restore_credits(card, owner, snapshot):
    CastCredit.objects.bulk_create([
        CastCredit(**{f"{owner}_card": card}, **fields) for fields in snapshot.get("cast", [])
    ])

from django.db import IntegrityError, transaction
from django.utils.translation import gettext as _

from .company_import import save_company_credits
from .credit_import import save_provider_credits
from .imdb_catalog import fill_local_imdb_card
from .imdb_ids import check_imdb_link
from .landscape_images import keep_image_preferences
from .models import MediaItem, MediaKind, MetadataProvider, Movie, MovieProviderMetadata, TVShow, TVShowProviderMetadata
from .tmdb import get_tvdb_id
from .tvdb import TVDBError, get_movie, get_series


def import_tvdb_series(show, external_id=None, *, include_credits=False):
    existing = show.provider_cards.filter(provider=MetadataProvider.TVDB).first()
    if external_id is None:
        if existing:
            external_id = int(existing.external_id)
        else:
            tmdb = show.provider_cards.filter(provider=MetadataProvider.TMDB).first()
            external_id = get_tvdb_id(int(tmdb.external_id)) if tmdb else None
    if external_id is None:
        raise TVDBError(_("Не удалось определить TheTVDB ID. Введите его вручную."))

    credits = [] if include_credits else None
    companies = {}
    fields, translations = get_series(external_id, credit_data=credits, company_data=companies)
    return _save_tvdb_series(show, external_id, fields, translations, credits=credits, companies=companies)


def _save_tvdb_series(show, external_id, fields, translations, *, companies, credits=None):
    fields = {**fields, "metadata_loaded": True}
    try:
        with transaction.atomic():
            # Блокируем сериал на время привязки, чтобы два импорта не заменили ID друг друга.
            # Lock the series while linking so concurrent imports cannot replace each other's IDs.
            show = TVShow.objects.select_for_update().get(pk=show.pk)
            if not show.provider_cards.filter(provider=MetadataProvider.TVDB).exists():
                check_imdb_link(show, MetadataProvider.TVDB, fields.get("imdb_id"), TVDBError)
            card, _created = TVShowProviderMetadata.objects.select_for_update().get_or_create(
                show=show,
                provider=MetadataProvider.TVDB,
                defaults={"external_id": str(external_id), **fields},
            )
            if card.external_id != str(external_id):
                raise TVDBError(_("У сериала уже есть карточка с другим TheTVDB ID."))
            fields = keep_image_preferences(card, fields)
            for field, value in fields.items():
                setattr(card, field, value)
            if not _created:
                card.save(update_fields=fields)
            for language, translation_fields in translations.items():
                card.translations.update_or_create(language=language, defaults=translation_fields)
            save_company_credits(card, companies)
            if credits is not None:
                save_provider_credits(card, credits)
    except IntegrityError as error:
        if TVShowProviderMetadata.objects.filter(
            provider=MetadataProvider.TVDB, external_id=str(external_id)
        ).exclude(show_id=show.pk).exists():
            raise TVDBError(_("Этот TheTVDB ID уже привязан к другому сериалу.")) from error
        raise


def create_tvdb_series(external_id):
    cards = TVShowProviderMetadata.objects.filter(
        provider=MetadataProvider.TVDB, external_id=str(external_id)
    )
    existing = cards.select_related("show").first()
    if existing:
        return existing.show, False

    companies = {}
    fields, translations = get_series(external_id, company_data=companies)
    try:
        with transaction.atomic():
            show = TVShow.objects.create(item=MediaItem.objects.create(kind=MediaKind.TV_SHOW))
            _save_tvdb_series(show, external_id, fields, translations, companies=companies)
            fill_local_imdb_card(show, fields.get("imdb_id"))
    except (IntegrityError, TVDBError):
        # Если другой запрос уже создал привязку, возвращаем его сериал.
        # If another request already linked this ID, return its series.
        existing = cards.select_related("show").first()
        if existing is None:
            raise
        return existing.show, False
    return show, True


def import_tvdb_movie(external_id, *, movie=None, include_credits=False, report=None):
    cards = MovieProviderMetadata.objects.filter(provider=MetadataProvider.TVDB, external_id=str(external_id))
    existing = cards.select_related("movie").first()
    if existing and movie is None:
        return existing.movie, False
    credits = {} if include_credits else None
    companies = {}
    fields, translations = get_movie(external_id, credit_data=credits, company_data=companies)
    if credits is not None and "rows" in credits:
        fields = {**fields, "metadata_loaded": True}
    try:
        with transaction.atomic():
            created = movie is None
            if created:
                movie = Movie.objects.create(item=MediaItem.objects.create(kind=MediaKind.MOVIE))
            else:
                movie = Movie.objects.select_for_update().get(pk=movie.pk)
            if not movie.provider_cards.filter(provider=MetadataProvider.TVDB).exists():
                check_imdb_link(movie, MetadataProvider.TVDB, fields.get("imdb_id"), TVDBError)
            card, _created = MovieProviderMetadata.objects.select_for_update().get_or_create(
                movie=movie, provider=MetadataProvider.TVDB,
                defaults={"external_id": str(external_id), **fields},
            )
            if card.external_id != str(external_id):
                raise TVDBError(_("У фильма уже есть карточка с другим TheTVDB ID."))
            fields = keep_image_preferences(card, fields)
            for field, value in fields.items():
                setattr(card, field, value)
            card.save(update_fields=fields)
            for language, translation in translations.items():
                card.translations.update_or_create(language=language, defaults=translation)
            save_company_credits(card, companies)
            if created:
                fill_local_imdb_card(movie, card.imdb_id)
            if credits is not None and "rows" in credits:
                save_provider_credits(card, credits["rows"])
    except IntegrityError as error:
        existing = cards.select_related("movie").first()
        if existing is None:
            raise
        if created:
            return existing.movie, False
        raise TVDBError(_("Этот TheTVDB ID уже привязан к другому фильму.")) from error
    if report is not None and credits is not None and "rows" not in credits:
        report["warnings"] = 1
    return movie, created

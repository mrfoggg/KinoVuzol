from collections import defaultdict

from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext as _

from kinovuzol.languages import TMDB_LANGUAGES

from .models import (
    CastCredit, Episode, EpisodeProviderMetadata, MetadataProvider, Movie, Person,
    PersonProviderMetadata, Season, SeasonProviderMetadata, TVShowProviderMetadata,
)
from . import tvdb
from .tmdb import TMDBSearchError, fetch_credits


def tmdb_credit_path(media, card):
    if isinstance(media, Movie):
        return f"movie/{card.external_id}/credits"
    show = media.season.show if isinstance(media, Episode) else media.show if isinstance(media, Season) else media
    show_card = show.provider_cards.filter(provider=MetadataProvider.TMDB).first()
    if show_card is None:
        raise TMDBSearchError(_("Сначала привяжите сериал к TMDB."))
    path = f"tv/{show_card.external_id}"
    if isinstance(media, Episode):
        return f"{path}/season/{media.season.number}/episode/{media.number}/credits"
    if isinstance(media, Season):
        path += f"/season/{media.number}"
    return f"{path}/aggregate_credits"


def import_tmdb_credits(media, card):
    path = tmdb_credit_path(media, card)
    # Один язык запроса помогает сопоставлять названия ролей между уровнями.
    # Use one request language to match role names across levels.
    rows = fetch_credits(path, remote_language=TMDB_LANGUAGES["en"])
    save_provider_credits(card, rows)


def import_tvdb_credits(media, card):
    section = "movies" if isinstance(media, Movie) else "episodes" if isinstance(media, Episode) else "series"
    rows = tvdb.fetch_credits(section, int(card.external_id))
    save_provider_credits(card, rows)


def series_id_for_card(card):
    if isinstance(card, TVShowProviderMetadata):
        return card.show_id
    if isinstance(card, SeasonProviderMetadata):
        return card.season.show_id
    if isinstance(card, EpisodeProviderMetadata):
        return card.episode.season.show_id
    return None


def matching_person(series_id, provider, name):
    # Сверяем исходное имя в карточке провайдера, даже если имя человека отредактировали.
    # Compare the name on the provider card even if the local person's name was edited.
    same_series = (
        Q(cast_credits__show_card__show_id=series_id)
        | Q(cast_credits__season_card__season__show_id=series_id)
        | Q(cast_credits__episode_card__episode__season__show_id=series_id)
    )
    candidates = list(PersonProviderMetadata.objects.filter(same_series, name=name)
                      .exclude(provider=provider).order_by("person_id")
                      .values_list("person_id", flat=True).distinct()[:2])
    if len(candidates) != 1:
        return None
    person = Person.objects.select_for_update().filter(pk=candidates[0]).first()
    if person is not None and not person.provider_cards.filter(provider=provider).exists():
        return person
    return None


def save_provider_credits(card, rows, *, partial=False):
    with transaction.atomic():
        # Проверяем привязку после запроса. Перепривязка создаёт карточку с новым ID в нашей базе.
        # Check the link after the request. Relinking creates a new card with a different local ID.
        current = type(card).objects.select_for_update().filter(pk=card.pk, external_id=card.external_id).first()
        if current is None:
            error_class = tvdb.TVDBError if card.provider == MetadataProvider.TVDB else TMDBSearchError
            raise error_class(_("Привязка изменилась. Откройте поиск снова."))
        series_id = series_id_for_card(current)
        people_by_name = defaultdict(set)
        for external_id, name, *_ in rows:
            people_by_name[name].add(external_id)
        credits = {}
        for external_id, name, photo, character, job, department, order in sorted(rows, key=lambda row: row[0]):
            person_card = PersonProviderMetadata.objects.filter(provider=card.provider, external_id=external_id).first()
            if person_card is None:
                # При параллельном импорте уникальность внешнего ID оставляет одну карточку.
                # The unique external ID prevents concurrent imports from creating duplicate provider cards.
                matched = None
                if series_id is not None and name and len(people_by_name[name]) == 1:
                    matched = matching_person(series_id, card.provider, name)
                person = matched or Person.objects.create(name=name)
                person_card, created = PersonProviderMetadata.objects.get_or_create(
                    provider=card.provider, external_id=external_id,
                    defaults={"person": person, "name": name, "photo_url": photo},
                )
                if not created and matched is None:
                    person.delete()
            key = (person_card.pk, character, job, department)
            credits.setdefault(key, CastCredit(
                person_card=person_card, character=character, job=job, department=department, order=order,
            ))
        if not partial:
            current.cast_credits.all().delete()
        for credit in credits.values():
            setattr(credit, current.cast_credits.field.name, current)
        # В ответе сезона есть гости и команда эпизода. Уже загруженный полный состав сохраняем.
        # The season response includes episode guest stars and crew. Keep any full cast already loaded.
        CastCredit.objects.bulk_create(
            credits.values(), update_conflicts=partial, update_fields=["order"] if partial else None,
            unique_fields=[current.cast_credits.field.name, "person_card", "character", "job", "department"]
            if partial else None,
        )


def credit_summary(media):
    if isinstance(media, Movie):
        related = Q(movie_card__movie=media)
    elif isinstance(media, Episode):
        related = Q(episode_card__episode=media)
    elif isinstance(media, Season):
        related = Q(season_card__season=media) | Q(episode_card__episode__season=media)
    else:
        related = Q(show_card__show=media) | Q(episode_card__episode__season__show=media)
    rows = {}
    credits = CastCredit.objects.filter(related).select_related(
        "person_card__person", "episode_card",
    ).prefetch_related("person_card__person__provider_cards")
    for credit in credits:
        person = credit.person_card.person
        key = (person.pk, credit.character, credit.job, credit.department)
        row = rows.setdefault(key, {
            "person": person, "role": credit.character or credit.job, "department": credit.department,
            "role_type": "crew" if credit.job else "cast",
            "episodes": set(), "direct": False, "providers": set(),
        })
        row["providers"].add(credit.person_card.provider)
        if credit.episode_card_id and not isinstance(media, Episode):
            row["episodes"].add(credit.episode_card.episode_id)
        else:
            row["direct"] = True
    for row in rows.values():
        row["providers"] = [
            provider.label for provider in MetadataProvider if provider in row["providers"]
        ]
    return rows.values()

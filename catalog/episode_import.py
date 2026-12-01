from django.db import IntegrityError, transaction
from django.utils.translation import gettext as _

from kinovuzol.languages import TMDB_LANGUAGES

from .credit_import import save_provider_credits
from .imdb_ids import check_imdb_link
from .models import Episode, EpisodeProviderMetadata, MediaItem, MediaKind, Season, SeasonProviderMetadata, TVShowProviderMetadata
from . import tvdb
from .tmdb import TMDBSearchError, get_episode_images, get_media_videos, get_tv_episodes


def import_tmdb_episodes(season_card, show_card, *, language, include_credits=False):
    season_number = season_card.season.number
    credit_data = {"episodes": {}}
    snapshots = {
        code: get_tv_episodes(
            int(show_card.external_id), int(season_card.external_id), season_number, language=code,
            **({"credit_data": credit_data} if include_credits and code == "en" else {})
        )
        for code in TMDB_LANGUAGES
    }
    primary = snapshots[language]
    expected = {external_id: entry[0] for external_id, entry in primary.items()}
    if any(
        {external_id: entry[0] for external_id, entry in snapshot.items()} != expected
        for snapshot in snapshots.values()
    ):
        raise TMDBSearchError(_("Номера эпизодов в ответах TMDB для разных языков не совпали."))

    episodes = {
        external_id: (number, fields, {code: snapshot[external_id][2] for code, snapshot in snapshots.items()})
        for external_id, (number, fields, _translation) in primary.items()
    }
    save_episodes(season_card, show_card, season_number, episodes, TMDBSearchError, credit_data=credit_data)


def import_tvdb_episodes(season_card, show_card, *, include_credits=False):
    season_number = season_card.season.number
    credit_data = {"episodes": {}} if include_credits else None
    episodes = tvdb.get_aired_season_episodes(
        int(show_card.external_id), int(season_card.external_id), season_number,
        episode_credits=credit_data["episodes"] if credit_data is not None else None,
    )
    save_episodes(season_card, show_card, season_number, episodes, tvdb.TVDBError, credit_data=credit_data)


def save_episodes(season_card, show_card, season_number, episodes, provider_error, *, credit_data=None):
    conflict = _("Привязка эпизода изменилась или выбранный ID уже используется.")
    try:
        with transaction.atomic():
            # Блокируем сезон, чтобы два параллельных импорта не создали эпизоды с разными UUID.
            # Lock the season so concurrent imports cannot create episodes with different UUIDs.
            season = Season.objects.select_for_update().get(pk=season_card.season_id)
            if (
                season.number != season_number or season.show_id != show_card.show_id
                or not SeasonProviderMetadata.objects.filter(pk=season_card.pk, season=season, external_id=season_card.external_id).exists()
                or not TVShowProviderMetadata.objects.filter(pk=show_card.pk, show_id=season.show_id, external_id=show_card.external_id).exists()
            ):
                raise provider_error(_("Привязка сезона изменилась. Повторите загрузку."))
            by_number = {episode.number: episode for episode in season.episodes.all()}
            cards = EpisodeProviderMetadata.objects.filter(
                provider=season_card.provider, episode__season=season
            )
            by_external_id = {card.external_id: card for card in cards}
            by_episode_id = {card.episode_id: card for card in by_external_id.values()}

            for external_id, (number, fields, translations) in episodes.items():
                card = by_external_id.get(str(external_id))
                episode = by_number.get(number)
                if (card and card.episode_id != getattr(episode, "pk", None)) or (
                    episode and episode.pk in by_episode_id and card is None
                ):
                    raise provider_error(conflict)
                if episode is None:
                    item = MediaItem.objects.create(kind=MediaKind.EPISODE)
                    episode = Episode.objects.create(item=item, season=season, number=number)
                fields = {**fields, "metadata_loaded": True}
                if card is None:
                    check_imdb_link(episode, season_card.provider, fields.get("imdb_id"), provider_error)
                    card = EpisodeProviderMetadata.objects.create(
                        episode=episode, provider=season_card.provider, external_id=str(external_id),
                        **fields,
                    )
                else:
                    for field, value in fields.items():
                        setattr(card, field, value)
                    card.save(update_fields=fields)
                for code, translation in translations.items():
                    card.translations.update_or_create(language=code, defaults=translation)
                if credit_data and external_id in credit_data["episodes"]:
                    save_provider_credits(card, credit_data["episodes"][external_id], partial=season_card.provider == "tmdb")
            if credit_data and "season" in credit_data:
                save_provider_credits(season_card, credit_data["season"])
    except IntegrityError as error:
        raise provider_error(conflict) from error


def refresh_episode_gallery(card, show_card, *, only_missing=False):
    if only_missing and card.gallery_still_paths is not None:
        return card.gallery_still_paths

    episode = card.episode
    paths = get_episode_images(
        int(show_card.external_id), episode.season.number, episode.number, episode_id=int(card.external_id),
    )
    return save_episode_gallery_data(card, show_card, "gallery_still_paths", paths)


def refresh_episode_videos(card, show_card, *, only_missing=False):
    if only_missing and card.video_records is not None:
        return card.video_records

    episode = card.episode
    show_id = int(show_card.external_id)
    records = get_media_videos(
        f"tv/{show_id}/season/{episode.season.number}/episode/{episode.number}", int(card.external_id),
        original_language=show_card.original_language,
    )
    return save_episode_gallery_data(card, show_card, "video_records", records)


def save_episode_gallery_data(card, show_card, field, value):
    stored = getattr(card, field)
    episode = card.episode
    season = episode.season
    linked = EpisodeProviderMetadata.objects.filter(
        pk=card.pk, external_id=card.external_id, episode__number=episode.number,
        episode__season_id=season.pk, episode__season__number=season.number,
        episode__season__show__provider_cards__pk=show_card.pk,
        episode__season__show__provider_cards__external_id=show_card.external_id,
    )
    # Параллельное обновление могло уже записать более свежий список.
    # A concurrent refresh may already have saved a newer list.
    lookup = {f"{field}__isnull": True} if stored is None else {field: stored}
    if linked.filter(**lookup).update(**{field: value}):
        return value
    return linked.values_list(field, flat=True).first()


def refresh_episode(episode, provider, external_id=None, *, auto_link=False, include_credits=False, expected_imdb_id=None, expected_card_id=None):
    from . import tmdb

    season = episode.season
    show_card = season.show.provider_cards.filter(provider=provider).first()
    season_card = season.provider_cards.filter(provider=provider).first()
    current = episode.provider_cards.filter(provider=provider).first()
    error = tmdb.TMDBSearchError if provider == "tmdb" else tvdb.TVDBError
    conflict = _("Привязка эпизода изменилась или выбранный ID уже используется.")
    if expected_card_id is not None and (current is None or current.pk != expected_card_id):
        raise error(conflict)
    if ((auto_link or expected_imdb_id) and current is not None) or (
        not auto_link and provider == "tvdb" and current is None and external_id is None
    ):
        raise error(conflict)
    if not show_card or not season_card:
        raise error(_("Сначала привяжите сериал и сезон к этому провайдеру."))
    credits = [] if include_credits else None
    if provider == "tmdb":
        snapshots = {
            code: tmdb.get_episode(
                int(show_card.external_id), season.number, episode.number,
                language=code, include_images=code == "en", include_videos=code == "en",
                original_language=show_card.original_language,
            )
            for code in TMDB_LANGUAGES
        }
        found_id, fields, _translation = snapshots["en"]
        if expected_imdb_id and external_id != found_id:
            raise error(conflict)
        external_id = found_id
        if any(entry[0] != external_id for entry in snapshots.values()):
            raise error(conflict)
        translations = {code: entry[2] for code, entry in snapshots.items()}
        if include_credits:
            path = f"tv/{show_card.external_id}/season/{season.number}/episode/{episode.number}/credits"
            credits = tmdb.fetch_credits(path, remote_language=TMDB_LANGUAGES["en"])
    elif auto_link:
        matches = tvdb.get_aired_season_episodes(
            int(show_card.external_id), int(season_card.external_id), season.number,
            target_number=episode.number,
        )
        if not matches:
            raise error(_("В привязанном сезоне не найден эпизод с таким номером."))
        external_id, (_number, fields, translations) = next(iter(matches.items()))
    else:
        external_id = external_id if external_id is not None else int(current.external_id)
        fields, translations = tvdb.get_episode(
            external_id, int(show_card.external_id), int(season_card.external_id), season.number, episode.number,
            credits=credits,
        )

    if expected_imdb_id and fields.get("imdb_id") != expected_imdb_id:
        raise error(_("У карточек разные IMDb ID. Проверьте привязку."))

    try:
        with transaction.atomic():
            # Та же блокировка сезона, что и при массовой загрузке эпизодов.
            # Use the same season lock as the bulk episode import.
            Season.objects.select_for_update().get(pk=season.pk)
            linked = episode.provider_cards.select_for_update().filter(provider=provider).first()
            if (
                linked != current or (linked and linked.external_id != str(external_id))
                or not SeasonProviderMetadata.objects.filter(pk=season_card.pk, external_id=season_card.external_id).exists()
                or not TVShowProviderMetadata.objects.filter(pk=show_card.pk, external_id=show_card.external_id).exists()
                or not Episode.objects.filter(pk=episode.pk, season=season, number=episode.number).exists()
            ):
                raise error(conflict)
            if linked is None:
                check_imdb_link(episode, provider, fields.get("imdb_id"), error)
            card, _created = episode.provider_cards.update_or_create(
                provider=provider, defaults={"external_id": str(external_id), **fields, "metadata_loaded": True},
            )
            for code, translation in translations.items():
                card.translations.update_or_create(language=code, defaults=translation)
            if credits is not None:
                save_provider_credits(card, credits)
    except IntegrityError as exc:
        raise error(conflict) from exc

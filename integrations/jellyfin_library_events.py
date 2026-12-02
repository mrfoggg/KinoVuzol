import logging

from django.db import transaction
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from catalog.models import JellyfinCard, JellyfinWebhookConnection, MediaKind, SiteSettings
from catalog.tasks import enqueue_jellyfin_item

from .jellyfin_import import jellyfin_library_item, remove_stale_jellyfin_links, save_jellyfin_item
from .jellyfin_viewing import attach_missing_jellyfin_child, item_uuid


logger = logging.getLogger(__name__)

LIBRARY_TYPES = {
    "Movie": MediaKind.MOVIE,
    "Series": MediaKind.TV_SHOW,
    "Season": MediaKind.SEASON,
    "Episode": MediaKind.EPISODE,
}
LIBRARY_EVENTS = {"ItemAdded", "ItemDeleted"}


def enqueue_metadata(card, language):
    try:
        enqueue_jellyfin_item(card, language)
    except (OperationalError, RedisError):
        logger.warning("Карточка Jellyfin %s привязана, но обновление метаданных не поставлено в очередь.", card.pk)


@transaction.atomic
def sync_library_item(event, external_id, kind):
    # Проверяем состояние на сервере под той же блокировкой, что и импорт библиотеки:
    # запоздавшее событие не должно отменить более свежую привязку.
    # Check Jellyfin under the library import lock so stale events cannot undo a newer link.
    settings = SiteSettings.objects.select_for_update().get(pk=SiteSettings.get_solo().pk)
    links = JellyfinCard.objects.filter(pk=external_id)
    if event == "ItemDeleted" and not links.exists():
        return
    row = jellyfin_library_item(settings, external_id)
    if event == "ItemDeleted":
        if row is None:
            if kind:
                links = links.filter(item__kind=LIBRARY_TYPES[kind])
            if links.delete()[0]:
                JellyfinWebhookConnection.objects.filter(playback__item_id=str(external_id)).update(playback={})
        return
    if row is None or row.get("Type") not in LIBRARY_TYPES or (kind and row["Type"] != kind):
        return

    if row["Type"] in {"Movie", "Series"}:
        root_id = external_id
        new_root = not links.exists()
        if save_jellyfin_item(row) == "skipped":
            return
    else:
        root_id = item_uuid(row.get("SeriesId"))
        new_root = root_id is not None and not JellyfinCard.objects.filter(pk=root_id).exists()
        reason = attach_missing_jellyfin_child(settings, None, row, {})
        if reason:
            logger.warning("Jellyfin: пропуск добавления %s (%s).", external_id, reason)
            transaction.set_rollback(True)
            return
        linked_ids = {external_id}
        if row["Type"] == "Episode" and (season_id := item_uuid(row.get("SeasonId"))):
            linked_ids.add(season_id)
        remove_stale_jellyfin_links(settings, linked_ids, linked_ids)
    if new_root:
        card = JellyfinCard.objects.select_related("item").get(pk=root_id)
        language = settings.default_metadata_language or settings.default_interface_language
        transaction.on_commit(lambda: enqueue_metadata(card, language))

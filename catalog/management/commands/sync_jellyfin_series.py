from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from catalog.models import JellyfinCard, MediaKind
from integrations.jellyfin_import import JellyfinImportError, link_jellyfin_children


class Command(BaseCommand):
    help = "Synchronize seasons and episodes for one linked Jellyfin series."

    def add_arguments(self, parser):
        parser.add_argument("jellyfin_series_id", type=UUID)

    def handle(self, *args, jellyfin_series_id, **options):
        try:
            card = JellyfinCard.objects.get(pk=jellyfin_series_id, item__kind=MediaKind.TV_SHOW)
        except JellyfinCard.DoesNotExist:
            raise CommandError(str(jellyfin_series_id)) from None
        try:
            skipped = link_jellyfin_children(card)
        except JellyfinImportError as error:
            raise CommandError(str(error)) from error
        self.stdout.write(f"skipped={skipped}")

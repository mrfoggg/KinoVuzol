from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override

from catalog.models import (
    Episode, JellyfinCard, JellyfinViewingSummary, JellyfinWebhookConnection,
    MediaItem, MediaKind, Season, SiteSettings, TVShow, ViewingAttempt,
)
from catalog.viewing import viewing_state
from integrations.jellyfin_viewing import CONTENT_TYPES, save_viewing_snapshots
from kinovuzol.catalog_progress import catalog_progress
from kinovuzol.now_playing import saved_playback
from kinovuzol.viewing_history import viewing_events


class JellyfinRewatchTests(TestCase):
    @patch("integrations.jellyfin_webhook.jellyfin_json")
    def test_resuming_an_old_episode_keeps_the_original_history(self, jellyfin_json):
        user = get_user_model().objects.create_user(username="viewer")
        connection = JellyfinWebhookConnection.objects.create(user=user, profile_id=uuid4())
        url = reverse("jellyfin_webhook", args=[connection.token])
        now = timezone.now()
        first_pass = now - timedelta(days=100)
        replay_start = now - timedelta(minutes=40)
        first_finished = now - timedelta(minutes=20)
        partial_stop = now - timedelta(minutes=10)
        second_finished = now - timedelta(minutes=1)
        show = TVShow.objects.create(item=MediaItem.objects.create(kind=MediaKind.TV_SHOW))
        season = Season.objects.create(item=MediaItem.objects.create(kind=MediaKind.SEASON), show=show, number=1)
        cards = []
        for number in (1, 2):
            episode = Episode.objects.create(
                item=MediaItem.objects.create(kind=MediaKind.EPISODE), season=season, number=number,
            )
            cards.append(JellyfinCard.objects.create(
                external_id=uuid4(), item=episode.item, title=str(number), runtime_ticks=100_000_000,
            ))
            JellyfinViewingSummary.objects.create(
                user=user, profile_id=connection.profile_id, item=episode.item, played=True,
                play_count=1, last_played_at=first_pass,
            )
        first, second = cards

        def event(card, name, date, **fields):
            response = self.client.post(url, {
                "NotificationType": name, "ItemId": str(card.pk), "ItemType": "Episode",
                "UtcTimestamp": date.isoformat(), **fields,
            }, content_type="application/json", HTTP_HOST="localhost")
            self.assertEqual(response.status_code, 204)

        def snapshot(card, date, position):
            jellyfin_json.return_value = {
                "Id": str(card.pk), "Type": "Episode",
                "UserData": {
                    "Played": True, "PlayCount": 2, "LastPlayedDate": date.isoformat(),
                    "PlaybackPositionTicks": position,
                },
            }

        def dates(kind):
            return [(entry["watched_at"], bool(entry["rewatch"])) for entry in viewing_events(user, kind=kind)]

        event(first, "PlaybackStart", replay_start)
        snapshot(first, first_finished, 0)
        event(first, "PlaybackStop", first_finished, PlayedToCompletion="True")
        event(second, "PlaybackStart", first_finished + timedelta(seconds=1))
        snapshot(second, partial_stop, 40_000_000)
        event(second, "PlaybackStop", partial_stop, PlayedToCompletion="False")
        event(second, "PlaybackStart", partial_stop)
        event(second, "UserDataSaved", partial_stop, SaveReason="PlaybackFinished")
        settings = SiteSettings.get_solo()
        row = jellyfin_json.return_value
        save_viewing_snapshots(settings, connection.profile_id, user.pk, CONTENT_TYPES, {
            second.pk: (row, row["UserData"]),
        })

        self.assertEqual(dates(MediaKind.SEASON), [(first_pass, False)])
        self.assertEqual(dates(MediaKind.EPISODE), [
            (first_finished, True), (first_pass, False), (first_pass, False),
        ])
        self.assertEqual(catalog_progress(user, [season.pk, second.item_id], settings), {
            season.pk: {"value": 1, "max": 2}, second.item_id: {"value": 40, "max": 100},
        })
        playback = saved_playback(user, second.item, {second.pk: second}, viewing_state(user, second.item.episode))
        self.assertEqual(playback["position_seconds"], 4)

        snapshot(second, second_finished, 0)
        event(second, "PlaybackStop", second_finished, PlayedToCompletion="True")
        event(second, "PlaybackStop", second_finished, PlayedToCompletion="True")
        event(second, "PlaybackStart", partial_stop)
        self.assertFalse(ViewingAttempt.objects.filter(user=user, result=ViewingAttempt.Result.ACTIVE).exists())
        self.assertEqual(dates(MediaKind.SEASON), [(second_finished, True), (first_pass, False)])
        self.assertEqual(dates(MediaKind.EPISODE), [
            (second_finished, True), (first_finished, True), (first_pass, False), (first_pass, False),
        ])
        self.assertEqual(viewing_state(user, season)["first_viewing_at"], first_pass)
        rewatch = ViewingAttempt.objects.get(user=user, item_id=season.pk, is_rewatch=True)
        for language, label in (("ru", "Повторный просмотр"), ("uk", "Повторний перегляд"), ("en", "Rewatch")):
            with override(language):
                self.assertEqual(rewatch.history_label, label)

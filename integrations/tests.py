from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override

from catalog.models import (
    Episode, JellyfinCard, JellyfinViewingSummary, JellyfinWebhookConnection,
    MediaItem, MediaKind, Season, SiteSettings, TVShow, ViewingAttempt,
)
from catalog.viewing import episode_viewing_history, start_rewatch, update_episode_rewatch, viewing_state
from integrations.jellyfin_viewing import CONTENT_TYPES, save_viewing_snapshots
from kinovuzol.catalog_progress import catalog_progress
from kinovuzol.now_playing import saved_playback
from kinovuzol.viewing_history import viewing_events


class JellyfinRewatchTests(TestCase):
    @patch("integrations.jellyfin_webhook.jellyfin_json")
    def test_first_episode_opens_a_first_pass(self, jellyfin_json):
        user = get_user_model().objects.create_user(username="first-pass")
        connection = JellyfinWebhookConnection.objects.create(user=user, profile_id=uuid4())
        url = reverse("jellyfin_webhook", args=[connection.token])
        show = TVShow.objects.create(item=MediaItem.objects.create(kind=MediaKind.TV_SHOW))
        season = Season.objects.create(item=MediaItem.objects.create(kind=MediaKind.SEASON), show=show, number=1)
        later_season = Season.objects.create(item=MediaItem.objects.create(kind=MediaKind.SEASON), show=show, number=2)
        Episode.objects.create(item=MediaItem.objects.create(kind=MediaKind.EPISODE), season=later_season, number=1)
        cards = []
        for number in (1, 2, 3):
            episode = Episode.objects.create(
                item=MediaItem.objects.create(kind=MediaKind.EPISODE), season=season, number=number,
            )
            cards.append(JellyfinCard.objects.create(external_id=uuid4(), item=episode.item, title=str(number)))
        started_at = timezone.now() - timedelta(hours=2)

        def event(card, name, date, **fields):
            response = self.client.post(url, {
                "NotificationType": name, "ItemId": str(card.pk), "ItemType": "Episode",
                "UtcTimestamp": date.isoformat(), **fields,
            }, content_type="application/json", HTTP_HOST="localhost")
            self.assertEqual(response.status_code, 204)

        first, second, third = cards
        event(second, "PlaybackStart", started_at)
        self.assertFalse(ViewingAttempt.objects.filter(user=user, item_id=season.pk).exists())
        event(first, "PlaybackStart", started_at + timedelta(seconds=1))
        session = ViewingAttempt.objects.get(user=user, item_id=season.pk, result=ViewingAttempt.Result.ACTIVE)
        self.assertFalse(session.is_rewatch)
        series_session = ViewingAttempt.objects.get(user=user, item_id=show.pk, result=ViewingAttempt.Result.ACTIVE)
        self.assertFalse(series_session.is_rewatch)
        self.assertEqual(session.parent_id, series_session.pk)
        event(first, "PlaybackStart", started_at + timedelta(seconds=2))
        self.assertEqual(ViewingAttempt.objects.filter(user=user, item_id=season.pk).count(), 1)

        def finish_episode(card, finished_at):
            jellyfin_json.return_value = {
                "Id": str(card.pk), "Type": "Episode",
                "UserData": {"Played": True, "PlayCount": 1, "LastPlayedDate": finished_at.isoformat()},
            }
            event(card, "PlaybackStop", finished_at, PlayedToCompletion="True")

        finish_episode(first, started_at + timedelta(minutes=1))
        event(second, "PlaybackStart", started_at + timedelta(minutes=2))
        finish_episode(second, started_at + timedelta(minutes=3))
        self.assertEqual(viewing_state(user, season)["progress"], 2)
        self.assertEqual(set(session.parts.filter(result=ViewingAttempt.Result.COMPLETE).values_list("item_id", flat=True)), {
            first.item_id, second.item_id,
        })
        event(third, "PlaybackStart", started_at + timedelta(minutes=4))
        finish_episode(third, started_at + timedelta(minutes=5))
        session.refresh_from_db()
        self.assertEqual(session.result, ViewingAttempt.Result.COMPLETE)
        for minutes, card in ((6, first), (8, second), (10, third)):
            event(card, "PlaybackStart", started_at + timedelta(minutes=minutes))
            finish_episode(card, started_at + timedelta(minutes=minutes + 1))
        self.assertEqual(series_session.parts.filter(item_id=season.pk, result=ViewingAttempt.Result.COMPLETE).count(), 2)
        self.assertEqual(viewing_state(user, show)["progress"], 1)
        self.assertEqual(ViewingAttempt.objects.filter(user=user, item_id=show.pk).count(), 1)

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

        summaries = JellyfinViewingSummary.objects.filter(user=user, profile_id=connection.profile_id)
        self.assertEqual(summaries.get(item=first.item).last_played_source, "")
        summaries.filter(item=first.item).delete()
        snapshot(first, first_pass, 0)
        row = jellyfin_json.return_value
        settings = SiteSettings.get_solo()
        save_viewing_snapshots(settings, connection.profile_id, user.pk, CONTENT_TYPES, {
            first.pk: (row, row["UserData"]),
        })
        self.assertEqual(summaries.get(item=first.item).last_played_source, "api_import")
        api_history = viewing_state(user, first.item.episode)["jellyfin_history"]
        self.assertIn("· API", render_to_string("client/jellyfin_viewing_summary.html", {"jellyfin_history": api_history}))

        event(first, "PlaybackStart", replay_start)
        snapshot(first, first_finished, 0)
        event(first, "PlaybackStop", first_finished, PlayedToCompletion="True")
        row = jellyfin_json.return_value
        save_viewing_snapshots(settings, connection.profile_id, user.pk, CONTENT_TYPES, {
            first.pk: (row, row["UserData"]),
        })
        self.assertEqual(summaries.get(item=first.item).last_played_source, "webhook")
        history = episode_viewing_history(user, season)
        self.assertIn("· Webhook", render_to_string("client/jellyfin_viewing_summary.html", history[0]))
        unknown_summary = render_to_string("client/jellyfin_viewing_summary.html", history[1])
        self.assertNotIn("· Webhook", unknown_summary)
        self.assertNotIn("· API", unknown_summary)
        event(second, "PlaybackStart", first_finished + timedelta(seconds=1))
        snapshot(second, partial_stop, 40_000_000)
        event(second, "PlaybackStop", partial_stop, PlayedToCompletion="False")
        event(second, "PlaybackStart", partial_stop)
        event(second, "UserDataSaved", partial_stop, SaveReason="PlaybackFinished")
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

        episode = second.item.episode
        controls = viewing_state(user, episode)["episode_rewatch"]
        update_episode_rewatch(user, episode, undo=True, expected_state=controls["state"])
        self.assertEqual(viewing_state(user, episode)["completed"], 1)
        self.assertEqual(summaries.get(item=second.item).last_played_source, "")
        self.assertEqual(dates(MediaKind.SEASON), [(first_pass, False)])
        event(second, "PlaybackStop", second_finished, PlayedToCompletion="True")
        row = jellyfin_json.return_value
        save_viewing_snapshots(settings, connection.profile_id, user.pk, CONTENT_TYPES, {
            second.pk: (row, row["UserData"]),
        })
        self.assertEqual(viewing_state(user, episode)["completed"], 1)
        self.assertEqual(dates(MediaKind.SEASON), [(first_pass, False)])


class ManualEpisodeRewatchTests(TestCase):
    def test_episode_buttons_add_finish_and_undo_rewatch(self):
        user = get_user_model().objects.create_user(username="manual-viewer")
        self.client.force_login(user)
        first_pass = timezone.now() - timedelta(days=10)
        show = TVShow.objects.create(item=MediaItem.objects.create(kind=MediaKind.TV_SHOW))
        season = Season.objects.create(item=MediaItem.objects.create(kind=MediaKind.SEASON), show=show, number=1)
        episodes = [
            Episode.objects.create(item=MediaItem.objects.create(kind=MediaKind.EPISODE), season=season, number=number)
            for number in (1, 2)
        ]
        for episode in episodes:
            ViewingAttempt.objects.create(
                user=user, item_id=episode.pk, result=ViewingAttempt.Result.COMPLETE,
                is_rewatch=False, ended_at=first_pass,
            )
        first, second = episodes

        def post(episode, action, state=None):
            url = reverse("client_episode_detail", args=[episode.pk])
            controls = viewing_state(user, episode)["episode_rewatch"]
            response = self.client.post(url, {
                "action": action, "rewatch_state": state if state is not None else controls["state"],
            }, HTTP_HOST="localhost")
            self.assertRedirects(response, url, fetch_redirect_response=False)

        url = reverse("client_episode_detail", args=[first.pk])
        page = self.client.get(url, HTTP_HOST="localhost")
        next_episode = reverse("client_episode_detail", args=[second.pk])
        self.assertContains(page, f'href="{next_episode}" rel="next"')
        self.assertNotContains(page, 'rel="prev"')
        next_page = self.client.get(f"{next_episode}?from_season=1", HTTP_HOST="localhost")
        self.assertContains(next_page, f'href="{url}?from_season=1" rel="prev"')
        self.assertNotContains(next_page, 'rel="next"')
        self.assertContains(page, "Добавить повторный просмотр")
        self.assertContains(page, "1-й раз")
        first_state = viewing_state(user, first)["episode_rewatch"]["state"]
        post(first, "complete_rewatch", first_state)
        post(first, "complete_rewatch", first_state)
        self.assertEqual(viewing_state(user, first)["completed"], 2)
        self.assertEqual(viewing_state(user, season)["progress"], 1)
        page = self.client.get(url, HTTP_HOST="localhost")
        self.assertContains(page, 'data-viewing-rewatch>Пересмотрено</span>', html=False)
        self.assertContains(page, "2 раза")
        post(first, "complete_rewatch")
        self.assertEqual(viewing_state(user, season)["progress"], 1)
        page = self.client.get(url, HTTP_HOST="localhost")
        self.assertContains(page, "Пересмотр сериала")
        self.assertContains(page, "Просмотры вне сеанса")
        self.assertContains(page, '<span class="font-medium">Повторный просмотр</span>', count=2, html=True)
        self.assertNotContains(page, '<span aria-hidden="true">–</span>', html=True)
        episode_history = page.context["series_viewing_history"]
        self.assertEqual(len(episode_history["sessions"][0]["seasons"][0]["session"]["episodes"][0]["history"]), 2)
        season_url = reverse("client_season_detail", args=[season.pk])
        season_page = self.client.get(season_url, HTTP_HOST="localhost")
        self.assertContains(season_page, "Пересмотр сезона")
        self.assertContains(season_page, "1 из 2 серий")
        self.assertContains(season_page, "2 раза")
        self.assertContains(season_page, "Просмотры вне сеанса")
        history = season_page.context["season_viewing_history"]
        self.assertEqual([entry["episode"].pk for entry in history["sessions"][0]["episodes"]], [first.pk])
        self.assertEqual(len(history["sessions"][0]["episodes"][0]["history"]), 2)
        self.assertEqual([entry["episode"].pk for entry in history["outside"]], [first.pk, second.pk])
        series_url = reverse("client_series_detail", args=[show.pk])
        series_page = self.client.get(series_url, HTTP_HOST="localhost")
        self.assertContains(series_page, "История просмотров сериала")
        self.assertContains(series_page, "1 из 2 серий")
        self.assertContains(series_page, "data-delete-history-entry")
        self.assertContains(series_page, "data-delete-history-group")
        self.assertContains(series_page, f'data-delete-history-outside="{season.pk}"')
        series_history = series_page.context["series_viewing_history"]
        self.assertEqual(series_history["sessions"][0]["seasons"][0]["season"], season)
        self.assertEqual(series_history["outside"][0]["history"]["sessions"], [])
        self.assertContains(series_page, "Просмотры вне сеанса сериала")
        for route, item in (("client_series_detail", show), ("client_season_detail", season), ("client_episode_detail", first)):
            history_url = reverse(route, args=[item.pk])
            self.assertContains(series_page, f'<a href="{history_url}" class="font-semibold text-ink underline')

        attempt = start_rewatch(user, second, started_at=timezone.now())
        for language, label in (("ru", "2-й раз"), ("uk", "2-й раз"), ("en", "2nd time")):
            with override(language):
                controls = viewing_state(user, second)["episode_rewatch"]
                self.assertTrue(controls["active"])
                self.assertEqual(controls["label"], label)
        second_url = reverse("client_episode_detail", args=[second.pk])
        self.assertContains(self.client.get(second_url, HTTP_HOST="localhost"), "Завершить текущий пересмотр")
        post(second, "complete_rewatch")
        attempt.refresh_from_db()
        self.assertEqual(attempt.result, ViewingAttempt.Result.COMPLETE)
        self.assertEqual(viewing_state(user, season)["completed"], 2)

        rewatches = ViewingAttempt.objects.filter(user=user, item_id=first.pk, is_rewatch=True).order_by("pk")
        older, newer = list(rewatches)
        season_page = self.client.get(season_url, HTTP_HOST="localhost")
        self.assertContains(season_page, f'data-delete-history-entry="{older.pk}"')
        self.assertContains(season_page, 'id="viewing-history-delete"')
        response = self.client.post(series_url, {"delete_episode_viewing": older.pk}, HTTP_HOST="localhost")
        self.assertRedirects(response, f"{series_url}#movie-viewing-history", fetch_redirect_response=False)
        self.assertFalse(rewatches.filter(pk=older.pk).exists())
        self.assertTrue(rewatches.filter(pk=newer.pk).exists())
        self.assertEqual(viewing_state(user, season)["completed"], 2)

        episode_page = self.client.get(second_url, HTTP_HOST="localhost")
        self.assertContains(episode_page, f'data-delete-history-entry="{attempt.pk}"')
        self.client.post(url, {"delete_episode_viewing": attempt.pk}, HTTP_HOST="localhost")
        self.assertTrue(ViewingAttempt.objects.filter(pk=attempt.pk).exists())
        response = self.client.post(second_url, {"delete_episode_viewing": attempt.pk}, HTTP_HOST="localhost")
        self.assertRedirects(response, f"{second_url}#movie-viewing-history", fetch_redirect_response=False)
        self.assertEqual(viewing_state(user, second)["completed"], 1)
        self.assertEqual(viewing_state(user, season)["progress"], 1)
        self.assertEqual([entry["watched_at"] for entry in viewing_events(user, kind=MediaKind.SEASON)], [first_pass])

        outside = ViewingAttempt.objects.create(
            user=user, item_id=first.pk, result=ViewingAttempt.Result.COMPLETE,
            is_rewatch=True, ended_at=first_pass + timedelta(days=1),
        )
        season_page = self.client.get(season_url, HTTP_HOST="localhost")
        self.assertContains(season_page, "data-delete-history-group", count=1)
        response = self.client.post(series_url, {"delete_episode_viewing_group": outside.pk}, HTTP_HOST="localhost")
        self.assertRedirects(response, f"{series_url}#movie-viewing-history", fetch_redirect_response=False)
        self.assertEqual(list(ViewingAttempt.objects.filter(
            user=user, item_id=first.pk, result=ViewingAttempt.Result.COMPLETE,
        ).values_list("pk", flat=True)), [newer.pk])
        self.assertEqual(viewing_state(user, season)["progress"], 1)
        self.assertEqual(viewing_state(user, second)["completed"], 1)

        outside = ViewingAttempt.objects.create(
            user=user, item_id=first.pk, result=ViewingAttempt.Result.COMPLETE, ended_at=first_pass,
        )
        self.assertContains(self.client.get(season_url, HTTP_HOST="localhost"), "data-delete-history-outside")
        response = self.client.post(series_url, {"delete_outside_session_viewings": season.pk}, HTTP_HOST="localhost")
        self.assertRedirects(response, f"{series_url}#movie-viewing-history", fetch_redirect_response=False)
        self.assertFalse(ViewingAttempt.objects.filter(pk=outside.pk).exists())
        self.assertTrue(ViewingAttempt.objects.filter(pk=newer.pk).exists())
        self.assertEqual(viewing_state(user, second)["completed"], 0)
        self.assertEqual(viewing_state(user, season)["progress"], 1)
        self.assertNotContains(self.client.get(season_url, HTTP_HOST="localhost"), "data-delete-history-outside")
        standalone = ViewingAttempt.objects.create(
            user=user, item_id=season.pk, result=ViewingAttempt.Result.CANCELLED, ended_at=first_pass,
        )
        standalone_episode = ViewingAttempt.objects.create(
            user=user, item_id=second.pk, parent=standalone, result=ViewingAttempt.Result.COMPLETE, ended_at=first_pass,
        )
        series_page = self.client.get(series_url, HTTP_HOST="localhost")
        self.assertContains(series_page, 'data-delete-history-mode="session"')
        self.assertContains(series_page, 'data-delete-history-mode="seriesOutside"')
        response = self.client.post(series_url, {"delete_series_outside": "1"}, HTTP_HOST="localhost")
        self.assertRedirects(response, f"{series_url}#movie-viewing-history", fetch_redirect_response=False)
        self.assertFalse(ViewingAttempt.objects.filter(pk__in=[standalone.pk, standalone_episode.pk]).exists())
        self.assertTrue(ViewingAttempt.objects.filter(pk=newer.pk).exists())
        series_session = ViewingAttempt.objects.get(user=user, item_id=show.pk)
        response = self.client.post(series_url, {"delete_viewing_session": series_session.pk}, HTTP_HOST="localhost")
        self.assertRedirects(response, f"{series_url}#movie-viewing-history", fetch_redirect_response=False)
        self.assertFalse(ViewingAttempt.objects.filter(user=user).exists())

    def test_unlink_keeps_viewings_and_recalculates_parent_progress(self):
        user = get_user_model().objects.create_user(username="unlink-viewer")
        self.client.force_login(user)
        show = TVShow.objects.create(item=MediaItem.objects.create(kind=MediaKind.TV_SHOW))
        season = Season.objects.create(item=MediaItem.objects.create(kind=MediaKind.SEASON), show=show, number=1)
        episode = Episode.objects.create(
            item=MediaItem.objects.create(kind=MediaKind.EPISODE), season=season, number=1,
        )
        finished_at = timezone.now() - timedelta(days=1)
        completed = ViewingAttempt.Result.COMPLETE
        show_pass = ViewingAttempt.objects.create(
            user=user, item_id=show.pk, result=completed, ended_at=finished_at, required_items=[str(season.pk)],
        )
        season_pass = ViewingAttempt.objects.create(
            user=user, item_id=season.pk, parent=show_pass, result=completed, ended_at=finished_at,
            required_items=[str(episode.pk)],
        )
        attempts = [
            ViewingAttempt.objects.create(
                user=user, item_id=episode.pk, parent=season_pass, result=completed, ended_at=finished_at,
            ) for _ in range(3)
        ]
        url = reverse("client_series_detail", args=[show.pk])
        self.assertContains(self.client.get(url, HTTP_HOST="localhost"), 'data-delete-history-mode="unlinkGroup"')
        self.client.post(url, {"unlink_viewing": attempts[0].pk}, HTTP_HOST="localhost")
        season_pass.refresh_from_db()
        self.assertEqual(season_pass.result, completed)
        self.client.post(url, {"unlink_viewing_group": attempts[1].pk}, HTTP_HOST="localhost")
        season_pass.refresh_from_db()
        self.assertEqual(season_pass.result, ViewingAttempt.Result.ACTIVE)
        self.assertEqual(ViewingAttempt.objects.filter(
            user=user, item_id=episode.pk, parent=None, result=completed,
        ).count(), 3)
        nested = ViewingAttempt.objects.create(
            user=user, item_id=episode.pk, parent=season_pass, result=completed, ended_at=finished_at,
        )
        self.client.post(url, {"unlink_viewing": season_pass.pk}, HTTP_HOST="localhost")
        season_pass.refresh_from_db()
        nested.refresh_from_db()
        self.assertIsNone(season_pass.parent_id)
        self.assertEqual(nested.parent_id, season_pass.pk)

    def test_manual_rewatch_increments_an_imported_count_and_survives_import(self):
        user = get_user_model().objects.create_user(username="mixed-viewer")
        first_pass = timezone.now() - timedelta(days=10)
        show = TVShow.objects.create(item=MediaItem.objects.create(kind=MediaKind.TV_SHOW))
        season = Season.objects.create(item=MediaItem.objects.create(kind=MediaKind.SEASON), show=show, number=1)
        first = Episode.objects.create(
            item=MediaItem.objects.create(kind=MediaKind.EPISODE), season=season, number=1,
        )
        ViewingAttempt.objects.create(
            user=user, item_id=first.pk, result=ViewingAttempt.Result.COMPLETE,
            is_rewatch=False, ended_at=first_pass,
        )
        episode = Episode.objects.create(
            item=MediaItem.objects.create(kind=MediaKind.EPISODE), season=season, number=2,
        )
        profile_id = uuid4()
        card = JellyfinCard.objects.create(external_id=uuid4(), item=episode.item, title="Episode")
        JellyfinViewingSummary.objects.create(
            user=user, item=episode.item, profile_id=profile_id, played=True, play_count=3, last_played_at=first_pass,
        )
        attempt = start_rewatch(user, episode)
        snapshot_date = timezone.now()
        controls = viewing_state(user, episode)["episode_rewatch"]
        self.assertEqual(controls["label"], "4-й раз")
        update_episode_rewatch(user, episode, undo=False, expected_state=controls["state"])
        user_data = {"Played": True, "PlayCount": 4, "LastPlayedDate": snapshot_date.isoformat()}
        row = {"Type": "Episode", "Id": str(card.pk), "UserData": user_data}
        save_viewing_snapshots(SiteSettings.get_solo(), profile_id, user.pk, CONTENT_TYPES, {card.pk: (row, user_data)})
        self.assertEqual(viewing_state(user, episode)["completed"], 4)
        for language, status, label in (
            ("ru", "Пересмотрено", "4 раза"),
            ("uk", "Переглянуто повторно", "4 рази"),
            ("en", "Rewatched", "4 times"),
        ):
            with override(language):
                state = viewing_state(user, episode)
                self.assertEqual(state["rewatch_display"], status)
                self.assertEqual(state["episode_rewatch"]["label"], label)
        self.assertIsNone(attempt.parent_id)
        controls = viewing_state(user, episode)["episode_rewatch"]
        update_episode_rewatch(user, episode, undo=True, expected_state=controls["state"])
        self.assertEqual(viewing_state(user, episode)["completed"], 3)

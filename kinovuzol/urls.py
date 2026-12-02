from django.contrib import admin
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LogoutView
from django.urls import path
from django.views.i18n import set_language


from catalog.import_notifications import import_notifications
from integrations.jellyfin_webhook import jellyfin_webhook

from .client import ClientLoginView, home
from .company_detail import company_detail
from .dashboard import dashboard
from .franchises import franchises
from .media_group_favorites import update_group_favorite
from .media_lists import media_lists, update_media_list
from .movie_collections import movie_collections
from .now_playing import now_playing, trickplay_tile
from .ratings import resolve_rating_prompt, update_rating
from .release_calendar import release_calendar
from .viewing_history import viewing_history
from .watchlist import watchlist
from .person_detail import person_detail
from .movie_detail import episode_detail, movie_detail, season_detail, series_detail


urlpatterns = [
    path("webhook/jellyfin/<uuid:token>/", jellyfin_webhook, name="jellyfin_webhook"),
    path("", dashboard, name="client_home"),
    path("login/", ClientLoginView.as_view(), name="client_login"),
    path("logout/", LogoutView.as_view(next_page="client_login"), name="client_logout"),
    path("series/", home, name="client_series"),
    path("series/<uuid:show_id>/", series_detail, name="client_series_detail"),
    path("seasons/", home, name="client_seasons"),
    path("seasons/<uuid:season_id>/", season_detail, name="client_season_detail"),
    path("episodes/", home, name="client_episodes"),
    path("episodes/<uuid:episode_id>/", episode_detail, name="client_episode_detail"),
    path("movies/", home, name="client_movies"),
    path("movies/collections/", movie_collections, name="client_movie_collections"),
    path("franchises/", franchises, name="client_franchises"),
    path("movies/<uuid:movie_id>/", movie_detail, name="client_movie_detail"),
    path("companies/", home, name="client_companies"),
    path("companies/<uuid:company_id>/", company_detail, name="client_company_detail"),
    path("people/", home, name="client_people"),
    path("people/<uuid:person_id>/", person_detail, name="client_person_detail"),
    path("roles/", home, name="client_roles"),
    path("watchlist/", watchlist, name="client_watchlist"),
    path("history/", viewing_history, name="client_history"),
    path("calendar/", release_calendar, name="client_release_calendar"),
    path("favorites/", media_lists, name="client_favorites"),
    path("favorites/groups/<str:kind>/<int:group_id>/", update_group_favorite, name="client_update_group_favorite"),
    path("lists/", media_lists, name="client_lists"),
    path("lists/<int:list_id>/", media_lists, name="client_list_detail"),
    path("lists/items/<uuid:item_id>/", update_media_list, name="client_update_media_list"),
    path("ratings/prompts/<int:prompt_id>/", resolve_rating_prompt, name="client_resolve_rating_prompt"),
    path("ratings/<uuid:item_id>/", update_rating, name="client_update_rating"),
    path("now-playing/", now_playing, name="client_now_playing"),
    path("now-playing/trickplay/<str:token>/", trickplay_tile, name="client_trickplay_tile"),
    path("settings/", home, name="client_settings"),
    path("account/", home, name="client_account"),
    path("import-notifications/", login_required(import_notifications, login_url="client_login"),
         name="client_import_notifications"),
    path("admin/import-notifications/", admin.site.admin_view(import_notifications), name="catalog_import_notifications"),
    path("admin/", admin.site.urls),
    path("i18n/set-language/", set_language, name="set_language"),
]

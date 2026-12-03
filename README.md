# KinoVuzol

KinoVuzol is a self-hosted Django app for tracking movies and TV shows. It brings together a media catalog, viewing history, and Jellyfin playback activity. The project is in active development, and I write the code together with OpenAI Codex.

The current setup is intended for local development only.

## What you can do

- Browse movies, shows, seasons, and episodes, along with cast, crew, and production companies.
- Explore TMDB movie collections and selected TheTVDB franchises.
- See upcoming movie, season, and episode releases in the release calendar.
- Plan what to watch, track viewing progress, rate titles, and organize favorites and custom lists.
- Write private or public comments on movies, shows, seasons, and episodes. Choose whether to display other users' public comments.
- Import metadata from providers such as TMDB and TVDB.
- Import your media library through the Jellyfin API.
- Track Jellyfin playback progress and watched items automatically through webhooks.
- Import viewing history, ratings, watchlist entries, favorites, and custom lists from a Trakt export.
- Use the interface in English, Ukrainian, or Russian.

## Metadata from multiple providers

A single detail page for a movie, show, season, episode, person, or company can display metadata from multiple providers. Site-wide provider priorities set the default order for choosing which data to display.

On movie, show, season, and episode pages, each user can override the provider for individual fields and choose a default image from the available options for a provider. For example, you can use a title from one provider, a description from another, and choose which of the selected poster provider's images appears by default. Save your choices on the page to reuse them on your next visit.

## Collections and franchises

**Collections** groups movies by TMDB collection. A collection appears when at least one of its movies is linked to it in the local catalog. The collection shows the full lineup from TMDB, including movies you haven't added yet. Users with import permission can open a missing title from the collection to add it to the catalog. The page offers separate actions to check catalog movies for collection membership and refresh the lineup of existing collections.

**Franchises** shows official TheTVDB lists that include at least one film or series in the local catalog. If you have permission to edit films or series, you can refresh the lists from the Franchises page. The refresh discovers official lists through the TheTVDB API and saves their lineups, including lists with no local matches yet. The companies shown below each lineup come from the credits of its catalog entries and link to the corresponding company pages.

Movie and series detail pages show related groups below the main banner. Each group has a horizontally scrollable row of small posters and a link to its full lineup.

## Technology stack

- Django and PostgreSQL power the application and media catalog.
- Django Unfold provides the theme and components for the Django admin.
- Celery runs background jobs such as metadata imports and refreshes. Redis is the message broker and result backend, and django-celery-beat stores periodic schedules in PostgreSQL.
- Tailwind CSS styles the main web interface.

## How the catalog works

Each movie, show, season, and episode has an internal UUID from a shared `MediaItem` model. The [detail URLs](kinovuzol/urls.py) use those UUIDs, so links are independent of the metadata provider.

To add a movie or TV show, search [IMDb, TMDB, or TVDB](kinovuzol/provider_search.py) and select a result. KinoVuzol saves the initial record to the catalog. When an IMDb ID is available, it queues a [background job](catalog/tasks.py) to [match records across providers by IMDb ID](catalog/imdb_provider_link.py) and fetch additional metadata.

The imported records are linked to the same catalog item. As background jobs finish, their metadata becomes available on that item's detail page. The page uses the site-wide provider priorities and any saved preferences for that user to decide which source to display for each field.

[The catalog models](catalog/models.py) store provider-specific records separately from the media items they describe. User-facing records such as ratings and list entries can reference the internal item. A `JellyfinCard` links an external Jellyfin item ID to the same internal catalog, while `JellyfinViewingSummary` stores playback state by KinoVuzol user, catalog item, and Jellyfin profile. The [webhook handler](integrations/jellyfin_webhook.py) is the entry point for Jellyfin events.

## Run locally

You'll need [uv](https://docs.astral.sh/uv/), Python 3.15.2, and a running PostgreSQL instance. Create an empty database and a PostgreSQL user that can connect to it and run migrations. Set the connection variables below to match your setup.

```sh
uv sync --locked

export PGHOST=localhost PGPORT=5432
export PGDATABASE=jellytrack PGUSER=jellytrack
# Set PGPASSWORD if your local database requires password authentication.

export DJANGO_DEBUG=1
export DJANGO_SECRET_KEY="$(uv run --locked python -c 'import secrets; print(secrets.token_urlsafe(48))')"

uv run --locked python -m kinovuzol.local_credentials
uv run --locked python manage.py migrate
uv run --locked python manage.py createsuperuser
uv run --locked python manage.py runserver 127.0.0.1:8001
```

Open [KinoVuzol](http://127.0.0.1:8001/) or the [Django admin](http://127.0.0.1:8001/admin/) and sign in with the account you created. Keep the generated local credentials key if you want to retain access to saved provider credentials.

Most application-wide settings are currently managed in the Django admin through `SiteSettings`, a django-solo model that keeps one settings record for the whole site.

For background jobs, start Redis and run the worker and scheduler in separate terminals with the same environment variables as Django. The defaults use Redis at `127.0.0.1:6379`.

```sh
uv run --locked celery -A kinovuzol worker --loglevel=INFO
uv run --locked celery -A kinovuzol beat --loglevel=INFO
```

The compiled CSS is included. If you edit the frontend styles, rebuild them with Node.js and npm.

```sh
npm ci
npm run build:css
```

### Optional Zellij launcher

If you already have a PostgreSQL cluster initialized at `.postgres/data` for the local `jellytrack` database, run `fish run-local.fish` from the repository root. The [launcher](run-local.fish) uses [Zellij](https://zellij.dev/) and the [local layout](run-local.kdl) to open separate tabs for Django, the Celery worker, and Celery Beat. You can also pass `django`, `worker`, or `beat` to start a single process without Zellij.

### Access from the local network

To open KinoVuzol from another device or receive webhooks from a Jellyfin server on the same network, replace the loopback-only Django command above with the following. Replace `192.168.1.50` with the LAN IPv4 address of the machine running KinoVuzol.

```sh
export DJANGO_DEBUG=1
export JELLYTRACK_LOCAL_BIND=192.168.1.50
uv run --locked python manage.py runserver "${JELLYTRACK_LOCAL_BIND}:8001"
```

`JELLYTRACK_LOCAL_BIND` adds that IP to Django's allowed hosts in debug mode. The optional launcher also uses it as the bind address. With the variable set, you can run `fish run-local.fish django` in place of the manual Django command.

Open `http://192.168.1.50:8001/` from another device on the network to check connectivity. If the KinoVuzol host has a firewall, allow inbound TCP port `8001` from the LAN. Use the Django development server on a trusted local network and keep port `8001` off the public internet.

#### Jellyfin webhooks on the local network

1. Open the KinoVuzol admin using its LAN address, for example `http://192.168.1.50:8001/admin/`. Create a Jellyfin webhook connection for your KinoVuzol account and the corresponding Jellyfin user profile ID (UUID).
2. Reopen the saved connection and copy its webhook URL. It should look like `http://192.168.1.50:8001/webhook/jellyfin/<token>/`. Use the KinoVuzol host's LAN address because `127.0.0.1` on the Jellyfin server points back to that server. Keep the token private.
3. In Jellyfin's Webhook plugin, add a **Generic Destination**, paste the URL into **Webhook Url**, and turn on **Enable**. Select **Playback Start**, **Playback Progress**, **Playback Stop**, **User Data Saved**, **Item Added**, and **Item Deleted**. Under **User Filter**, select the Jellyfin profile linked in step 1. Under **Item Type**, select **Movies**, **Episodes**, **Season**, and **Series**. Turn off **Send All Properties** so the plugin uses the **Template** field, paste the template below, and save. [Jellyfin Webhook plugin](https://github.com/jellyfin/jellyfin-plugin-webhook)
4. Start playback with the linked Jellyfin profile and check for the **Now playing** indicator in KinoVuzol.

```handlebars
{
  "NotificationType": "{{NotificationType}}",
  "SessionId": "{{Id}}",
  "DeviceId": "{{DeviceId}}",
  "IsPaused": "{{IsPaused}}",
  "UtcTimestamp": "{{UtcTimestamp}}",{{#if_equals NotificationType 'PlaybackStop'}}
  "PlayedToCompletion": "{{PlayedToCompletion}}",{{/if_equals}}
  "PlaybackPositionTicks": "{{PlaybackPositionTicks}}",{{#if_equals NotificationType 'UserDataSaved'}}
  "SaveReason": "{{SaveReason}}",{{/if_equals}}
  "Item": {
    "Id": "{{ItemId}}",
    "Type": "{{ItemType}}",
    "Name": "{{Name}}",
    "ProductionYear": "{{Year}}",
    "ProviderIds": {
      "Tmdb": "{{Provider_tmdb}}",
      "Imdb": "{{Provider_imdb}}",
      "Tvdb": "{{Provider_tvdb}}"
    },
    "UserData": {
      "Played": {{#if_equals NotificationType 'UserDataSaved'}}{{#if_equals Played 'True'}}true{{else}}false{{/if_equals}}{{else}}{{#if_equals PlayedToCompletion 'True'}}true{{else}}false{{/if_equals}}{{/if_equals}},
      "LastPlayedDate": "{{LastPlayedDate}}"{{#if_equals NotificationType 'UserDataSaved'}}{{#if Rating}},
      "Rating": {{Rating}}{{/if}}{{/if_equals}}
    }{{#if_equals ItemType 'Episode'}},
    "SeriesName": "{{SeriesName}}",
    "ParentIndexNumber": "{{SeasonNumber}}",
    "IndexNumber": "{{EpisodeNumber}}"
    {{/if_equals}}
  }
}
```

## License

KinoVuzol is licensed under the [GNU Affero General Public License, version 3 only](LICENSE) (`AGPL-3.0-only`). See the [project license notice](LICENSE-NOTICE.md).

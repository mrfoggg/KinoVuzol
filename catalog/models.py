import os
import re
import uuid
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import MaxValueValidator, MinValueValidator, URLValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import get_language, gettext, gettext_lazy as _
from solo.models import SingletonModel

from integrations.models import validate_jellyfin_key_env, validate_jellyfin_url
from kinovuzol.languages import LANGUAGES


class RatingScale(models.TextChoices):
    FIVE = "five", _("5-балльная")
    TEN = "ten", _("10-балльная")
    TEN_DECIMAL = "ten_decimal", _("10-балльная с шагом 0,1")


class RecentEpisodeDate(models.TextChoices):
    KINOVUZOL = "kinovuzol", _("Дата добавления в KinoVuzol")
    JELLYFIN_LINK = "jellyfin_link", _("Дата привязки к Jellyfin")
    JELLYFIN = "jellyfin", _("Дата добавления в Jellyfin")


RECENT_SEASON_INTERVAL_DEFAULT = 5
RECENT_SEASON_INTERVAL_MAX = 32767


class MetadataProvider(models.TextChoices):
    TMDB = "tmdb", "TMDB"
    TVDB = "tvdb", "TheTVDB"


TMDB_PROVIDER_CHOICES = [(MetadataProvider.TMDB.value, MetadataProvider.TMDB.label)]


def default_provider_priority():
    return [MetadataProvider.TMDB.value]


def validate_provider_priority(providers):
    if len(providers) != len(set(providers)):
        raise ValidationError(_("Укажите каждый провайдер только один раз."))


class SiteSettings(SingletonModel):
    provider_credentials = models.JSONField(default=dict, editable=False)
    recent_episode_date = models.CharField(
        _("Сортировка блоков «Недавно добавленные»"),
        max_length=16, choices=RecentEpisodeDate.choices, default=RecentEpisodeDate.KINOVUZOL,
    )
    collapse_recent_season_episodes = models.BooleanField(
        _("Скрывать эпизоды, добавленные целым сезоном"), default=False,
    )
    recent_season_interval_minutes = models.PositiveSmallIntegerField(
        _("Интервал добавления сезона (минуты)"),
        default=RECENT_SEASON_INTERVAL_DEFAULT,
        validators=[MinValueValidator(1), MaxValueValidator(RECENT_SEASON_INTERVAL_MAX)],
    )
    default_interface_language = models.CharField(
        _("Язык интерфейса по умолчанию"), max_length=2, choices=LANGUAGES, default="ru"
    )
    default_metadata_language = models.CharField(
        _("Язык метаданных по умолчанию"),
        max_length=2,
        choices=[("", _("Как в интерфейсе")), *LANGUAGES],
        blank=True,
        default="",
    )
    auto_refresh_person = models.BooleanField(
        _("Обновлять данные человека при открытии карточки"),
        help_text=_("Запускает фоновое обновление биографии и фильмографии для пользователей с правом редактирования человека."),
        default=False,
    )
    show_watched_in_continue_watching = models.BooleanField(
        _("Показывать просмотренное в секции «Продолжить просмотр»"),
        help_text=_("Показывает фильмы и эпизоды с начатым прогрессом и статусом «Просмотрено», даже если статус пересмотра отличается от «Пересматриваю»."),
        default=True,
    )
    hide_untitled_season_zero = models.BooleanField(
        _("Скрывать сезоны № 0 без названия"),
        help_text=_("Скрывает сезон № 0 из каталога сезонов и списка сезонов сериала, если ни у одного провайдера нет названия ни на одном языке."),
        default=False,
    )
    calendar_use_tvmaze = models.BooleanField(
        _("Уточнять время эфира через TVmaze"), default=True,
    )
    rating_scale = models.CharField(
        _("Шкала пользовательских оценок"),
        max_length=11,
        choices=RatingScale.choices,
        default=RatingScale.TEN,
    )
    banner_dimming_enabled = models.BooleanField(
        _("Затемнять фон баннеров фильмов, сериалов и сезонов"), default=False,
    )
    banner_dimming_start = models.PositiveSmallIntegerField(
        _("Начало затемнения от левого края (%)"),
        help_text=_("От этой точки затемнение плавно усиливается к левому краю."),
        default=60,
        validators=[MaxValueValidator(100)],
    )
    banner_dimming_strength = models.PositiveSmallIntegerField(
        _("Степень затемнения у левого края (%)"),
        default=75,
        validators=[MaxValueValidator(100)],
    )
    banner_blur_enabled = models.BooleanField(
        _("Размывать фон баннеров фильмов, сериалов и сезонов"), default=False,
    )
    banner_blur_start = models.PositiveSmallIntegerField(
        _("Начало размытия от левого края (%)"),
        help_text=_("От этой точки размытие плавно усиливается к левому краю."),
        default=60,
        validators=[MaxValueValidator(100)],
    )
    banner_blur_radius = models.PositiveSmallIntegerField(
        _("Радиус размытия у левого края (пкс)"),
        default=12,
        validators=[MaxValueValidator(100)],
    )
    banner_full_dimming = models.PositiveSmallIntegerField(
        _("Затемнение всего фона (%)"),
        default=0,
        validators=[MaxValueValidator(100)],
    )
    banner_full_blur = models.PositiveSmallIntegerField(
        _("Радиус размытия всего фона (пкс)"),
        default=0,
        validators=[MaxValueValidator(100)],
    )
    banner_badge_shadow = models.PositiveSmallIntegerField(
        _("Непрозрачность тени плашек (%)"),
        help_text=_("Тень для блока просмотров и оценок и для плашек сезонов. 0% отключает тень."),
        default=0,
        validators=[MaxValueValidator(100)],
    )
    banner_overview_shadow = models.PositiveSmallIntegerField(
        _("Непрозрачность тени текста описания (%)"),
        help_text=_("0% отключает тень текста описания на баннере."),
        default=0,
        validators=[MaxValueValidator(100)],
    )
    banner_overview_font_size = models.PositiveSmallIntegerField(
        _("Размер текста описания (%)"),
        help_text=_("Допустимый диапазон: 75–200%. Значение 100% соответствует обычному размеру текста."),
        default=100,
        validators=[MinValueValidator(75), MaxValueValidator(200)],
    )
    movie_provider_priority = ArrayField(
        models.CharField(max_length=20, choices=MetadataProvider.choices),
        verbose_name=_("Приоритет провайдеров для фильмов"),
        help_text=_("Введите коды провайдеров через запятую, начиная с самого приоритетного."),
        default=default_provider_priority,
        blank=True,
        validators=[validate_provider_priority],
    )
    tv_provider_priority = ArrayField(
        models.CharField(max_length=20, choices=MetadataProvider.choices),
        verbose_name=_("Приоритет провайдеров для сериалов"),
        help_text=_("Введите коды провайдеров через запятую, начиная с самого приоритетного."),
        default=default_provider_priority,
        blank=True,
        validators=[validate_provider_priority],
    )
    jellyfin_base_url = models.URLField(
        _("Адрес сервера Jellyfin"),
        max_length=500,
        blank=True,
        validators=[validate_jellyfin_url],
        help_text=_("Укажите базовый адрес, например http://127.0.0.1:8096 или https://media.example.org/jellyfin."),
    )
    jellyfin_api_key_env = models.CharField(
        _("Переменная API-ключа"),
        max_length=64,
        default="JELLYFIN_API_KEY",
        validators=[validate_jellyfin_key_env],
        help_text=_("Введите имя переменной окружения, в которой хранится API-ключ Jellyfin."),
    )
    jellyfin_sync_unwatched = models.BooleanField(
        _("Отправлять статус «Не просмотрено» в Jellyfin"),
        help_text=_("При сбросе истории в KinoVuzol также сбрасывает отметку просмотра и прогресс в связанных профилях Jellyfin."),
        default=False,
    )
    jellyfin_sync_watched = models.BooleanField(
        _("Отправлять статус «Просмотрено» в Jellyfin"),
        help_text=_("При ручной отметке просмотра в KinoVuzol также отмечает фильм или эпизод просмотренным в связанных профилях Jellyfin."),
        default=False,
    )
    jellyfin_webhook_logging = models.BooleanField(
        _("Вести журнал вебхуков Jellyfin"),
        help_text=_("Сохраняет время получения, тип события, идентификатор записи и HTTP-статус."),
        default=False,
    )
    jellyfin_webhook_log_cleared_at = models.DateTimeField(null=True, editable=False)

    class Meta:
        verbose_name = _("Настройки KinoVuzol")
        verbose_name_plural = _("Настройки KinoVuzol")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(rating_scale__in=RatingScale.values),
                name="catalog_site_settings_valid_rating_scale",
            ),
        ]

    def __str__(self):
        return str(self._meta.verbose_name)

    def get_jellyfin_api_key(self):
        from .provider_credentials import decrypt_saved_credential

        # Сохранённый ключ имеет приоритет. Старые настройки окружения продолжают работать.
        # Prefer the saved key, with the existing environment setting as a fallback.
        return decrypt_saved_credential(
            self.provider_credentials, "JELLYFIN_API_KEY"
        ) or os.environ.get(self.jellyfin_api_key_env, "").strip()


class MediaKind(models.TextChoices):
    MOVIE = "movie", _("Фильм")
    TV_SHOW = "tv_show", _("Сериал")
    SEASON = "season", _("Сезон")
    EPISODE = "episode", _("Эпизод")


class MediaItem(models.Model):
    # Внутренний UUID выдаётся при создании объекта и не зависит от источника данных.
    # The internal UUID is assigned at creation and is independent of the data source.
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(_("Тип"), max_length=10, choices=MediaKind.choices)

    added_at = models.DateTimeField(default=timezone.now, null=True, editable=False)

    def __str__(self):
        if not self._state.adding and self.kind in (MediaKind.MOVIE, MediaKind.TV_SHOW):
            media = getattr(self, self.kind, None)
            if media is not None:
                return str(media)
        label = self.get_kind_display() or self._meta.verbose_name
        return f"{label} ({self.pk})" if not self._state.adding else str(label)

    class Meta:
        verbose_name = _("Медиаобъект")
        verbose_name_plural = _("Медиаобъекты")
        indexes = [
            models.Index(fields=["kind", "-added_at"], name="catalog_media_recent_idx", condition=models.Q(added_at__isnull=False)),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind__in=MediaKind.values),
                name="catalog_media_item_valid_kind",
            ),
        ]


def validate_torrent_magnet(value):
    error = _("Укажите корректную magnet-ссылку BitTorrent.")
    if not value.startswith("magnet:?") or any(char.isspace() for char in value):
        raise ValidationError(error)
    parts = urlsplit(value)
    hashes = parse_qs(parts.query).get("xt", ())
    if parts.fragment or not any(re.fullmatch(
        r"urn:(?:btih:(?:[a-f0-9]{40}|[a-z2-7]{32})|btmh:1220[a-f0-9]{64})", value, re.IGNORECASE,
    ) for value in hashes):
        raise ValidationError(error)


class TorrentLink(models.Model):
    item = models.ForeignKey(MediaItem, on_delete=models.CASCADE, related_name="torrent_links", verbose_name=_("Медиаобъект"))
    page_url = models.URLField(
        _("Ссылка на страницу"), max_length=2000, blank=True, validators=[URLValidator(schemes=["http", "https"])],
    )
    torrent_url = models.URLField(
        _("Ссылка на торрент-файл"), max_length=2000, blank=True, validators=[URLValidator(schemes=["http", "https"])],
    )
    magnet_url = models.CharField(_("Magnet-ссылка"), max_length=4096, blank=True, validators=[validate_torrent_magnet])
    resolution = models.CharField(_("Разрешение видео"), max_length=40, blank=True)
    codec = models.CharField(_("Видеокодек"), max_length=40, blank=True)
    release_type = models.CharField(_("Тип релиза"), max_length=60, blank=True)
    comment = models.TextField(_("Комментарий"), max_length=2000, blank=True)

    class Meta:
        verbose_name = _("Торрент-ссылка")
        verbose_name_plural = _("Торрент-ссылки")
        ordering = ("-pk",)
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(page_url="", torrent_url="", magnet_url=""),
                name="catalog_torrent_link_has_url",
                violation_error_message=_("Укажите хотя бы одну ссылку."),
            ),
        ]


class UserRating(models.Model):
    item = models.ForeignKey(MediaItem, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    # Храним оценку в десятибалльной системе, чтобы смена шкалы не меняла исходное значение.
    # Store ratings on a ten-point scale so changing the display scale preserves the original value.
    value = models.DecimalField(max_digits=3, decimal_places=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "item"], name="catalog_user_rating_once"),
            models.CheckConstraint(
                condition=models.Q(value__gte=0, value__lte=10),
                name="catalog_user_rating_between_zero_and_ten",
            ),
        ]


class Movie(models.Model):
    item = models.OneToOneField(
        MediaItem, on_delete=models.CASCADE, primary_key=True, related_name="movie",
        verbose_name=_("Медиаобъект"),
    )

    class Meta:
        verbose_name = _("Фильм")
        verbose_name_plural = _("Фильмы")

    def __str__(self):
        return media_title(self)


class MediaComment(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    item = models.ForeignKey(MediaItem, on_delete=models.CASCADE, related_name="comments")
    text = models.TextField(max_length=5000)
    is_public = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["item", "user"], name="catalog_one_media_comment_per_user"),
        ]


class CatalogSortPreference(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    section = models.CharField(max_length=32)
    sort = models.CharField(max_length=255)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "section"], name="catalog_one_sort_preference_per_section"),
        ]


class CommentPreference(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    show_public_comments = models.BooleanField(default=False)


class RecentEpisodePreference(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    date_source = models.CharField(max_length=16, choices=RecentEpisodeDate.choices, blank=True)
    collapse_season_episodes = models.BooleanField(null=True)
    add_collapsed_seasons = models.BooleanField(default=False)
    hide_watched_episodes = models.BooleanField(default=True)
    hide_watched_movies = models.BooleanField(default=True)
    hide_watched_seasons = models.BooleanField(default=True)
    season_interval_minutes = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(RECENT_SEASON_INTERVAL_MAX)],
    )


class MovieProviderPreference(models.Model):
    movie = models.ForeignKey(Movie, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    providers_by_field = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "movie"], name="catalog_movie_provider_preference_once"),
        ]


class TVShow(models.Model):
    item = models.OneToOneField(
        MediaItem, on_delete=models.CASCADE, primary_key=True, related_name="tv_show",
        verbose_name=_("Медиаобъект"),
    )

    class Meta:
        verbose_name = _("Сериал")
        verbose_name_plural = _("Сериалы")

    def __str__(self):
        return media_title(self)


class SeriesProviderPreference(models.Model):
    show = models.ForeignKey(TVShow, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    providers_by_field = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "show"], name="catalog_series_provider_preference_once"),
        ]


def media_title(media, *, language=None, fallback=None):
    if media._state.adding:
        return str(media._meta.verbose_name)

    language = language or get_language()
    original_title = ""
    fallback_title = ""
    for card in media.provider_cards.all():
        original_title = original_title or card.original_title
        for entry in card.translations.all():
            if entry.title and entry.language == language:
                return entry.title
            fallback_title = fallback_title or entry.title

    if original_title or fallback_title:
        return original_title or fallback_title
    imdb_card = getattr(media.item, "imdb_card", None)
    if imdb_card:
        return imdb_card.localized_title(language)
    trakt = getattr(media.item, "trakt_card", None)
    jellyfin_card = next(iter(media.item.jellyfin_cards.all()), None)
    title = (jellyfin_card.title if jellyfin_card else "") or (trakt.title if trakt else "")
    return title or (fallback if fallback is not None else f"{media._meta.verbose_name} ({media.pk})")


class Season(models.Model):
    item = models.OneToOneField(
        MediaItem, on_delete=models.CASCADE, primary_key=True, related_name="season",
        verbose_name=_("Медиаобъект"),
    )
    show = models.ForeignKey(
        TVShow, on_delete=models.PROTECT, related_name="seasons", verbose_name=_("Сериал")
    )
    # Номер 0 допустим: его часто используют для спецвыпусков.
    # Season 0 is valid and is often used for specials.
    number = models.PositiveIntegerField(_("Номер сезона"))

    def __str__(self):
        if self.number is None:
            return str(self._meta.verbose_name)
        return gettext("Сезон %(number)s") % {"number": self.number}

    class Meta:
        verbose_name = _("Сезон")
        verbose_name_plural = _("Сезоны")
        constraints = [
            models.UniqueConstraint(
                fields=["show", "number"], name="catalog_season_unique_show_number"
            ),
        ]


class SeasonProviderPreference(models.Model):
    season = models.ForeignKey(Season, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    providers_by_field = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "season"], name="catalog_season_provider_preference_once"),
        ]


class Episode(models.Model):
    item = models.OneToOneField(
        MediaItem, on_delete=models.CASCADE, primary_key=True, related_name="episode",
        verbose_name=_("Медиаобъект"),
    )
    season = models.ForeignKey(
        Season, on_delete=models.PROTECT, related_name="episodes", verbose_name=_("Сезон")
    )
    number = models.PositiveIntegerField(_("Номер эпизода"))
    calendar_air_at = models.DateTimeField(null=True, editable=False)
    calendar_air_date = models.DateField(null=True, editable=False)

    def __str__(self):
        if self.number is None:
            return str(self._meta.verbose_name)
        return gettext("Эпизод %(number)s") % {"number": self.number}

    class Meta:
        verbose_name = _("Эпизод")
        verbose_name_plural = _("Эпизоды")
        constraints = [
            models.UniqueConstraint(
                fields=["season", "number"],
                name="catalog_episode_unique_season_number",
            ),
        ]


class EpisodeProviderPreference(models.Model):
    episode = models.ForeignKey(Episode, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    providers_by_field = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "episode"], name="catalog_episode_provider_preference_once"),
        ]


class TVShowProviderMetadata(models.Model):
    Provider = MetadataProvider

    class Status(models.TextChoices):
        RETURNING = "Returning Series", _("Продолжается")
        PLANNED = "Planned", _("Запланирован")
        IN_PRODUCTION = "In Production", _("В производстве")
        ENDED = "Ended", _("Завершён")
        CANCELED = "Canceled", _("Отменён")
        PILOT = "Pilot", _("Пилотный выпуск")

    show = models.ForeignKey(
        TVShow, on_delete=models.CASCADE, related_name="provider_cards",
        verbose_name=_("Сериал"),
    )
    provider = models.CharField(_("Провайдер"), max_length=20, choices=Provider.choices)
    external_id = models.CharField(_("Внешний ID"), max_length=64)
    metadata_loaded = models.BooleanField(default=False, editable=False)
    calendar_checked_at = models.DateTimeField(null=True, editable=False)
    imdb_id = models.CharField(_("IMDb ID"), max_length=20, blank=True)
    original_title = models.TextField(_("Оригинальное название"), blank=True)
    original_language = models.CharField(_("Язык оригинала"), max_length=16, blank=True)
    production_countries = models.JSONField(_("Страны производства"), default=list, blank=True, editable=False)
    # NULL отмечает старые карточки, где список мог содержать страны происхождения.
    # NULL marks older cards whose list could contain countries of origin.
    origin_countries = models.JSONField(_("Страны происхождения"), null=True, blank=True, editable=False)
    poster_url = models.URLField(_("Постер"), max_length=500, blank=True)
    poster_images = models.JSONField(_("Варианты постера"), default=list, blank=True, editable=False)
    landscape_images = models.JSONField(_("Горизонтальные изображения"), default=list, blank=True)
    excluded_landscape_urls = models.JSONField(default=list, blank=True, editable=False)
    logo_images = models.JSONField(_("Логотипы"), default=list, blank=True)
    excluded_logo_urls = models.JSONField(default=list, blank=True, editable=False)
    source_url = models.URLField(_("Источник данных"), max_length=500, blank=True)
    first_air_date = models.DateField(_("Дата премьеры"), null=True, blank=True)
    status = models.CharField(_("Статус сериала"), max_length=64, choices=Status.choices, blank=True)
    last_air_date = models.DateField(_("Дата последнего показа"), null=True, blank=True)
    season_count = models.PositiveIntegerField(_("Количество сезонов"), null=True, blank=True)
    episode_count = models.PositiveIntegerField(_("Количество эпизодов"), null=True, blank=True)
    vote_average = models.DecimalField(
        _("Рейтинг TMDB из 10"), max_digits=4, decimal_places=2, null=True, blank=True
    )
    vote_count = models.PositiveIntegerField(_("Голоса TMDB"), null=True, blank=True)

    video_records = models.JSONField(null=True, editable=False)

    class Meta:
        verbose_name = _("Карточка провайдера")
        verbose_name_plural = _("Карточки провайдеров")
        ordering = ("provider", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=["show", "provider"], name="catalog_tv_provider_one_card"
            ),
            models.UniqueConstraint(
                fields=["provider", "external_id"], name="catalog_tv_provider_external_id"
            ),
        ]

    def __str__(self):
        return f"{self.get_provider_display()} #{self.external_id}"


class TVShowProviderTranslation(models.Model):
    card = models.ForeignKey(
        TVShowProviderMetadata, on_delete=models.CASCADE, related_name="translations",
        verbose_name=_("Карточка провайдера"),
    )
    language = models.CharField(_("Язык метаданных"), max_length=2, choices=LANGUAGES)
    title = models.TextField(_("Название"), blank=True)
    overview = models.TextField(_("Описание"), blank=True)
    poster_path = models.TextField(_("Путь к постеру"), blank=True)
    # Названия жанров приходят на языке запроса, поэтому храним их вместе с переводом.
    # Genre names use the request language, so store them with the translation.
    genres = models.JSONField(_("Жанры"), default=list, blank=True)

    class Meta:
        verbose_name = _("Перевод карточки")
        verbose_name_plural = _("Переводы карточки")
        constraints = [
            models.UniqueConstraint(
                fields=["card", "language"], name="catalog_tv_provider_translation_language"
            ),
        ]

    def __str__(self):
        return self.title or self.get_language_display()


class SeasonProviderMetadata(models.Model):
    season = models.ForeignKey(
        Season, on_delete=models.CASCADE, related_name="provider_cards", verbose_name=_("Сезон")
    )
    provider = models.CharField(
        _("Провайдер"), max_length=20, choices=MetadataProvider.choices
    )
    external_id = models.CharField(_("Внешний ID"), max_length=64)
    metadata_loaded = models.BooleanField(default=False, editable=False)
    air_date = models.DateField(_("Дата премьеры"), null=True, blank=True)
    episode_count = models.PositiveIntegerField(_("Количество эпизодов"), null=True, blank=True)
    vote_average = models.DecimalField(
        _("Рейтинг TMDB из 10"), max_digits=4, decimal_places=2, null=True, blank=True,
    )
    poster_url = models.URLField(_("Постер"), max_length=500, blank=True)
    poster_images = models.JSONField(_("Варианты постера"), default=list, blank=True, editable=False)
    landscape_images = models.JSONField(_("Горизонтальные изображения"), default=list, blank=True)
    excluded_landscape_urls = models.JSONField(default=list, blank=True, editable=False)

    video_records = models.JSONField(null=True, editable=False)

    class Meta:
        verbose_name = _("Карточка провайдера")
        verbose_name_plural = _("Карточки провайдеров")
        constraints = [
            models.UniqueConstraint(
                fields=["season", "provider"], name="catalog_season_provider_one_card"
            ),
            models.UniqueConstraint(
                fields=["provider", "external_id"], name="catalog_season_provider_external_id"
            ),
        ]

    def __str__(self):
        return f"{self.get_provider_display()} #{self.external_id}"


class SeasonProviderTranslation(models.Model):
    card = models.ForeignKey(
        SeasonProviderMetadata, on_delete=models.CASCADE, related_name="translations",
        verbose_name=_("Карточка провайдера"),
    )
    language = models.CharField(_("Язык метаданных"), max_length=2, choices=LANGUAGES)
    title = models.TextField(_("Название"), blank=True)
    overview = models.TextField(_("Описание"), blank=True)
    poster_path = models.TextField(_("Постер"), blank=True)

    class Meta:
        verbose_name = _("Перевод карточки")
        verbose_name_plural = _("Переводы карточки")
        constraints = [
            models.UniqueConstraint(
                fields=["card", "language"], name="catalog_season_provider_translation_language"
            ),
        ]

    def __str__(self):
        return self.title or self.get_language_display()


class EpisodeProviderMetadata(models.Model):
    episode = models.ForeignKey(
        Episode, on_delete=models.CASCADE, related_name="provider_cards", verbose_name=_("Эпизод")
    )
    provider = models.CharField(
        _("Провайдер"), max_length=20, choices=MetadataProvider.choices
    )
    external_id = models.CharField(_("Внешний ID"), max_length=64)
    metadata_loaded = models.BooleanField(default=False, editable=False)
    imdb_id = models.CharField(_("IMDb ID"), max_length=20, blank=True)
    air_date = models.DateField(_("Дата премьеры"), null=True, blank=True)
    runtime = models.PositiveIntegerField(_("Длительность, мин"), null=True, blank=True)
    vote_average = models.DecimalField(
        _("Рейтинг TMDB из 10"), max_digits=4, decimal_places=2, null=True, blank=True,
    )
    still_path = models.TextField(_("Кадр эпизода"), blank=True)
    # NULL — галерею ещё не запрашивали, пустой список — TMDB не вернул кадров.
    # NULL means the gallery has not been requested, an empty list means TMDB returned no stills.
    gallery_still_paths = models.JSONField(null=True, editable=False)

    video_records = models.JSONField(null=True, editable=False)

    class Meta:
        verbose_name = _("Карточка провайдера")
        verbose_name_plural = _("Карточки провайдеров")
        constraints = [
            models.UniqueConstraint(
                fields=["episode", "provider"], name="catalog_episode_provider_one_card"
            ),
            models.UniqueConstraint(
                fields=["provider", "external_id"], name="catalog_episode_provider_external_id"
            ),
        ]

    def __str__(self):
        return f"{self.get_provider_display()} #{self.external_id}"


class EpisodeProviderTranslation(models.Model):
    card = models.ForeignKey(
        EpisodeProviderMetadata, on_delete=models.CASCADE, related_name="translations",
        verbose_name=_("Карточка провайдера"),
    )
    language = models.CharField(_("Язык метаданных"), max_length=2, choices=LANGUAGES)
    title = models.TextField(_("Название"), blank=True)
    overview = models.TextField(_("Описание"), blank=True)

    class Meta:
        verbose_name = _("Перевод карточки")
        verbose_name_plural = _("Переводы карточки")
        constraints = [
            models.UniqueConstraint(
                fields=["card", "language"], name="catalog_episode_provider_translation_language"
            ),
        ]

    def __str__(self):
        return self.title or self.get_language_display()


class MediaFranchise(models.Model):
    tvdb_id = models.PositiveBigIntegerField(primary_key=True)
    name = models.TextField()
    poster = models.URLField(max_length=500, blank=True)
    members = models.JSONField(default=list)


class MovieCollection(models.Model):
    tmdb_id = models.PositiveBigIntegerField(primary_key=True)
    snapshots = models.JSONField(default=dict)


class MovieCollectionFavorite(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    collection = models.ForeignKey(MovieCollection, on_delete=models.CASCADE, related_name="favorites")
    added_at = models.DateTimeField(_("Дата добавления"), auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "collection"], name="catalog_collection_favorite_once"),
        ]


class MediaFranchiseFavorite(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    franchise = models.ForeignKey(MediaFranchise, on_delete=models.CASCADE, related_name="favorites")
    added_at = models.DateTimeField(_("Дата добавления"), auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "franchise"], name="catalog_franchise_favorite_once"),
        ]


class MovieProviderMetadata(models.Model):
    movie = models.ForeignKey(
        Movie, on_delete=models.CASCADE, related_name="provider_cards", verbose_name=_("Фильм")
    )
    provider = models.CharField(_("Провайдер"), max_length=20, choices=MetadataProvider.choices)
    external_id = models.CharField(_("Внешний ID"), max_length=64)
    tmdb_collection_id = models.PositiveBigIntegerField(null=True, editable=False)
    metadata_loaded = models.BooleanField(default=False, editable=False)
    calendar_checked_at = models.DateTimeField(null=True, editable=False)
    imdb_id = models.CharField(_("IMDb ID"), max_length=20, blank=True)
    original_title = models.TextField(_("Оригинальное название"), blank=True)
    original_language = models.CharField(_("Язык оригинала"), max_length=16, blank=True)
    production_countries = models.JSONField(_("Страны производства"), default=list, blank=True, editable=False)
    # NULL отмечает старые карточки, где список мог содержать страны происхождения.
    # NULL marks older cards whose list could contain countries of origin.
    origin_countries = models.JSONField(_("Страны происхождения"), null=True, blank=True, editable=False)
    release_date = models.DateField(_("Дата премьеры"), null=True, blank=True)
    poster_url = models.URLField(_("Постер"), max_length=500, blank=True)
    landscape_images = models.JSONField(_("Горизонтальные изображения"), default=list, blank=True)
    excluded_landscape_urls = models.JSONField(default=list, blank=True, editable=False)
    logo_images = models.JSONField(_("Логотипы"), default=list, blank=True)
    excluded_logo_urls = models.JSONField(default=list, blank=True, editable=False)
    source_url = models.URLField(max_length=500, blank=True)
    runtime = models.PositiveIntegerField(_("Длительность, мин"), null=True, blank=True)
    budget = models.PositiveBigIntegerField(_("Бюджет"), null=True, blank=True)
    box_office = models.PositiveBigIntegerField(_("Кассовые сборы"), null=True, blank=True)
    vote_average = models.DecimalField(
        _("Рейтинг TMDB из 10"), max_digits=4, decimal_places=2, null=True, blank=True
    )
    vote_count = models.PositiveIntegerField(_("Голоса TMDB"), null=True, blank=True)

    video_records = models.JSONField(null=True, editable=False)

    class Meta:
        verbose_name = _("Карточка провайдера")
        verbose_name_plural = _("Карточки провайдеров")
        ordering = ("provider", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=["movie", "provider"], name="catalog_movie_provider_one_card"
            ),
            models.UniqueConstraint(
                fields=["provider", "external_id"], name="catalog_movie_provider_external_id"
            ),
        ]

    def __str__(self):
        return f"{self.get_provider_display()} #{self.external_id}"


class MovieProviderTranslation(models.Model):
    card = models.ForeignKey(
        MovieProviderMetadata, on_delete=models.CASCADE, related_name="translations",
        verbose_name=_("Карточка провайдера"),
    )
    language = models.CharField(_("Язык метаданных"), max_length=2, choices=LANGUAGES)
    title = models.TextField(_("Название"))
    overview = models.TextField(_("Описание"), blank=True)
    poster_path = models.TextField(_("Постер"), blank=True)
    genres = models.JSONField(_("Жанры"), default=list, blank=True)

    class Meta:
        verbose_name = _("Перевод карточки")
        verbose_name_plural = _("Переводы карточки")
        constraints = [
            models.UniqueConstraint(
                fields=["card", "language"], name="catalog_movie_provider_translation_language"
            ),
        ]

    def __str__(self):
        return self.title


class ProviderCardHistory(models.Model):
    item = models.ForeignKey(MediaItem, on_delete=models.CASCADE, related_name="provider_history")
    provider = models.CharField(max_length=20, choices=MetadataProvider.choices)
    external_id = models.CharField(max_length=64)
    archived_at = models.DateTimeField(auto_now_add=True)
    snapshot = models.JSONField(encoder=DjangoJSONEncoder)


class Person(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(_("Имя"), max_length=255)

    class Meta:
        verbose_name = _("Человек")
        verbose_name_plural = _("Люди")

    def __str__(self):
        return self.name


class PersonFavorite(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    person = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="favorites", verbose_name=_("Человек"))
    added_at = models.DateTimeField(_("Дата добавления"), auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "person"], name="catalog_person_favorite_once")]


class PersonFilmographyPreference(models.Model):
    person = models.ForeignKey(Person, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    provider = models.CharField(max_length=20, choices=MetadataProvider.choices)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "person"], name="catalog_person_filmography_preference_once"),
        ]


class PersonProviderMetadata(models.Model):
    person = models.ForeignKey(
        Person, on_delete=models.CASCADE, related_name="provider_cards", verbose_name=_("Человек")
    )
    provider = models.CharField(_("Провайдер"), max_length=20, choices=MetadataProvider.choices)
    external_id = models.CharField(_("Внешний ID"), max_length=64)
    imdb_id = models.CharField(_("IMDb ID"), max_length=20, blank=True)
    name = models.CharField(_("Имя"), max_length=255)
    photo_url = models.URLField(_("Фото"), max_length=500, blank=True)
    biographies = models.JSONField(default=dict, blank=True)
    filmography_loaded = models.BooleanField(default=False, editable=False)

    class Meta:
        verbose_name = _("Карточка человека у провайдера")
        verbose_name_plural = _("Карточки людей у провайдеров")
        constraints = [
            models.UniqueConstraint(fields=["person", "provider"], name="catalog_person_provider_one_card"),
            models.UniqueConstraint(fields=["provider", "external_id"], name="catalog_person_provider_external_id"),
        ]

    def __str__(self):
        return f"{self.name} · {self.get_provider_display()} #{self.external_id}"


class CastCredit(models.Model):
    person_card = models.ForeignKey(
        PersonProviderMetadata, on_delete=models.PROTECT, related_name="cast_credits",
        verbose_name=_("Карточка человека у провайдера"),
    )
    movie_card = models.ForeignKey(
        MovieProviderMetadata, on_delete=models.CASCADE, null=True, blank=True,
        related_name="cast_credits", verbose_name=_("Карточка фильма у провайдера"),
    )
    show_card = models.ForeignKey(
        TVShowProviderMetadata, on_delete=models.CASCADE, null=True, blank=True,
        related_name="cast_credits", verbose_name=_("Карточка сериала у провайдера"),
    )
    season_card = models.ForeignKey(
        SeasonProviderMetadata, on_delete=models.CASCADE, null=True, blank=True,
        related_name="cast_credits", verbose_name=_("Карточка сезона у провайдера"),
    )
    episode_card = models.ForeignKey(
        EpisodeProviderMetadata, on_delete=models.CASCADE, null=True, blank=True,
        related_name="cast_credits", verbose_name=_("Карточка эпизода у провайдера"),
    )
    job = models.CharField(_("Должность"), max_length=500, blank=True)
    department = models.CharField(_("Отдел"), max_length=255, blank=True)
    character = models.CharField(_("Персонаж"), max_length=500, blank=True)
    order = models.PositiveIntegerField(_("Порядок в титрах"), default=0)

    class Meta:
        verbose_name = _("Роль")
        verbose_name_plural = _("Роли")
        ordering = ("order", "pk")
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(movie_card__isnull=False, show_card__isnull=True, season_card__isnull=True, episode_card__isnull=True)
                    | models.Q(movie_card__isnull=True, show_card__isnull=False, season_card__isnull=True, episode_card__isnull=True)
                    | models.Q(movie_card__isnull=True, show_card__isnull=True, season_card__isnull=False, episode_card__isnull=True)
                    | models.Q(movie_card__isnull=True, show_card__isnull=True, season_card__isnull=True, episode_card__isnull=False)
                ),
                name="catalog_cast_credit_one_media_card",
            ),
            *[
                models.UniqueConstraint(
                    fields=[f"{owner}_card", "person_card", "character", "job", "department"],
                    name=f"catalog_{owner}_cast_credit_unique",
                )
                for owner in ("movie", "show", "season", "episode")
            ],
        ]

    def clean(self):
        super().clean()
        media_card = self.movie_card or self.show_card or self.season_card or self.episode_card
        if media_card and self.person_card_id and media_card.provider != self.person_card.provider:
            raise ValidationError(_("Карточки актёра и произведения должны быть от одного провайдера."))

    def __str__(self):
        role = self.character or self.job
        return f"{self.person_card.name} · {role}" if role else self.person_card.name


class Company(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(_("Название"), max_length=255)

    class Meta:
        verbose_name = _("Компания")
        verbose_name_plural = _("Компании")

    def __str__(self):
        return self.name


class CompanyProviderMetadata(models.Model):
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name="provider_cards",
                                verbose_name=_("Компания"))
    provider = models.CharField(_("Провайдер"), max_length=20, choices=MetadataProvider.choices)
    # В TMDB компании и телеканалы используют разные справочники внешних ID.
    # TMDB uses separate external ID namespaces for companies and networks.
    namespace = models.CharField(_("Справочник провайдера"), max_length=20)
    external_id = models.CharField(_("Внешний ID"), max_length=64)
    name = models.CharField(_("Название"), max_length=255)
    logo_url = models.URLField(_("Логотип"), max_length=500, blank=True)

    profile = models.JSONField(default=dict, blank=True, editable=False)
    discovered_works = models.JSONField(default=list, blank=True, editable=False)

    class Meta:
        verbose_name = _("Карточка компании")
        verbose_name_plural = _("Карточки компаний")
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "namespace", "external_id"], name="catalog_company_external_identity",
            ),
        ]

    def __str__(self):
        return self.name


class CompanyCredit(models.Model):
    class Role(models.TextChoices):
        PRODUCTION = "production", _("Производство")
        STUDIO = "studio", _("Студия")
        NETWORK = "network", _("Телеканал")
        DISTRIBUTOR = "distributor", _("Дистрибуция")
        SPECIAL_EFFECTS = "special_effects", _("Спецэффекты")
        ORIGINAL_NETWORK = "original_network", _("Первоначальный канал")
        LATEST_NETWORK = "latest_network", _("Последний канал")
        UNKNOWN = "unknown", _("Роль не указана")

    company_card = models.ForeignKey(CompanyProviderMetadata, on_delete=models.PROTECT, related_name="credits")
    movie_card = models.ForeignKey(MovieProviderMetadata, on_delete=models.CASCADE, null=True, related_name="company_credits")
    show_card = models.ForeignKey(TVShowProviderMetadata, on_delete=models.CASCADE, null=True, related_name="company_credits")
    role = models.CharField(_("Роль"), max_length=20, choices=Role.choices)

    source_type = models.CharField(max_length=255, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(movie_card__isnull=False, show_card__isnull=True)
                | models.Q(movie_card__isnull=True, show_card__isnull=False),
                name="catalog_company_credit_one_media_card",
            ),
            models.UniqueConstraint(fields=["movie_card", "company_card", "role"], name="catalog_company_movie_role"),
            models.UniqueConstraint(fields=["show_card", "company_card", "role"], name="catalog_company_show_role"),
        ]


class ViewingStatus(models.TextChoices):
    PLAN_WATCH = "plan_watch", _("Посмотреть")
    PLAN_REWATCH = "plan_rewatch", _("Пересмотреть")
    UNWATCHED = "unwatched", _("Не просмотрено")
    ACTIVE = "active", _("В процессе")
    COMPLETE = "complete", _("Просмотрено")
    CANCELLED = "cancelled", _("Просмотр прерван")
    ABANDONED = "abandoned", _("Бросил смотреть")
    REWATCHING = "rewatching", _("Пересматриваю")
    REWATCH_CANCELLED = "rew_cancel", _("Пересмотр отменён")
    NO_REWATCH = "no_rewatch", _("Пересмотр не планируется")
    CAUGHT_UP = "caught_up", _("Просмотрены все доступные эпизоды")


class ViewingAttempt(models.Model):
    class Result(models.TextChoices):
        ACTIVE = "active", _("В процессе")
        COMPLETE = "complete", _("Просмотрено")
        CANCELLED = "cancelled", _("Просмотр прерван")

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    item = models.ForeignKey(MediaItem, on_delete=models.CASCADE, related_name="viewing_attempts")
    trakt_history_id = models.PositiveBigIntegerField(null=True)
    manually_completed = models.BooleanField(default=False)
    parent = models.ForeignKey("self", null=True, on_delete=models.SET_NULL, related_name="parts")
    result = models.CharField(max_length=12, choices=Result.choices, default=Result.ACTIVE)
    is_rewatch = models.BooleanField(_("Повторный просмотр"), null=True, default=None)
    rewatch_episode_ids = models.JSONField(default=list)
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True)
    # Список сохраняется на старте: выход новой серии не меняет уже засчитанный просмотр.
    # Save the list at the start so newly released episodes cannot change a completed viewing.
    required_items = models.JSONField(default=list)

    @property
    def history_label(self):
        if self.is_rewatch and self.result == self.Result.CANCELLED:
            return ViewingStatus.REWATCH_CANCELLED.label
        if self.is_rewatch and self.result == self.Result.ACTIVE:
            return ViewingStatus.REWATCHING.label
        if self.is_rewatch and self.result == self.Result.COMPLETE:
            return _("Повторный просмотр")
        return self.get_result_display()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "trakt_history_id"], name="catalog_trakt_history_identity"),
            models.UniqueConstraint(
                fields=["user", "item"], condition=models.Q(result="active"),
                name="catalog_one_active_viewing",
            ),
        ]


class ViewingRatingPrompt(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    item = models.ForeignKey(MediaItem, on_delete=models.CASCADE)
    season = models.ForeignKey(Season, on_delete=models.SET_NULL, null=True)
    show = models.ForeignKey(TVShow, on_delete=models.SET_NULL, null=True)


class ViewingDecision(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    item = models.ForeignKey(MediaItem, on_delete=models.CASCADE)
    status = models.CharField(max_length=12, choices=[
        (status.value, status.label) for status in (ViewingStatus.ABANDONED, ViewingStatus.NO_REWATCH)
    ], blank=True)
    decided_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "item"], name="catalog_one_viewing_decision"),
        ]


class ViewingStatusChange(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    item = models.ForeignKey(MediaItem, on_delete=models.CASCADE, related_name="viewing_status_changes")
    previous = models.CharField(max_length=12, choices=ViewingStatus.choices)
    current = models.CharField(max_length=12, choices=ViewingStatus.choices)
    changed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.get_previous_display()} → {self.get_current_display()}"


class IMDbRating(models.Model):
    imdb_id = models.CharField(_("IMDb ID"), primary_key=True, max_length=20)
    average_rating = models.DecimalField(_("Рейтинг IMDb из 10"), max_digits=3, decimal_places=1)
    vote_count = models.PositiveBigIntegerField(_("Голоса IMDb"))
    imported_at = models.DateTimeField(_("Последний импорт IMDb"))


class IMDbCatalogCard(models.Model):
    imdb_id = models.CharField(_("IMDb ID"), primary_key=True, max_length=20)
    title = models.TextField(_("Название"))
    year = models.PositiveSmallIntegerField(_("Год"), null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    item = models.OneToOneField(MediaItem, on_delete=models.CASCADE, related_name="imdb_card", null=True)
    person = models.OneToOneField(Person, on_delete=models.CASCADE, related_name="imdb_card", null=True)

    def localized_title(self, language):
        return self.title_for_language(language) or self.title

    def title_for_language(self, language):
        language = (language or "").lower().split("-")[0]
        regions = {"ru": ("RU",), "uk": ("UA",), "en": ("US", "GB")}.get(language, ())
        aliases = [
            alias for alias in self.metadata.get("alternateTitles", [])
            if alias.get("title") and (
                alias.get("language") == language
                or (not alias.get("language") and alias.get("region") in regions)
            )
        ]
        # Предпочитаем название, которое IMDb показывает для нужного языка или региона.
        best = min(aliases, key=lambda alias: (
            "imdbDisplay" not in (alias.get("types") or "").split(","),
            alias.get("region") not in regions,
            alias.get("ordering") or 0,
        ), default=None)
        return best["title"] if best else None

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(item__isnull=False, person__isnull=True)
                | models.Q(item__isnull=True, person__isnull=False),
                name="catalog_imdb_card_one_owner",
            ),
        ]


class ViewingPriority(models.IntegerChoices):
    LOW = 1, _("Низкий")
    NORMAL = 2, _("Обычный")
    HIGH = 3, _("Высокий")


class ViewingPlan(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    item = models.ForeignKey(MediaItem, on_delete=models.CASCADE)
    status = models.CharField(max_length=12, choices=[
        (status.value, status.label) for status in (ViewingStatus.PLAN_WATCH, ViewingStatus.PLAN_REWATCH)
    ])
    added_at = models.DateTimeField(_("Дата добавления"), default=timezone.now, null=True, editable=False)

    priority = models.PositiveSmallIntegerField(
        _("Приоритет плана"), choices=ViewingPriority.choices, default=ViewingPriority.NORMAL,
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(priority__in=ViewingPriority.values), name="catalog_viewing_plan_valid_priority",
            ),
            models.UniqueConstraint(fields=["user", "item"], name="catalog_viewing_plan_once"),
            models.CheckConstraint(
                condition=models.Q(status__in=[ViewingStatus.PLAN_WATCH, ViewingStatus.PLAN_REWATCH]),
                name="catalog_viewing_plan_valid_status",
            ),
        ]


class MetacriticRating(models.Model):
    imdb_id = models.CharField(primary_key=True, max_length=20)
    score = models.PositiveSmallIntegerField(null=True)
    rotten_tomatoes_score = models.PositiveSmallIntegerField(null=True)
    checked_at = models.DateTimeField()


class JellyfinCard(models.Model):
    external_id = models.UUIDField(primary_key=True, editable=False)
    item = models.ForeignKey(MediaItem, on_delete=models.CASCADE, related_name="jellyfin_cards")
    title = models.TextField()
    year = models.PositiveSmallIntegerField(null=True)
    overview = models.TextField(blank=True)
    provider_ids = models.JSONField(default=dict)
    added_at = models.DateTimeField(default=timezone.now, null=True, editable=False)
    jellyfin_created_at = models.DateTimeField(null=True, editable=False)
    runtime_ticks = models.PositiveBigIntegerField(null=True, editable=False)


class JellyfinWebhookConnection(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, verbose_name=_("Аккаунт KinoVuzol"))
    profile_id = models.UUIDField(verbose_name=_("Профиль Jellyfin"))
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    playback = models.JSONField(default=dict, editable=False)
    playback_at = models.DateTimeField(null=True, editable=False)

    class Meta:
        verbose_name = _("Подключение webhook Jellyfin")
        verbose_name_plural = _("Подключения webhook Jellyfin")
        constraints = [
            models.UniqueConstraint(fields=["user", "profile_id"], name="catalog_jellyfin_webhook_connection_unique"),
        ]


class JellyfinWebhookLog(models.Model):
    received_at = models.DateTimeField(db_index=True)
    event = models.CharField(max_length=32, blank=True)
    item_type = models.CharField(max_length=16, blank=True)
    item_id = models.UUIDField(null=True)
    status_code = models.PositiveSmallIntegerField()


class JellyfinViewingSummary(models.Model):
    class LastPlayedSource(models.TextChoices):
        WEBHOOK = "webhook", _("Вебхук Jellyfin")
        API_IMPORT = "api_import", _("Импорт через API Jellyfin")

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    item = models.ForeignKey(MediaItem, on_delete=models.CASCADE)
    profile_id = models.UUIDField()
    played = models.BooleanField(default=False)
    play_count = models.PositiveIntegerField(default=0)
    last_played_at = models.DateTimeField(null=True)
    last_played_source = models.CharField(
        _("Источник даты просмотра"), max_length=10, choices=LastPlayedSource, blank=True, default="", editable=False,
    )
    position_ticks = models.PositiveBigIntegerField(default=0)
    position_source_id = models.UUIDField(null=True, editable=False)
    ignore_snapshot_through = models.DateTimeField(null=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "item", "profile_id"], name="catalog_jellyfin_viewing_unique"),
        ]


class FilmographyWork(models.Model):
    class Kind(models.TextChoices):
        MOVIE = "movie", _("Фильм")
        SHOW = "show", _("Сериал")
        EPISODE = "episode", _("Эпизод")

    provider = models.CharField(_("Провайдер"), max_length=20, choices=MetadataProvider.choices)
    kind = models.CharField(_("Тип"), max_length=10, choices=Kind.choices)
    external_id = models.CharField(_("Внешний ID"), max_length=64)
    title = models.CharField(_("Название"), max_length=500, blank=True)
    artwork = models.URLField(max_length=500, blank=True)
    titles = models.JSONField(_("Переводы названия"), default=dict, blank=True)
    year = models.PositiveSmallIntegerField(_("Год"), null=True, blank=True)
    release_date = models.DateField(_("Дата релиза"), null=True, blank=True)

    tmdb_vote_average = models.DecimalField(_("Рейтинг TMDB из 10"), max_digits=4, decimal_places=2, null=True, blank=True)
    tmdb_vote_count = models.PositiveIntegerField(_("Голоса TMDB"), null=True, blank=True)

    def localized_title(self, language):
        return self.titles.get(language) or self.titles.get("en") or self.title

    class Meta:
        verbose_name = _("Работа в фильмографии")
        verbose_name_plural = _("Работы в фильмографии")
        constraints = [
            models.UniqueConstraint(fields=("provider", "kind", "external_id"), name="catalog_filmography_work_unique"),
        ]


class FilmographyCredit(models.Model):
    person_card = models.ForeignKey(
        PersonProviderMetadata, on_delete=models.CASCADE, related_name="filmography_credits",
        verbose_name=_("Карточка человека у провайдера"),
    )
    work = models.ForeignKey(FilmographyWork, on_delete=models.CASCADE, verbose_name=_("Работа в фильмографии"))
    character = models.CharField(_("Персонаж"), max_length=500, blank=True)
    job = models.CharField(_("Должность"), max_length=500, blank=True)
    department = models.CharField(_("Отдел"), max_length=255, blank=True)

    class Meta:
        verbose_name = _("Запись фильмографии")
        verbose_name_plural = _("Записи фильмографии")
        constraints = [
            models.UniqueConstraint(
                fields=("person_card", "work", "character", "job", "department"),
                name="catalog_filmography_credit_unique",
            ),
        ]


class TraktCard(models.Model):
    item = models.OneToOneField(MediaItem, on_delete=models.CASCADE, related_name="trakt_card")
    trakt_id = models.PositiveBigIntegerField()
    kind = models.CharField(max_length=10, choices=MediaKind.choices)
    title = models.CharField(max_length=500)
    year = models.PositiveSmallIntegerField(null=True)
    provider_ids = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["kind", "trakt_id"], name="catalog_trakt_card_identity")]


class MediaList(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    key = models.CharField(max_length=100)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "key"], name="catalog_media_list_identity")]


class MediaListEntry(models.Model):
    media_list = models.ForeignKey(MediaList, on_delete=models.CASCADE, related_name="entries")
    item = models.ForeignKey(MediaItem, on_delete=models.CASCADE)
    rank = models.PositiveIntegerField(default=0)
    notes = models.TextField(blank=True)
    added_at = models.DateTimeField(_("Дата добавления"), default=timezone.now, null=True, editable=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["media_list", "item"], name="catalog_media_list_entry_identity")]

import csv
import fcntl
import gzip
import io
import shutil
from contextlib import closing
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from catalog.imdb_ids import normalize_imdb_id
from catalog.models import IMDbCatalogCard, IMDbRating, JellyfinCard, EpisodeProviderMetadata, MovieProviderMetadata, TVShowProviderMetadata


RATINGS_PATH = settings.BASE_DIR.parent / ".imdb-ratings.tsv.gz"
RATINGS_URL = "https://datasets.imdbws.com/title.ratings.tsv.gz"


class Command(BaseCommand):
    help = "Импортирует рейтинги из открытого набора IMDb для карточек с сохранённым IMDb ID."

    def add_arguments(self, parser):
        source = parser.add_mutually_exclusive_group()
        source.add_argument("--file", type=Path, help="Путь к локальному файлу title.ratings.tsv.gz.")
        source.add_argument("--refresh", action="store_true", help="Скачать свежий файл перед импортом.")

    def handle(self, *args, **options):
        with RATINGS_PATH.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.import_ratings(options["file"], refresh=options["refresh"])

    def import_ratings(self, source, *, refresh):
        ids = {
            imdb_id
            for model in (MovieProviderMetadata, TVShowProviderMetadata, EpisodeProviderMetadata)
            for imdb_id in model.objects.exclude(imdb_id="").order_by().values_list("imdb_id", flat=True).distinct()
            if normalize_imdb_id(imdb_id)
        }
        ids.update(IMDbCatalogCard.objects.filter(item__isnull=False).values_list("imdb_id", flat=True))
        ids.update(
            imdb_id for value in JellyfinCard.objects.values_list("provider_ids__imdb", flat=True).iterator()
            if (imdb_id := normalize_imdb_id(value))
        )
        imported_at = timezone.now()
        temporary_path = None
        try:
            if source is None and (refresh or not RATINGS_PATH.exists()):
                # Подменяем кэш только после проверки нового файла и записи оценок.
                with NamedTemporaryFile(dir=RATINGS_PATH.parent, prefix=".imdb-ratings-download-", delete=False) as temporary:
                    temporary_path = Path(temporary.name)
                    with closing(urlopen(RATINGS_URL, timeout=30)) as remote:
                        shutil.copyfileobj(remote, temporary)
                source = temporary_path
            rows = self.read_ratings(source or RATINGS_PATH, ids, imported_at)
            with transaction.atomic():
                IMDbRating.objects.bulk_create(
                    rows.values(), update_conflicts=True, unique_fields=["imdb_id"],
                    update_fields=["average_rating", "vote_count", "imported_at"], batch_size=1000,
                )
            if temporary_path is not None:
                temporary_path.replace(RATINGS_PATH)
        except (OSError, EOFError, ValueError, TypeError, InvalidOperation, csv.Error) as error:
            raise CommandError(f"Не удалось обновить рейтинги IMDb. {error}") from error
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        self.stdout.write(self.style.SUCCESS(f"Обновлено рейтингов IMDb: {len(rows)} из {len(ids)}."))

    @staticmethod
    def read_ratings(source, ids, imported_at):
        rows = {}
        # Читаем файл потоком и сохраняем в памяти только найденные в каталоге записи.
        with gzip.open(source, "rb") as compressed:
            with io.TextIOWrapper(compressed, encoding="utf-8", newline="") as content:
                reader = csv.DictReader(content, delimiter="\t")
                if reader.fieldnames != ["tconst", "averageRating", "numVotes"]:
                    raise ValueError("Неверные заголовки файла IMDb.")
                for row in reader:
                    imdb_id = row["tconst"]
                    if imdb_id not in ids:
                        continue
                    rating = Decimal(row["averageRating"])
                    votes = int(row["numVotes"])
                    if not rating.is_finite() or not 1 <= rating <= 10 or not 0 <= votes <= 9223372036854775807:
                        raise ValueError(f"Некорректные данные рейтинга IMDb для {imdb_id}.")
                    rows[imdb_id] = IMDbRating(
                        imdb_id=imdb_id, average_rating=rating, vote_count=votes, imported_at=imported_at,
                    )
        return rows

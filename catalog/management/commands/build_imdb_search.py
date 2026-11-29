import csv
import fcntl
import gzip
import io
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

from django.core.management.base import BaseCommand, CommandError

from catalog.imdb_catalog import INDEX_PATH, TITLE_TYPES


class Command(BaseCommand):
    help = "Готовит локальный индекс поиска IMDb из официальных некоммерческих наборов."

    def add_arguments(self, parser):
        parser.add_argument("--directory", type=Path, help="Каталог с загруженными файлами IMDb.")

    def handle(self, *args, **options):
        lock_path = INDEX_PATH.with_suffix(".lock")
        with lock_path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise CommandError("Индекс IMDb уже обновляется.") from error
            self.build_index(options["directory"])

    def build_index(self, directory):
        with NamedTemporaryFile(dir=INDEX_PATH.parent, prefix=".imdb-search-build-", delete=False) as temporary:
            path = Path(temporary.name)
        try:
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("""CREATE TABLE entry (
                    id TEXT PRIMARY KEY, kind TEXT, name TEXT, original TEXT, year INTEGER,
                    parent TEXT, season INTEGER, number INTEGER, details TEXT
                ) WITHOUT ROWID""")
                db.execute("""CREATE TABLE title_alias (
                    entry_id TEXT, ordering INTEGER, title TEXT, region TEXT, language TEXT,
                    types TEXT, attributes TEXT, original INTEGER,
                    PRIMARY KEY(entry_id, ordering)
                ) WITHOUT ROWID""")
                db.execute("CREATE TABLE search_title (entry_id TEXT, title TEXT)")
                db.execute("CREATE TEMP TABLE localized_title (entry_id TEXT, title TEXT, PRIMARY KEY(entry_id, title)) WITHOUT ROWID")
                supported = set().union(*TITLE_TYPES.values())
                self.stdout.write("IMDb: названия")
                db.executemany("INSERT INTO entry VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, ?)", (
                    (row["tconst"], row["titleType"], row["primaryTitle"], row["originalTitle"],
                     int(row["startYear"]) if row["startYear"].isdigit() else None,
                     self.details(row, "isAdult", "endYear", "runtimeMinutes", "genres"))
                    for row in self.rows("title.basics", directory)
                    if row["titleType"] in supported and row["isAdult"] == "0"
                ))
                self.stdout.write("IMDb: эпизоды")
                db.executemany("UPDATE entry SET parent=?, season=?, number=? WHERE id=?", (
                    (row["parentTconst"], self.number(row["seasonNumber"]), self.number(row["episodeNumber"]), row["tconst"])
                    for row in self.rows("title.episode", directory)
                ))
                self.stdout.write("IMDb: имена")
                db.executemany("INSERT INTO entry VALUES (?, 'person', ?, '', NULL, NULL, NULL, NULL, ?)", (
                    (row["nconst"], row["primaryName"],
                     self.details(row, "birthYear", "deathYear", "primaryProfession", "knownForTitles"))
                    for row in self.rows("name.basics", directory)
                ))
                self.stdout.write("IMDb: поисковый индекс")
                # Храним поисковые варианты только для фильмов и сериалов.
                title_types = (*TITLE_TYPES["movie"], *TITLE_TYPES["tvshow"])
                placeholders = ", ".join("?" for title_type in title_types)
                db.create_function("casefold", 1, str.casefold, deterministic=True)
                for field in ("name", "original"):
                    db.execute(
                        f"INSERT OR IGNORE INTO localized_title SELECT id, casefold({field}) "
                        f"FROM entry WHERE kind IN ({placeholders})", title_types,
                    )
                self.stdout.write("IMDb: варианты названий")
                db.executemany(
                    "INSERT OR IGNORE INTO title_alias SELECT id, ?, ?, ?, ?, ?, ?, ? FROM entry WHERE id = ?",
                    ((row["ordering"], row["title"], self.optional(row["region"]),
                      self.optional(row["language"]), self.optional(row["types"]),
                      self.optional(row["attributes"]), self.number(row["isOriginalTitle"]), row["titleId"])
                     for row in self.rows("title.akas", directory)),
                )
                db.execute(
                    f"""INSERT OR IGNORE INTO localized_title
                        SELECT entry_id, casefold(title) FROM title_alias
                        JOIN entry ON entry.id = title_alias.entry_id WHERE kind IN ({placeholders})
                        AND (language IN ('ru', 'uk', 'en') OR
                            (language IS NULL AND region IN ('RU', 'UA', 'US', 'GB')))""",
                    title_types,
                )
                db.execute("INSERT INTO search_title SELECT entry_id, title FROM localized_title")
                db.execute("""CREATE VIRTUAL TABLE title_trigram USING fts5(
                    title, content='search_title', tokenize='trigram case_sensitive 1', columnsize=0
                )""")
                db.execute("INSERT INTO title_trigram(title_trigram) VALUES ('rebuild')")
            # Атомарно подменяем индекс только после успешной сборки всех файлов.
            path.replace(INDEX_PATH)
        except (OSError, EOFError, KeyError, ValueError, sqlite3.Error, csv.Error) as error:
            raise CommandError(str(error)) from error
        finally:
            path.unlink(missing_ok=True)

    @staticmethod
    def optional(value):
        return None if value == r"\N" else value

    @staticmethod
    def number(value):
        return int(value) if value.isdigit() else None

    @classmethod
    def details(cls, row, *keys):
        # Порядок полей в наборе фиксирован. Не дублируем имена полей для каждой строки SQLite.
        return json.dumps([cls.optional(row[key]) for key in keys], ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def rows(name, directory):
        filename = f"{name}.tsv.gz"
        source = (directory / filename).open("rb") if directory else urlopen(
            f"https://datasets.imdbws.com/{filename}", timeout=120,
        )
        with closing(source), gzip.GzipFile(fileobj=source) as compressed:
            with io.TextIOWrapper(compressed, encoding="utf-8", newline="") as content:
                yield from csv.DictReader(content, delimiter="\t", quoting=csv.QUOTE_NONE)

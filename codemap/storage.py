import re
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from pydantic import TypeAdapter

from codemap.chunking import physical_lines as physical_lines, source_chunks
from codemap.repository import MARKDOWN_SUFFIXES, SourceFile


BASE_CLASS = re.compile(r"^[ \t]*class[ \t]+[^\W\d]\w*\([ \t]*([^\W\d]\w*)", re.MULTILINE)
CHUNK_FORMAT = 1
SEARCH_LIMIT = 8


@dataclass(frozen=True)
class Snapshot:
    repository: str
    sha: str
    paths: list[str]
    selected_file: SourceFile | None


@dataclass(frozen=True)
class SnapshotSummary:
    repository: str
    sha: str
    active: bool


@dataclass(frozen=True)
class SearchChunk:
    id: int
    path: str
    start_line: int
    end_line: int
    text: str


@dataclass(frozen=True)
class SourceRange:
    path: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class HistoryEntry:
    id: int
    question: str
    answer: str | None
    sources: list[SourceRange]


@dataclass(frozen=True)
class MapGroup:
    name: str
    description: str
    sources: list[SourceRange]


SOURCE_RANGES = TypeAdapter(list[SourceRange])
MAP_GROUPS = TypeAdapter(list[MapGroup])


class StaleSnapshot(Exception):
    pass


def search_terms(text: str) -> str:
    # Index both whole identifiers and the words inside names such as IntParamType.
    separated = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    return f"{text} {separated}" if separated != text else text


def index_files(connection: sqlite3.Connection, files: Iterable[SourceFile]) -> None:
    connection.executemany(
        "INSERT INTO source_chunk (path, start_line, end_line, source, terms) VALUES (?, ?, ?, ?, ?)",
        (
            (file.path, start, end, text, search_terms(text))
            for file in files
            for start, end, text in source_chunks(file.path, file.text)
        ),
    )


def connect(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def initialize(database: Path) -> None:
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(database)) as connection, connection:
        connection.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS snapshot (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                repository TEXT NOT NULL,
                sha TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS source_file (
                snapshot_id INTEGER NOT NULL REFERENCES snapshot(id) ON DELETE CASCADE,
                path TEXT NOT NULL,
                source TEXT NOT NULL,
                PRIMARY KEY (snapshot_id, path)
            );
            CREATE TABLE IF NOT EXISTS snapshot_archive (
                id INTEGER PRIMARY KEY,
                repository TEXT NOT NULL,
                sha TEXT NOT NULL,
                UNIQUE (repository, sha)
            );
            CREATE TABLE IF NOT EXISTS archived_source (
                archive_id INTEGER NOT NULL REFERENCES snapshot_archive(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                path TEXT NOT NULL,
                source TEXT NOT NULL,
                PRIMARY KEY (archive_id, path)
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS source_chunk USING fts5(
                path UNINDEXED,
                start_line UNINDEXED,
                end_line UNINDEXED,
                source UNINDEXED,
                terms
            );
            CREATE TABLE IF NOT EXISTS source_chunk_format (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                version INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS question_history (
                id INTEGER PRIMARY KEY,
                repository TEXT NOT NULL,
                sha TEXT NOT NULL,
                question TEXT NOT NULL,
                answer TEXT,
                sources TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS history_by_snapshot ON question_history(repository, sha, id);
            CREATE TABLE IF NOT EXISTS repository_map (
                repository TEXT NOT NULL,
                sha TEXT NOT NULL,
                groups TEXT NOT NULL,
                PRIMARY KEY (repository, sha)
            );
        """)
        version = connection.execute("SELECT version FROM source_chunk_format WHERE id = 1").fetchone()
        if version != (CHUNK_FORMAT,) or connection.execute("SELECT 1 FROM source_chunk LIMIT 1").fetchone() is None:
            connection.execute("DELETE FROM source_chunk")
            files = connection.execute("SELECT path, source FROM source_file WHERE snapshot_id = 1 ORDER BY rowid")
            index_files(connection, (SourceFile(*row) for row in files))
            connection.execute("INSERT OR REPLACE INTO source_chunk_format (id, version) VALUES (1, ?)", (CHUNK_FORMAT,))


def _active_identity(connection: sqlite3.Connection) -> tuple[str, str] | None:
    return connection.execute("SELECT repository, sha FROM snapshot WHERE id = 1").fetchone()


def require_snapshot(connection: sqlite3.Connection, repository: str, sha: str) -> None:
    if _active_identity(connection) != (repository, sha):
        raise StaleSnapshot


def check_snapshot(database: Path, repository: str, sha: str) -> None:
    with closing(connect(database)) as connection:
        require_snapshot(connection, repository, sha)


def save_question(
    database: Path, repository: str, sha: str, question: str, answer: str | None, sources: list[SourceRange],
) -> None:
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        require_snapshot(connection, repository, sha)
        connection.execute("""
            INSERT INTO question_history (repository, sha, question, answer, sources)
            VALUES (?, ?, ?, ?, ?)
            """, (repository, sha, question, answer, SOURCE_RANGES.dump_json(sources).decode("utf-8")))


def question_history(database: Path, repository: str, sha: str) -> list[HistoryEntry]:
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN")
        require_snapshot(connection, repository, sha)
        return [
            HistoryEntry(id, question, answer, SOURCE_RANGES.validate_json(sources))
            for id, question, answer, sources in connection.execute("""
                SELECT id, question, answer, sources FROM question_history
                WHERE repository = ? AND sha = ? ORDER BY id
                """, (repository, sha))
        ]


def read_map(connection: sqlite3.Connection, repository: str, sha: str) -> list[MapGroup] | None:
    row = connection.execute(
        "SELECT groups FROM repository_map WHERE repository = ? AND sha = ?", (repository, sha),
    ).fetchone()
    return MAP_GROUPS.validate_json(row[0]) if row else None


def saved_map(database: Path, repository: str, sha: str) -> list[MapGroup] | None:
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN")
        require_snapshot(connection, repository, sha)
        return read_map(connection, repository, sha)


def save_map(database: Path, repository: str, sha: str, groups: list[MapGroup]) -> list[MapGroup]:
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        require_snapshot(connection, repository, sha)
        existing = read_map(connection, repository, sha)
        if existing is not None:
            return existing
        connection.execute(
            "INSERT INTO repository_map (repository, sha, groups) VALUES (?, ?, ?)",
            (repository, sha, MAP_GROUPS.dump_json(groups).decode("utf-8")),
        )
        return groups


def matching_chunks(connection: sqlite3.Connection, query: str, limit: int) -> list[SearchChunk]:
    return [
        SearchChunk(*row)
        for row in connection.execute("""
            SELECT rowid, path, start_line, end_line, source
            FROM source_chunk
            WHERE source_chunk MATCH ?
            ORDER BY bm25(source_chunk), rowid
            LIMIT ?
            """, (query, limit))
    ]


def search_snapshot(
    database: Path, repository: str, sha: str, query: str, *, limit: int = SEARCH_LIMIT, include_bases: bool = True,
) -> list[SearchChunk]:
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN")
        require_snapshot(connection, repository, sha)
        if not query:
            return []
        chunks = matching_chunks(connection, query, limit)
        if not include_bases:
            return chunks
        # Include inherited implementations when the best hit only configures a base class.
        bases = dict.fromkeys(
            name for chunk in chunks[:3] if chunk.path.lower().endswith(".py")
            for name in BASE_CLASS.findall(chunk.text) if name not in {"object", "type"}
        )
        if not bases:
            return chunks
        definitions = " OR ".join(f'"class {name}"' for name in list(bases)[:4])
        linked = matching_chunks(connection, definitions, 3)
        ranked = dict.fromkeys([*chunks[:4], *linked, *chunks[4:]])
        return list(ranked)[:limit]


def snapshot_paths(database: Path, repository: str, sha: str) -> list[str]:
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN")
        require_snapshot(connection, repository, sha)
        return [row[0] for row in connection.execute("SELECT DISTINCT path FROM source_chunk ORDER BY path")]


def chunks_for_paths(
    database: Path, repository: str, sha: str, paths: list[str], per_path: int,
) -> list[SearchChunk]:
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN")
        require_snapshot(connection, repository, sha)
        return [
            SearchChunk(*row)
            for path in paths
            for row in connection.execute("""
                SELECT rowid, path, start_line, end_line, source
                FROM source_chunk WHERE path = ? ORDER BY rowid LIMIT ?
                """, (path, per_path))
        ]


def all_search_chunks(database: Path, repository: str, sha: str) -> list[SearchChunk]:
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN")
        require_snapshot(connection, repository, sha)
        return [SearchChunk(*row) for row in connection.execute("""
            SELECT rowid, path, start_line, end_line, source FROM source_chunk ORDER BY rowid
            """)]


def map_chunks(database: Path, repository: str, sha: str) -> list[SearchChunk]:
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN")
        require_snapshot(connection, repository, sha)
        opening = [
            SearchChunk(*row)
            for row in connection.execute("""
                SELECT rowid, path, start_line, end_line, source
                FROM source_chunk
                WHERE rowid IN (SELECT MIN(rowid) FROM source_chunk GROUP BY path)
                ORDER BY CASE
                    WHEN lower(path) = 'pyproject.toml' THEN 1
                    WHEN lower(path) GLOB '*test*.py' THEN 2
                    WHEN lower(path) GLOB '*.py' THEN 0
                    ELSE 3
                END, length(path), path
                LIMIT 10
                """)
        ]
        opening_ids = {chunk.id for chunk in opening}
        definitions = {}
        for row in connection.execute("""
            SELECT rowid, path, start_line, end_line, source
            FROM source_chunk
            WHERE source_chunk MATCH '"def" OR "class"' AND lower(path) GLOB '*.py'
            ORDER BY bm25(source_chunk), rowid
            LIMIT 32
            """):
            chunk = SearchChunk(*row)
            if chunk.id not in opening_ids:
                definitions.setdefault(chunk.path, chunk)
        candidates = [*opening, *list(definitions.values())[:4]]

    excerpts = []
    for chunk in candidates:
        excerpt = []
        remaining = 1200
        for line in chunk.text.split("\n"):
            line = line[:180] + ("…" if len(line) > 180 else "")
            if len(line) > remaining:
                break
            excerpt.append(line)
            remaining -= len(line) + 1
        if any(line.strip() for line in excerpt):
            end_line = chunk.start_line + len(excerpt) - 1
            excerpts.append(SearchChunk(chunk.id, chunk.path, chunk.start_line, end_line, "\n".join(excerpt)))
    return excerpts


def active_snapshot(database: Path, selected_path: str | None = None) -> Snapshot | None:
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN")
        identity = _active_identity(connection)
        if identity is None:
            return None
        rows = connection.execute("SELECT path FROM source_file WHERE snapshot_id = 1 ORDER BY path")
        paths = [row[0] for row in rows]
        selected_file = None
        if paths:
            if selected_path not in paths:
                selected_path = next(
                    (path for path in paths if "/" not in path and path.partition(".")[0].lower() == "readme"),
                    None,
                )
            if selected_path is None:
                selected_path = next((path for path in paths if path.lower().endswith(".py")), paths[0])
            (source,) = connection.execute(
                "SELECT source FROM source_file WHERE snapshot_id = 1 AND path = ?", (selected_path,)
            ).fetchone()
            selected_file = SourceFile(selected_path, source)
        return Snapshot(*identity, paths=paths, selected_file=selected_file)


def snapshot_python_files(database: Path, repository: str, sha: str) -> list[SourceFile]:
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN")
        require_snapshot(connection, repository, sha)
        return [SourceFile(*row) for row in connection.execute("""
            SELECT path, source FROM source_file
            WHERE snapshot_id = 1 AND lower(path) GLOB '*.py'
            ORDER BY path
            """)]


def list_snapshots(database: Path) -> list[SnapshotSummary]:
    with closing(connect(database)) as connection:
        return [
            SnapshotSummary(repository, sha, bool(active))
            for repository, sha, active, _ in connection.execute("""
                SELECT repository, sha, 1 AS active, id FROM snapshot
                UNION ALL
                SELECT repository, sha, 0, id FROM snapshot_archive
                ORDER BY active DESC, id DESC
                """)
        ]


def _new_markdown_files(files: list[SourceFile], saved_paths: Iterable[tuple[str]]) -> list[SourceFile]:
    saved = {path for (path,) in saved_paths}
    return [file for file in files if PurePosixPath(file.path).suffix.lower() in MARKDOWN_SUFFIXES and file.path not in saved]


def _extend_active_markdown(connection: sqlite3.Connection, files: list[SourceFile]) -> None:
    missing = _new_markdown_files(files, connection.execute("SELECT path FROM source_file WHERE snapshot_id = 1"))
    if missing:
        connection.executemany(
            "INSERT INTO source_file (snapshot_id, path, source) VALUES (1, ?, ?)",
            ((file.path, file.text) for file in missing),
        )
        index_files(connection, missing)


def cache_snapshot(database: Path, repository: str, sha: str, files: list[SourceFile]) -> None:
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if _active_identity(connection) == (repository, sha):
            _extend_active_markdown(connection, files)
            return
        archive = connection.execute("""
            INSERT INTO snapshot_archive (repository, sha) VALUES (?, ?)
            ON CONFLICT (repository, sha) DO NOTHING RETURNING id
            """, (repository, sha)).fetchone()
        position = 0
        if archive is None:
            archive = connection.execute(
                "SELECT id FROM snapshot_archive WHERE repository = ? AND sha = ?", (repository, sha),
            ).fetchone()
            files = _new_markdown_files(files, connection.execute(
                "SELECT path FROM archived_source WHERE archive_id = ?", archive,
            ))
            if not files:
                return
            (position,) = connection.execute(
                "SELECT COALESCE(MAX(position) + 1, 0) FROM archived_source WHERE archive_id = ?", archive,
            ).fetchone()
        connection.executemany(
            "INSERT INTO archived_source (archive_id, position, path, source) VALUES (?, ?, ?, ?)",
            ((archive[0], index, file.path, file.text) for index, file in enumerate(files, position)),
        )


def _replace_active_snapshot(
    connection: sqlite3.Connection, identity: tuple[str, str], files: list[SourceFile],
    active: tuple[str, str] | None,
) -> None:
    if active is not None:
        connection.execute("DELETE FROM snapshot_archive WHERE repository = ? AND sha = ?", active)
        archive_id = connection.execute(
            "INSERT INTO snapshot_archive (repository, sha) VALUES (?, ?)", active,
        ).lastrowid
        # Preserve file order so FTS row IDs and tie-breaking are stable when reopening the snapshot.
        connection.execute("""
            INSERT INTO archived_source (archive_id, position, path, source)
            SELECT ?, rowid, path, source FROM source_file WHERE snapshot_id = 1
            """, (archive_id,))
    connection.execute("DELETE FROM source_chunk")
    connection.execute("DELETE FROM snapshot WHERE id = 1")
    connection.execute("INSERT INTO snapshot (id, repository, sha) VALUES (1, ?, ?)", identity)
    connection.executemany(
        "INSERT INTO source_file (snapshot_id, path, source) VALUES (1, ?, ?)",
        ((file.path, file.text) for file in files),
    )
    index_files(connection, files)
    connection.execute("DELETE FROM snapshot_archive WHERE repository = ? AND sha = ?", identity)


def save_snapshot(database: Path, repository: str, sha: str, files: list[SourceFile]) -> None:
    identity = (repository, sha)
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        active = _active_identity(connection)
        if active != identity:
            _replace_active_snapshot(connection, identity, files, active)
        else:
            _extend_active_markdown(connection, files)


def activate_snapshot(database: Path, repository: str, sha: str) -> None:
    identity = (repository, sha)
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        active = _active_identity(connection)
        if active == identity:
            return
        archive = connection.execute(
            "SELECT id FROM snapshot_archive WHERE repository = ? AND sha = ?", identity,
        ).fetchone()
        if archive is None:
            raise StaleSnapshot
        files = [
            SourceFile(*row) for row in connection.execute("""
                SELECT path, source FROM archived_source WHERE archive_id = ? ORDER BY position
                """, archive)
        ]
        _replace_active_snapshot(connection, identity, files, active)


def delete_archived_snapshot(database: Path, repository: str, sha: str) -> None:
    identity = (repository, sha)
    with closing(connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        removed = connection.execute("DELETE FROM snapshot_archive WHERE repository = ? AND sha = ?", identity)
        if removed.rowcount == 0:
            raise StaleSnapshot
        connection.execute("DELETE FROM question_history WHERE repository = ? AND sha = ?", identity)
        connection.execute("DELETE FROM repository_map WHERE repository = ? AND sha = ?", identity)

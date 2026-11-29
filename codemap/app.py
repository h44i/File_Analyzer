import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, Form, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, StringConstraints, ValidationError
from pygments.lexers.python import PythonLexer
from pygments.token import Comment, Keyword, Name, Number, Operator, String
from starlette.concurrency import run_in_threadpool

from codemap import dependencies, guide, import_jobs, qa, repository, search, storage

PACKAGE = Path(__file__).resolve().parent
DEFAULT_DATABASE = PACKAGE.parent / "data" / "codemap.sqlite3"
PYTHON_SYNTAX_CLASSES = {
    Keyword: "syntax-keyword",
    Operator.Word: "syntax-keyword",
    Name.Function: "syntax-function",
    Name.Builtin: "syntax-function",
    Name.Class: "syntax-function",
    Number: "syntax-number",
    String: "syntax-string",
    Comment: "syntax-comment",
}


@dataclass
class Directory:
    folders: dict[str, "Directory"] = field(default_factory=dict)
    files: list[tuple[str, str]] = field(default_factory=list)


class SnapshotIdentity(BaseModel):
    repository: str = Field(min_length=3, max_length=140)
    sha: str = Field(pattern=r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


class QuestionRequest(SnapshotIdentity):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=qa.QUESTION_LIMIT)]
    retrieval_mode: Literal["text", "semantic", "hybrid", "graph"] = "semantic"


class SearchRequest(SnapshotIdentity):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=qa.QUESTION_LIMIT)]
    mode: Literal["text", "semantic", "hybrid", "graph"] = "semantic"


class ImportRequest(BaseModel):
    url: str = Field(max_length=300)


class AnswerSource(BaseModel):
    path: str
    start_line: int
    end_line: int
    github_url: str
    file_url: str


class QuestionResponse(BaseModel):
    answer: str | None = None
    sources: list[AnswerSource] = Field(default_factory=list)


class HistoryItem(QuestionResponse):
    id: int
    question: str


class MapGroupResponse(BaseModel):
    name: str
    description: str
    sources: list[AnswerSource]


class RepositoryMapResponse(BaseModel):
    groups: list[MapGroupResponse]


class SearchHit(AnswerSource):
    text: str
    fragments: list[tuple[str | None, str]]


class SearchResponse(BaseModel):
    hits: list[SearchHit]
    semantic_available: bool
    mode_used: str
    fallback: bool


class GuideItemResponse(BaseModel):
    source: AnswerSource
    description: str | None


class GuideResponse(BaseModel):
    entry_points: list[GuideItemResponse]
    central_modules: list[GuideItemResponse]
    reading_order: list[GuideItemResponse]


class ImportNode(BaseModel):
    path: str
    file_url: str
    rank: float


class ImportGraphResponse(BaseModel):
    nodes: list[ImportNode]
    edges: list[dependencies.ImportEdge]


def build_tree(snapshot: storage.Snapshot) -> Directory:
    root = Directory()
    for path in snapshot.paths:
        *directories, filename = path.split("/")
        parent = root
        for name in directories:
            if name not in parent.folders:
                parent.folders[name] = Directory()
            parent = parent.folders[name]
        parent.files.append((filename, path))
    return root


def python_fragments(source: str) -> Iterator[tuple[str | None, str]]:
    # Tokenize without the lexer's whitespace preprocessing so the displayed lines stay exact.
    for _, token_type, fragment in PythonLexer().get_tokens_unprocessed(source):
        while token_type and token_type not in PYTHON_SYNTAX_CLASSES:
            token_type = token_type.parent
        yield PYTHON_SYNTAX_CLASSES.get(token_type), fragment


def highlighted_lines(request: Request, snapshot: storage.Snapshot, line_count: int) -> tuple[int, int] | None:
    query = request.query_params
    if (
        query.get("repository") != snapshot.repository or query.get("sha") != snapshot.sha
        or snapshot.selected_file is None or query.get("file") != snapshot.selected_file.path
    ):
        return None
    try:
        start = int(query.get("start_line", ""))
        end = int(query.get("end_line", ""))
    except ValueError:
        return None
    return (start, end) if 1 <= start <= end <= line_count else None


def verified_sources(
    citations: list[qa.ModelCitation], by_id: dict[int, storage.SearchChunk],
) -> list[storage.SourceRange]:
    sources = []
    for citation in citations:
        chunk = by_id.get(citation.chunk_id)
        start, end = citation.start_line, citation.end_line
        if chunk is None or not chunk.start_line <= start <= end <= chunk.end_line:
            return []
        sources.append(storage.SourceRange(chunk.path, start, end))
    return list(dict.fromkeys(sources))


def source_links(
    request: Request, snapshot: SnapshotIdentity, ranges: list[storage.SourceRange],
) -> list[AnswerSource]:
    sources = []
    index_url = request.url_for("index")
    for source in ranges:
        path, start, end = source.path, source.start_line, source.end_line
        file_url = index_url.include_query_params(
            file=path, repository=snapshot.repository, sha=snapshot.sha, start_line=start, end_line=end,
        )
        sources.append(AnswerSource(
            path=path,
            start_line=start,
            end_line=end,
            github_url=repository.file_url(snapshot.repository, snapshot.sha, path, (start, end)),
            file_url=str(file_url),
        ))
    return sources


@contextmanager
def snapshot_errors() -> Iterator[None]:
    try:
        yield
    except storage.StaleSnapshot as error:
        raise HTTPException(409, "Снимок изменился. Обновите страницу.") from error
    except qa.ModelUnavailable as error:
        raise HTTPException(
            503, error.reason or "Ollama недоступна. Проверьте, что сервер запущен и модель установлена.",
        ) from error
    except qa.InvalidModelResponse as error:
        raise HTTPException(502, "Модель вернула ответ в неожиданном формате. Повторите запрос.") from error
    except (sqlite3.Error, ValidationError) as error:
        raise HTTPException(503, "Не удалось получить или сохранить результат в SQLite. Повторите запрос.") from error


PLANNED_CHUNK_LIMIT = 10
PLANNED_PATH_CHUNKS = 3


def planned_chunks(database: Path, question: QuestionRequest, found: list[storage.SearchChunk]) -> list[storage.SearchChunk]:
    """Дополняет обычный поиск файлами и словами, которые выбрала модель по списку файлов проекта."""
    paths = storage.snapshot_paths(database, question.repository, question.sha)
    try:
        plan = qa.plan_search(question.question, paths)
    except (qa.ModelUnavailable, qa.InvalidModelResponse):
        return found  # планирование необязательно: ошибка ключа или сети всё равно проявится при ответе
    known = set(paths)
    chosen = [path for path in dict.fromkeys(plan.paths) if path in known]
    by_path = storage.chunks_for_paths(database, question.repository, question.sha, chosen, PLANNED_PATH_CHUNKS)
    words = qa.search_query(" ".join(plan.keywords))
    by_words = (
        storage.search_snapshot(database, question.repository, question.sha, words, limit=4, include_bases=False)
        if words else []
    )
    return list(dict.fromkeys([*found[:3], *by_path, *by_words, *found[3:]]))[:PLANNED_CHUNK_LIMIT]


def question_steps(request: Request, question: QuestionRequest, database: Path) -> Iterator[str | QuestionResponse]:
    answer = None
    sources = []
    with snapshot_errors():
        yield "searching"
        chunks = search.retrieve(
            database, question.repository, question.sha, question.question, mode=question.retrieval_mode,
        ).hits
        if qa.planning_enabled():
            chunks = planned_chunks(database, question, chunks)
        if chunks:
            yield "generating"
            result = qa.ask_ollama(question.question, chunks)
            yield "verifying"
            if result is not None and result.answer and result.answer.strip():
                sources = verified_sources(result.citations, {chunk.id: chunk for chunk in chunks})
                if sources:
                    answer = qa.answer_text(result.answer, result.citations)
        storage.save_question(database, question.repository, question.sha, question.question, answer, sources)
    yield QuestionResponse(answer=answer, sources=source_links(request, question, sources))


def answer_question(request: Request, question: QuestionRequest, database: Path) -> QuestionResponse:
    return next(step for step in question_steps(request, question, database) if isinstance(step, QuestionResponse))


def question_stream(request: Request, question: QuestionRequest, database: Path) -> Iterator[str]:
    def event(kind: str, data: dict) -> str:
        return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    try:
        for step in question_steps(request, question, database):
            if isinstance(step, QuestionResponse):
                yield event("done", step.model_dump())
            else:
                yield event("stage", {"stage": step})
    except HTTPException as error:
        yield event("error", {"message": error.detail})


def build_repository_map(database: Path, snapshot: SnapshotIdentity) -> list[storage.MapGroup]:
    existing = storage.saved_map(database, snapshot.repository, snapshot.sha)
    if existing is not None:
        return existing
    chunks = storage.map_chunks(database, snapshot.repository, snapshot.sha)
    if not chunks:
        raise HTTPException(422, "В снимке нет фрагментов, по которым можно построить карту.")
    result = qa.map_ollama(chunks)
    by_id = {chunk.id: chunk for chunk in chunks}
    groups = []
    for group in result.groups:
        sources = verified_sources(group.citations, by_id)
        if not sources:
            raise HTTPException(502, "Не удалось проверить источники карты. Повторите построение.")
        groups.append(storage.MapGroup(group.name, group.description, sources))
    return storage.save_map(database, snapshot.repository, snapshot.sha, groups)


def map_response(
    request: Request, snapshot: SnapshotIdentity, groups: list[storage.MapGroup],
) -> RepositoryMapResponse:
    return RepositoryMapResponse(groups=[
        MapGroupResponse(
            name=group.name, description=group.description, sources=source_links(request, snapshot, group.sources),
        )
        for group in groups
    ])


def guide_items(
    request: Request, snapshot: SnapshotIdentity, items: list[guide.GuideItem],
) -> list[GuideItemResponse]:
    ranges = [storage.SourceRange(item.path, item.start_line, item.end_line) for item in items]
    return [GuideItemResponse(source=source, description=item.description)
            for item, source in zip(items, source_links(request, snapshot, ranges), strict=True)]


def create_app(database: Path = DEFAULT_DATABASE) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        await run_in_threadpool(storage.initialize, database)
        jobs = application.state.import_jobs = import_jobs.ImportJobs(database)
        try:
            yield
        finally:
            await run_in_threadpool(jobs.close)

    app = FastAPI(title="CodeMap", lifespan=lifespan)
    static_files = PACKAGE / "static"
    asset_revision = sha256(b"".join(
        asset.read_bytes() for asset in sorted(static_files.iterdir()) if asset.suffix in {".css", ".js", ".mjs"}
    )).hexdigest()[:12]
    app.mount("/static", StaticFiles(directory=static_files), name="static")
    templates = Jinja2Templates(directory=PACKAGE / "templates")

    def workspace_context(request: Request, *, url: str = "", message: str = "") -> dict:
        query = request.query_params
        requested_path = query.get("file")
        snapshot = storage.active_snapshot(database, requested_path)
        if ("repository" in query or "sha" in query) and (
            snapshot is None or query.get("repository") != snapshot.repository or query.get("sha") != snapshot.sha
        ):
            raise HTTPException(409, "Снимок изменился. Обновите страницу.")
        selected_file = snapshot.selected_file if snapshot else None
        import_action = request.url_for("import_snapshot")
        mobile_view = "tree"
        source_text = ""
        source_fragments = None
        line_numbers = ""
        selected_lines = None
        github_url = None
        if selected_file:
            source_text = selected_file.text.replace("\r\n", "\n").replace("\r", "\n")
            if source_text:
                line_count = len(storage.physical_lines(source_text))
                line_numbers = "\n".join(map(str, range(1, line_count + 1)))
                selected_lines = highlighted_lines(request, snapshot, line_count)
                if selected_file.path.lower().endswith(".py"):
                    source_fragments = list(python_fragments(source_text))
            github_url = repository.file_url(snapshot.repository, snapshot.sha, selected_file.path, selected_lines)
            if requested_path == selected_file.path:
                mobile_view = "tree" if request.query_params.get("view") == "tree" else "file"
                import_action = import_action.include_query_params(file=selected_file.path, view=mobile_view)
        tree = build_tree(snapshot) if snapshot else None
        catalog = storage.list_snapshots(database)
        snapshot_data = {"repository": snapshot.repository, "sha": snapshot.sha, "paths": snapshot.paths} if snapshot else None
        view = {
            "snapshot": snapshot_data,
            "tree": tree,
            "selected": {"path": selected_file.path, "fragments": source_fragments or [[None, source_text]],
                         "numbers": line_numbers, "range": selected_lines, "github_url": github_url} if selected_file else None,
            "mobileView": mobile_view,
            "catalog": catalog,
            "limits": {"files": repository.MAX_FILES, "bytes": repository.MAX_BYTES, "lines": repository.MAX_LINES},
            "initialImport": {"url": url, "message": message},
            "urls": {
                "index": str(request.url_for("index")), "workspace": str(request.url_for("workspace_view")),
                "jobs": str(request.url_for("start_background_import")),
                "open": str(request.url_for("open_snapshot_json")),
                "remove": str(request.url_for("delete_saved_snapshot")),
                "ask": str(request.url_for("stream_question")), "history": str(request.url_for("get_question_history")),
                "map": str(request.url_for("get_repository_map")), "guide": str(request.url_for("get_guide")),
                "search": str(request.url_for("search_snapshot")), "graph": str(request.url_for("get_import_graph")),
                "graphModule": str(request.url_for("static", path="import-graph.mjs").include_query_params(v=asset_revision)),
            },
        }
        return {
                "workspace_data": jsonable_encoder(view),
                "snapshot": snapshot,
                "asset_revision": asset_revision,
                "tree": tree,
                "selected_file": selected_file,
                "source_text": source_text,
                "source_fragments": source_fragments,
                "line_numbers": line_numbers,
                "selected_lines": selected_lines,
                "github_url": github_url,
                "mobile_view": mobile_view,
                "index_url": request.url_for("index"),
                "import_action": import_action,
                "start_import_url": request.url_for("start_background_import"),
                "open_snapshot_url": request.url_for("open_snapshot"),
                "catalog": catalog,
                "question_action": request.url_for("question"),
                "question_stream_url": request.url_for("stream_question"),
                "history_url": request.url_for("get_question_history"),
                "map_url": request.url_for("get_repository_map"),
                "graph_url": request.url_for("get_import_graph"),
                "search_url": request.url_for("search_snapshot"),
                "guide_url": request.url_for("get_guide"),
                "semantic_enabled": bool(os.getenv("CODEMAP_EMBEDDING_MODEL", "").strip()),
                "url": url,
                "message": message,
                "max_files": repository.MAX_FILES,
                "max_size_mib": repository.MAX_BYTES // 1_000_000,
                "max_lines": repository.MAX_LINES,
        }

    def render(request: Request, *, url: str = "", message: str = "", status: int = 200):
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context=workspace_context(request, url=url, message=message),
            status_code=status,
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        return render(request)

    @app.get("/workspace")
    def workspace_view(request: Request, response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        return workspace_context(request)["workspace_data"]

    @app.post("/question", response_model=QuestionResponse)
    async def question(request: Request, payload: QuestionRequest) -> QuestionResponse:
        return await run_in_threadpool(answer_question, request, payload, database)

    @app.post("/question/stream", response_class=StreamingResponse)
    def stream_question(request: Request, payload: QuestionRequest) -> StreamingResponse:
        return StreamingResponse(
            question_stream(request, payload, database), media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.get("/question/history", response_model=list[HistoryItem])
    def get_question_history(
        request: Request, response: Response, snapshot: Annotated[SnapshotIdentity, Query()],
    ) -> list[HistoryItem]:
        response.headers["Cache-Control"] = "no-store"
        with snapshot_errors():
            entries = storage.question_history(database, snapshot.repository, snapshot.sha)
        return [
            HistoryItem(
                id=entry.id, question=entry.question, answer=entry.answer,
                sources=source_links(request, snapshot, entry.sources),
            )
            for entry in entries
        ]

    @app.get("/search", response_model=SearchResponse)
    def search_snapshot(
        request: Request, response: Response, query: Annotated[SearchRequest, Query()],
    ) -> SearchResponse:
        response.headers["Cache-Control"] = "no-store"
        with snapshot_errors():
            retrieval = search.retrieve(database, query.repository, query.sha, query.query, mode=query.mode)
            chunks = retrieval.hits
            storage.check_snapshot(database, query.repository, query.sha)
        ranges = [storage.SourceRange(chunk.path, chunk.start_line, chunk.end_line) for chunk in chunks]
        sources = source_links(request, query, ranges)
        return SearchResponse(
            hits=[SearchHit(**source.model_dump(), text=chunk.text, fragments=(
                list(python_fragments(chunk.text)) if chunk.path.lower().endswith(".py") else [(None, chunk.text)]
            ))
                  for source, chunk in zip(sources, chunks, strict=True)],
            semantic_available=bool(os.getenv("CODEMAP_EMBEDDING_MODEL", "").strip()),
            mode_used=retrieval.mode_used, fallback=retrieval.fallback,
        )

    @app.get("/guide", response_model=GuideResponse)
    def get_guide(
        request: Request, response: Response, snapshot: Annotated[SnapshotIdentity, Query()],
    ) -> GuideResponse:
        response.headers["Cache-Control"] = "no-store"
        with snapshot_errors():
            files = storage.snapshot_python_files(database, snapshot.repository, snapshot.sha)
        result = guide.build_guide(files, dependencies.import_edges(files))
        return GuideResponse(
            entry_points=guide_items(request, snapshot, result.entry_points),
            central_modules=guide_items(request, snapshot, result.central_modules),
            reading_order=guide_items(request, snapshot, result.reading_order),
        )

    @app.get("/map", response_model=RepositoryMapResponse)
    def get_repository_map(
        request: Request, response: Response, snapshot: Annotated[SnapshotIdentity, Query()],
    ) -> RepositoryMapResponse:
        response.headers["Cache-Control"] = "no-store"
        with snapshot_errors():
            groups = storage.saved_map(database, snapshot.repository, snapshot.sha)
        return map_response(request, snapshot, groups or [])

    @app.post("/map", response_model=RepositoryMapResponse)
    def generate_repository_map(request: Request, snapshot: SnapshotIdentity) -> RepositoryMapResponse:
        with snapshot_errors():
            groups = build_repository_map(database, snapshot)
        return map_response(request, snapshot, groups)

    @app.get("/map/import-graph", response_model=ImportGraphResponse)
    def get_import_graph(
        request: Request, response: Response, snapshot: Annotated[SnapshotIdentity, Query()],
    ) -> ImportGraphResponse:
        response.headers["Cache-Control"] = "no-store"
        with snapshot_errors():
            files = storage.snapshot_python_files(database, snapshot.repository, snapshot.sha)
        index_url = request.url_for("index")
        edges = dependencies.import_edges(files)
        outgoing = {file.path: set() for file in files}
        for edge in edges:
            outgoing[edge.source].add(edge.target)
        ranks = dependencies.pagerank(outgoing)
        return ImportGraphResponse(
            nodes=[
                ImportNode(path=file.path, file_url=str(index_url.include_query_params(
                    file=file.path, repository=snapshot.repository, sha=snapshot.sha,
                )), rank=ranks[file.path])
                for file in files
            ],
            edges=edges,
        )

    @app.post("/import", response_class=HTMLResponse)
    def import_snapshot(request: Request, url: Annotated[str, Form()] = ""):
        try:
            remote = repository.Repository(name=url)
        except ValidationError as error:
            return render(request, url=url, message=error.errors()[0]["msg"], status=422)

        try:
            sha, files = import_jobs.load_snapshot(remote)
            storage.save_snapshot(database, remote.name, sha, files)
        except repository.ImportFailure as error:
            return render(request, url=url, message=str(error), status=error.status_code)
        except sqlite3.Error:
            return render(request, url=url, message="Не удалось сохранить снимок в SQLite. Повторите импорт.", status=503)
        return RedirectResponse(request.url_for("index"), status_code=303)

    @app.post("/import/jobs", status_code=202)
    def start_background_import(request: Request, response: Response, payload: ImportRequest) -> import_jobs.ImportJob:
        try:
            remote = repository.Repository(name=payload.url)
            job = request.app.state.import_jobs.start(remote)
        except ValidationError as error:
            raise HTTPException(422, error.errors()[0]["msg"]) from error
        except repository.ImportFailure as error:
            raise HTTPException(error.status_code, str(error)) from error
        response.headers["Location"] = str(request.url_for("background_import_status", job_id=job.id))
        response.headers["Cache-Control"] = "no-store"
        return job

    @app.get("/import/jobs/{job_id}")
    def background_import_status(request: Request, response: Response, job_id: str) -> import_jobs.ImportJob:
        job = request.app.state.import_jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "Задача импорта недоступна. Повторите импорт.")
        response.headers["Cache-Control"] = "no-store"
        return job

    @app.post("/snapshots/open")
    def open_snapshot(request: Request, snapshot: Annotated[SnapshotIdentity, Form()]):
        with snapshot_errors():
            storage.activate_snapshot(database, snapshot.repository, snapshot.sha)
        return RedirectResponse(request.url_for("index"), status_code=303)

    @app.post("/workspace/open")
    def open_snapshot_json(request: Request, response: Response, snapshot: SnapshotIdentity) -> dict:
        with snapshot_errors():
            storage.activate_snapshot(database, snapshot.repository, snapshot.sha)
        response.headers["Cache-Control"] = "no-store"
        return workspace_context(request)["workspace_data"]

    @app.delete("/snapshots", status_code=204)
    def delete_saved_snapshot(snapshot: Annotated[SnapshotIdentity, Query()]) -> Response:
        with snapshot_errors():
            storage.delete_archived_snapshot(database, snapshot.repository, snapshot.sha)
        return Response(status_code=204)

    return app


app = create_app()

import json
from collections import Counter
from app.services.result_guidance import album_guidance, track_guidance, needs_review
from app.services.review_assistant import analysis_data, evidence_for, review_progress, next_pending, album_comparison
from app.services.review_reasons import REASONS
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import quote
from uuid import uuid4

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, Depends
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import case, delete, func, select, update
from sqlalchemy.orm import selectinload

from app.config import REPORT_ROOT, UPLOAD_ROOT
from app.database import Base, SessionLocal, engine
from app.migrations import initialize_database
from app.services.queue import enqueue_paths
from app.services.files import contains_flac
from app.services.file_workflow import check_pending_transfer, check_active_jobs, lock_file_operations, FileOperationError
from app.models import AnalysisJob, AnalysisSource, Release, Track, ReleaseOperation, FileTransfer, TrashEntry, ReviewEvent, FileTask, ReconcileScan
from app.services.verdicts import recalculate_release_status, effective_track_status_sql
from app.services.settings import workflow_settings
from app.services.batch import BatchDiscoveryError, discover_releases
from app.services.importer import import_report
from app.presentation import configure_templates
from app.services.sources import seed_analysis_sources
from app.version import APP_NAME, APP_VERSION, APP_REVISION
from app.security import security_middleware, check_csrf, require_admin_configured, router as security_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.services.locks import process_lock
    with process_lock("web"):
        initialize_database(engine)
        seed_analysis_sources()
        require_admin_configured()
        yield


app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    lifespan=lifespan,
    dependencies=[Depends(check_csrf)],
)

app.middleware("http")(security_middleware)
app.include_router(security_router)

app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = configure_templates(Jinja2Templates(directory="app/templates"))

@app.exception_handler(StarletteHTTPException)
async def explain_http_error(request: Request, exc: StarletteHTTPException):
    if "text/html" in request.headers.get("accept", ""):
        return templates.TemplateResponse(request=request, name="error.html", status_code=exc.status_code,
                                          context={"error": exc.detail, "status_code": exc.status_code})
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)


ALLOWED_UPLOAD_EXTENSIONS = {
    ".flac",
    ".cue",
    ".log",
    ".jpg",
    ".jpeg",
    ".png",
    ".txt",
    ".m3u",
    ".m3u8",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def resolve_source_directory(source_id: int, relative_path: str) -> tuple[AnalysisSource, Path]:
    with SessionLocal() as session:
        source = session.get(AnalysisSource, source_id)
        if source is None or not source.enabled:
            raise HTTPException(status_code=404, detail="Analysis source not found")
        session.expunge(source)

    root = Path(source.path).resolve()
    candidate = (root / relative_path).resolve()

    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail="Path is outside the authorized source root",
        ) from exc

    if not candidate.is_dir():
        raise HTTPException(status_code=404, detail="Directory not found")

    return source, candidate

def safe_upload_path(filename: str) -> Path:
    normalized = filename.replace("\\", "/")
    candidate = PurePosixPath(normalized)

    if candidate.is_absolute() or PureWindowsPath(normalized).drive or ".." in candidate.parts or ":" in normalized or "\x00" in normalized:
        raise HTTPException(status_code=400, detail="Unsafe upload path")

    parts = tuple(
        part for part in candidate.parts
        if part not in ("", ".")
    )

    if not parts:
        raise HTTPException(status_code=400, detail="Invalid upload filename")

    return Path(*parts)


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    with SessionLocal() as session:
        releases = session.scalars(
            select(Release).order_by(Release.id.desc())
        ).all()

        release_counters = {
            "total": len(releases),
            "pass": sum(r.status == "PASS" for r in releases),
            "quarantine": sum(r.status == "QUARANTINE" for r in releases),
            "rejected": sum(r.status == "REJECTED" for r in releases),
        }

        effective_status = effective_track_status_sql()
        track_row = session.execute(
            select(
                func.count(Track.id),
                func.sum(case((Track.status == "PASS", 1), else_=0)),
                func.sum(case((Track.status == "QUARANTINE", 1), else_=0)),
                func.sum(case((Track.status == "REJECTED", 1), else_=0)),
                func.sum(
                    case(
                        (
                            (effective_status == "QUARANTINE"),
                            1,
                        ),
                        else_=0,
                    )
                ),
                func.sum(
                    case((Track.human_review == "APPROVED", 1), else_=0)
                ),
                func.sum(
                    case((Track.human_review == "REJECTED", 1), else_=0)
                ),
                func.sum(case((Track.integrity_ok == 0, 1), else_=0)),
                func.sum(case((effective_status == "PASS", 1), else_=0)),
                func.sum(case((effective_status == "REJECTED", 1), else_=0)),
                func.sum(case(((effective_status == "PASS") & (Track.status == "PASS"), 1), else_=0)),
            )
        ).one()

        track_counters = {
            "total": int(track_row[0] or 0),
            "pass": int(track_row[1] or 0),
            "quarantine": int(track_row[2] or 0),
            "rejected": int(track_row[3] or 0),
            "pending_review": int(track_row[4] or 0),
            "approved": int(track_row[5] or 0),
            "human_rejected": int(track_row[6] or 0),
            "integrity_failures": int(track_row[7] or 0),
            "accepted": int(track_row[8] or 0),
            "current_rejected": int(track_row[9] or 0),
            "accepted_automatic": int(track_row[10] or 0),
        }

        job_counters = {
            status: count
            for status, count in session.execute(
                select(AnalysisJob.status, func.count(AnalysisJob.id))
                .where((AnalysisJob.hidden.is_(False) | AnalysisJob.status.not_in(CLEARABLE_JOBS)))
                .group_by(AnalysisJob.status)
            )
        }

        track_counters["pass_pct"] = (
            round(
                track_counters["pass"]
                / track_counters["total"]
                * 100,
                1,
            )
            if track_counters["total"]
            else 0
        )

        track_counters["accepted_manual"] = track_counters["accepted"] - track_counters["accepted_automatic"]
        track_counters["accepted_pct"] = round(track_counters["accepted"] / track_counters["total"] * 100, 1) if track_counters["total"] else 0

        attention_releases = [
            release for release in releases
            if release.status in {"QUARANTINE", "REJECTED"}
        ][:6]

        active_priority = case(
            (AnalysisJob.status == "ANALYZING", 0),
            else_=1,
        )
        active_jobs = session.scalars(
            select(AnalysisJob)
            .where(AnalysisJob.status.in_({"ANALYZING", "QUEUED", "ROUTING"}))
            .order_by(active_priority, AnalysisJob.id)
            .limit(10)
        ).all()

        background_count=session.scalar(select(func.count()).select_from(FileTask).where(FileTask.state.in_({"QUEUED","RUNNING"})))
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "releases": releases,
                "worker_health": __import__("app.health", fromlist=["worker_status"]).worker_status(),
                "background_count":background_count,
                "release_counters": release_counters,
                "track_counters": track_counters,
                "job_counters": job_counters,
                "attention_releases": attention_releases,
                "active_jobs": active_jobs,
                "has_active_jobs": bool(
                    background_count
                    or job_counters.get("ANALYZING", 0)
                    or job_counters.get("QUEUED", 0)
                    or job_counters.get("ROUTING", 0)
                ),
            },
        )


CLEARABLE_JOBS = ("COMPLETED", "CANCELLED")


@app.get("/analyses", response_class=HTMLResponse)
def analyses(request: Request, history: bool = False, page: int = 1):
    page = max(1, page)
    with SessionLocal() as session:
        statement = select(AnalysisJob).order_by(AnalysisJob.id.desc())
        if history:
            statement = statement.offset((page - 1) * 50).limit(51)
        else:
            statement = statement.where(
                AnalysisJob.hidden.is_(False) | AnalysisJob.status.not_in(CLEARABLE_JOBS)
            )
        jobs = session.scalars(statement).all()
        has_next = history and len(jobs) > 50
        if history:
            jobs = jobs[:50]

        release_links = dict(session.execute(select(Release.source_path, Release.id)).all())
        for path, release_id in session.execute(select(ReleaseOperation.source_path, ReleaseOperation.release_id).order_by(ReleaseOperation.id)):
            release_links.setdefault(path, release_id)

        job_groups = {
            status: [
                job for job in jobs
                if job.status == status
            ]
            for status in (
                "ANALYZING",
                "QUEUED",
                "ROUTING",
                "CANCELLED",
                "PAUSED",
                "FAILED",
                "COMPLETED",
            )
        }

        has_active_jobs = bool(
            job_groups["ANALYZING"]
            or job_groups["QUEUED"]
            or job_groups["ROUTING"]
        )

        return templates.TemplateResponse(
            request=request,
            name="analyses.html",
            context={
                "job_groups": job_groups,
                "history": history, "page": page, "has_next": has_next,
                "jobs": jobs,
                "release_links": release_links,
                "has_active_jobs": has_active_jobs,
            },
        )


@app.get("/releases", response_class=HTMLResponse)
def releases_page(request: Request, q: str = "", status: str = "", page: int = 1, reason: str = ""):
    from app.services.review_reasons import REASONS
    if reason and reason not in REASONS:
        raise HTTPException(status_code=400,detail="Invalid review reason")
    if status not in {"", "PASS", "QUARANTINE", "REJECTED"}:
        raise HTTPException(status_code=400, detail="Invalid release status")
    statement = select(Release)
    if q.strip():
        statement = statement.where(Release.title.icontains(q.strip(), autoescape=True))
    if status:
        statement = statement.where(Release.status == status)
    if reason:
        statement=statement.where(Release.tracks.any(Track.review_reason==reason))
    with SessionLocal() as session:
        total = session.scalar(select(func.count()).select_from(statement.subquery()))
        pages = max(1, (total + 49) // 50)
        page = min(max(1, page), pages)
        releases = session.scalars(statement.order_by(Release.id.desc()).offset((page - 1) * 50).limit(50)).all()
    return templates.TemplateResponse(request=request, name="releases.html", context={
        "reason":reason,"reasons":REASONS,"releases": releases, "query": q, "status": status, "page": page, "pages": pages, "total": total,
    })


@app.post("/analyses/{job_id}/retry")
def retry_analysis(job_id: int):
    with SessionLocal() as session:
        lock_file_operations(session)
        job = session.get(AnalysisJob, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Analysis not found")
        if job.status not in {"FAILED", "CANCELLED"}:
            raise HTTPException(status_code=409, detail="Only failed or cancelled analyses can be retried")
        if not Path(job.source_path).is_dir():
            raise HTTPException(status_code=409, detail="Source directory no longer exists")
        try:
            check_active_jobs(session, Path(job.source_path))
            if job.release_id:
                check_pending_transfer(session, job.release_id)
        except FileOperationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        job.status = "QUEUED"
        job.hidden = False
        job.attempts = 0
        job.next_run_at = None
        job.cancel_requested = False
        job.progress = job.progress_total = 0
        job.started_at = job.finished_at = None
        job.error = None
        session.commit()
    return RedirectResponse("/analyses", status_code=303)


@app.post("/analyses/clear/{status}")
def clear_analysis_history(status: str):
    normalized = status.upper()

    if normalized != "ALL" and normalized not in CLEARABLE_JOBS:
        raise HTTPException(
            status_code=400,
            detail="Only completed or cancelled jobs can be cleared",
        )

    statuses = CLEARABLE_JOBS if normalized == "ALL" else (normalized,)
    with SessionLocal() as session:
        session.execute(
            update(AnalysisJob)
            .where(AnalysisJob.status.in_(statuses)).values(hidden=True)
        )
        session.commit()

    return RedirectResponse("/analyses", status_code=303)


@app.get("/analyses/new", response_class=HTMLResponse)
def new_analysis(
    request: Request,
    source: int | None = None,
    path: str = "",
    q: str = "",
):
    with SessionLocal() as session:
        sources = list(
            session.scalars(
                select(AnalysisSource)
                .where(AnalysisSource.enabled.is_(True))
                .order_by(AnalysisSource.name, AnalysisSource.id)
            ).all()
        )

    current_source = None
    current = None
    directories = []
    parent_path = None
    total_directories = 0
    query = q.strip()

    if sources:
        source_id = source if any(item.id == source for item in sources) else sources[0].id
        current_source, current = resolve_source_directory(source_id, path)
        root_path = Path(current_source.path).resolve()
        relative_current = current.relative_to(root_path)

        if relative_current != Path("."):
            parent = relative_current.parent
            parent_path = "" if parent == Path(".") else str(parent)

        entries = sorted(
            (item for item in current.iterdir() if not item.name.startswith(".") and contains_flac(item)),
            key=lambda item: item.name.casefold(),
        )
        if query:
            entries = [item for item in entries if query.casefold() in item.name.casefold()]
        total_directories = len(entries)

        for entry in entries[:200]:
            relative = entry.relative_to(root_path)
            directories.append({
                "name": entry.name,
                "relative": str(relative),
                "encoded": quote(str(relative)),
            })
    else:
        source_id = None

    return templates.TemplateResponse(
        request=request,
        name="new_analysis.html",
        context={
            "sources": sources,
            "source_id": source_id,
            "current_source": current_source,
            "relative_path": path,
            "query": query,
            "current": current,
            "directories": directories,
            "total_directories": total_directories,
            "results_limited": total_directories > len(directories),
            "parent_path": parent_path,
            "parent_encoded": quote(parent_path or ""),
        },
    )


@app.get("/api/sources/{source_id}/directories")
def source_directories(
    source_id: int,
    path: str = "",
    q: str = "",
):
    configured_source, current = resolve_source_directory(source_id, path)
    root = Path(configured_source.path).resolve()
    query = q.strip().casefold()

    entries = sorted(
        (item for item in current.iterdir() if not item.name.startswith(".") and contains_flac(item)),
        key=lambda item: item.name.casefold(),
    )
    if query:
        entries = [item for item in entries if query in item.name.casefold()]

    total = len(entries)
    return {
        "directories": [
            {
                "name": item.name,
                "relative": str(item.relative_to(root)),
            }
            for item in entries[:200]
        ],
        "total": total,
        "limited": total > 200,
    }


@app.post("/analyses/container")
def create_container_analysis(
    source_id: int = Form(...),
    relative_path: str = Form(...),
):
    configured_source, source = resolve_source_directory(source_id, relative_path)

    if not any(
        file.is_file() and file.suffix.lower() == ".flac"
        for file in source.rglob("*")
    ):
        raise HTTPException(
            status_code=400,
            detail="The selected directory contains no FLAC files",
        )

    if not enqueue_paths([source], configured_source.kind, source_id=configured_source.id):
        raise HTTPException(status_code=409, detail="This album overlaps an active analysis or transfer")

    return RedirectResponse("/analyses", status_code=303)

@app.post("/analyses/batch")
def create_batch_analysis(
    source_id: int = Form(...),
    relative_path: str = Form(...),
):
    configured_source, source = resolve_source_directory(source_id, relative_path)

    try:
        releases = discover_releases(source)
    except BatchDiscoveryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not releases:
        raise HTTPException(
            status_code=400,
            detail="No FLAC releases were found below the selected directory",
        )

    if not enqueue_paths(releases, f"{configured_source.kind}_BATCH", source_id=configured_source.id):
        raise HTTPException(status_code=409, detail="All discovered albums overlap active analyses or transfers")

    return RedirectResponse("/analyses", status_code=303)

@app.post("/analyses/upload")
async def create_upload_analysis(
    files: list[UploadFile] = File(...),
):
    accepted = []
    seen_paths = set()

    for upload in files:
        if not upload.filename:
            continue
        relative = safe_upload_path(upload.filename)

        if relative.suffix.lower() in ALLOWED_UPLOAD_EXTENSIONS:
            if relative in seen_paths:
                raise HTTPException(status_code=400, detail="Duplicate upload filename")
            seen_paths.add(relative)
            accepted.append((upload, relative))

    if not any(
        relative.suffix.lower() == ".flac"
        for _, relative in accepted
    ):
        raise HTTPException(
            status_code=400,
            detail="At least one FLAC file is required",
        )

    upload_id = uuid4().hex
    destination_root = (UPLOAD_ROOT / upload_id).resolve()
    destination_root.mkdir(parents=True)

    for upload, relative in accepted:
        destination = (destination_root / relative).resolve()

        try:
            destination.relative_to(destination_root)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="Unsafe destination path",
            ) from exc

        destination.parent.mkdir(parents=True, exist_ok=True)

        with destination.open("wb") as output:
            while chunk := await upload.read(1024 * 1024):
                output.write(chunk)

        await upload.close()

    display_name = next(
        (
            relative.parts[0]
            for _, relative in accepted
            if len(relative.parts) > 1
        ),
        f"Local upload {upload_id[:8]}",
    )

    with SessionLocal() as session:
        job = AnalysisJob(
            source_type="UPLOAD",
            source_path=str(destination_root),
            display_name=display_name,
            status="QUEUED",
            created_at=utc_now(),
        )
        session.add(job)
        session.commit()

    return RedirectResponse("/analyses", status_code=303)


@app.post("/analyses/report")
async def upload_report(report: UploadFile = File(...)):
    filename = Path((report.filename or "").replace("\\", "/")).name

    if not filename.lower().endswith(".json"):
        raise HTTPException(
            status_code=400,
            detail="The report must be a JSON file",
        )

    destination = REPORT_ROOT / f"{uuid4().hex}-{filename}"

    with destination.open("wb") as output:
        while chunk := await report.read(1024 * 1024):
            output.write(chunk)

    await report.close()

    try:
        release = import_report(destination)
    except Exception as exc:
        destination.unlink(missing_ok=True)
        raise HTTPException(
            status_code=400,
            detail=f"Invalid validator report: {exc}",
        ) from exc

    return RedirectResponse(
        f"/releases/{release.id}",
        status_code=303,
    )


@app.get("/releases/{release_id}", response_class=HTMLResponse)
def release_detail(request: Request, release_id: int):
    with SessionLocal() as session:
        release = session.scalar(
            select(Release)
            .where(Release.id == release_id)
            .options(
                selectinload(Release.tracks),
                selectinload(Release.operations),
            )
        )

        if release is None:
            raise HTTPException(status_code=404, detail="Release not found")

        return templates.TemplateResponse(
            request=request,
            name="release.html",
            context={"review_progress":review_progress(release),"comparisons":album_comparison(release.tracks),"guidance":album_guidance(release),"track_guidance":track_guidance,"reason_summary":Counter(track.review_reason or "uncertain" for track in release.tracks),
                     "reason_labels":REASONS,
                     "release": release, "file_operations_enabled": workflow_settings()["enabled"],
                     "reviews": list(session.scalars(select(ReviewEvent).where(ReviewEvent.release_id == release.id).order_by(ReviewEvent.id.desc()).limit(100))),
                     "trash_entry": session.scalar(select(TrashEntry).where(TrashEntry.release_id == release.id, TrashEntry.state.in_({"PENDING", "TRASHED", "PURGING", "PURGE_FAILED"}))),
                     "pending_transfer": session.scalar(select(FileTask.id).where(FileTask.release_id==release.id,FileTask.state.in_({"QUEUED","RUNNING"}))) or session.scalar(select(FileTransfer.id).where(FileTransfer.release_id == release.id,
                                                                                   FileTransfer.state.not_in({"COMPLETE", "ABANDONED"})))},
        )


@app.get("/tracks/{track_id}", response_class=HTMLResponse)
def track_detail(request: Request, track_id: int, guided: bool = False):
    with SessionLocal() as session:
        track = session.scalar(
            select(Track)
            .where(Track.id == track_id)
            .options(selectinload(Track.release).selectinload(Release.tracks))
        )

        if track is None:
            raise HTTPException(status_code=404, detail="Track not found")

        data = analysis_data(track)
        forensics, spectral = data["raw"], data["spectral"]

        return templates.TemplateResponse(
            request=request,
            name="track.html",
            context={
                "track": track,
                "guidance": track_guidance(track),
                "evidence":evidence_for(track),
                "comparison":album_comparison(track.release.tracks)[track.id],
                "review_flow":review_progress(track.release) if guided else None,
                "next_review": next((t.id for t in track.release.tracks if t.id != track.id and needs_review(t)), None),
                "spectral": spectral,
                "has_spectrogram": managed_spectrogram(forensics) is not None,
            },
        )


def managed_spectrogram(forensics: dict) -> Path | None:
    result = forensics.get("result")
    value = result.get("spectrogram_path") if isinstance(result,dict) else None
    if not isinstance(value, str) or not value:
        return None
    path = Path(value).resolve()
    if not path.is_relative_to(REPORT_ROOT.resolve()) or path.suffix.lower() != ".png" or not path.is_file():
        return None
    return path


@app.get("/tracks/{track_id}/spectrogram")
def track_spectrogram(track_id: int):
    with SessionLocal() as session:
        track = session.get(Track, track_id)
        path = managed_spectrogram(analysis_data(track)["raw"]) if track else None
    if path is None:
        raise HTTPException(status_code=404, detail="Spectrogram not found in managed report storage")
    with path.open("rb") as stream:
        if stream.read(8) != b"\x89PNG\r\n\x1a\n":
            raise HTTPException(status_code=404, detail="Invalid spectrogram image")
    return FileResponse(path, media_type="image/png", headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache"})


@app.post("/tracks/{track_id}/review/{decision}")
def review_track(request: Request, track_id: int, decision: str, note: str = Form("", max_length=2000), continue_review: bool = Form(False)):
    decisions = {
        "approve": "APPROVED",
        "reject": "REJECTED",
        "reset": "NONE",
    }

    if decision not in decisions:
        raise HTTPException(status_code=400, detail="Invalid decision")

    with SessionLocal() as session:
        lock_file_operations(session)
        track = session.scalar(
            select(Track)
            .where(Track.id == track_id)
            .options(
                selectinload(Track.release)
                .selectinload(Release.tracks)
            )
        )

        if track is None:
            raise HTTPException(status_code=404, detail="Track not found")

        if decision == "approve" and not track.integrity_ok:
            raise HTTPException(status_code=409, detail="A track with integrity failures cannot be approved")
        if track.status != "QUARANTINE":
            raise HTTPException(
                status_code=409,
                detail="Only quarantined tracks can be reviewed",
            )

        try:
            check_pending_transfer(session, track.release_id)
            check_active_jobs(session, Path(track.release.source_path))
        except FileOperationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        from app.services.reviews import set_review
        set_review(session, track, decisions[decision], note, getattr(request.state, "actor", "local"))
        recalculate_release_status(track.release)
        session.commit()

        if continue_review:
            target = f"/tracks/{track.id}?guided=1" if decision == "reset" else f"/releases/{track.release_id}/review?after={track.id}"
            return RedirectResponse(target, status_code=303)
        return RedirectResponse(f"/tracks/{track.id}", status_code=303)


@app.get("/health")
def health():
    return {"status": "ok", "version": APP_VERSION, "revision": APP_REVISION}


from app.workflow import router as workflow_router

app.include_router(workflow_router)

from app.operations import router as operations_router
app.include_router(operations_router)

@app.get("/api/worker-health")
def worker_health():
    from app.health import worker_status
    return worker_status()


@app.get("/releases/{release_id}/review", response_class=HTMLResponse)
def guided_review(request: Request, release_id: int, after: int | None = None, summary: bool = False):
    with SessionLocal() as session:
        release = session.scalar(select(Release).where(Release.id == release_id).options(selectinload(Release.tracks)))
        if release is None:
            raise HTTPException(status_code=404, detail="Release not found")
        try:
            identifier = next_pending(release, after)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if identifier and not summary:
            return RedirectResponse(f"/tracks/{identifier}?guided=1", status_code=303)
        return templates.TemplateResponse(request=request,name="review_summary.html",context={
            "release":release,"progress":review_progress(release),"guidance":album_guidance(release)})

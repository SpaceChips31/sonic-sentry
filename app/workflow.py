from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, delete, update
from sqlalchemy.orm import selectinload

from app.database import SessionLocal
from app.i18n import resolve_language
from app.models import AnalysisJob, AnalysisSource, FileTransfer, SourceObservation, Release, AnalyzedContent, FileTask, FileBatch
from app.presentation import configure_templates
from app.services.file_workflow import (
    FileOperationError,
    delete_release_files,
    move_release,
    settings_snapshot,
    resume_transfer,
    close_transfer,
    check_pending_transfer,
    check_active_jobs,
    lock_file_operations,
)
from app.services.sources import SourceConfigurationError, add_source
from app.services.settings import WorkflowConfigurationError, save_workflow_settings, workflow_settings, save_ingestion_settings, save_operational_settings
from app.services.verdicts import recalculate_release_status
from pathlib import Path


router = APIRouter()
templates = configure_templates(Jinja2Templates(directory="app/templates"))


CLEARABLE_ACTIVITY = {
    FileTransfer: ("COMPLETE",),
    FileTask: ("COMPLETE", "CANCELLED"),
    SourceObservation: ("COMPLETED", "CANCELLED"),
}


def visible_activity(model):
    return model.hidden.is_(False) | model.state.not_in(CLEARABLE_ACTIVITY[model])


@router.post("/activity/clear")
def clear_activity():
    with SessionLocal() as session:
        lock_file_operations(session)
        for model, states in CLEARABLE_ACTIVITY.items():
            session.execute(update(model).where(model.state.in_(states)).values(hidden=True))
        session.commit()
    return RedirectResponse("/activity", status_code=303)


@router.get("/activity", response_class=HTMLResponse)
def activity(request: Request, history: bool = False, page: int = 1):
    page = max(1, page)
    with SessionLocal() as session:
        transfer_query = select(FileTransfer)
        task_query = select(FileTask).where(FileTask.batch_id.is_(None))
        batch_query = select(FileBatch)
        observation_query = select(SourceObservation)
        if not history:
            transfer_query = transfer_query.where(visible_activity(FileTransfer))
            task_query = task_query.where(visible_activity(FileTask))
            observation_query = observation_query.where(visible_activity(SourceObservation))
            batch_query = batch_query.where(select(FileTask.id).where(
                FileTask.batch_id == FileBatch.id, visible_activity(FileTask)
            ).exists())

        def rows(statement):
            return session.scalars(statement.offset((page - 1) * 50).limit(51)).all()

        transfers = rows(transfer_query.order_by(FileTransfer.created_at.desc(), FileTransfer.id.desc()))
        batches = rows(batch_query.order_by(FileBatch.created_at.desc(), FileBatch.id.desc()))
        tasks = rows(task_query.order_by(FileTask.created_at.desc(), FileTask.id.desc()))
        observations = rows(observation_query.order_by(SourceObservation.id.desc()))
        has_next = any(len(group) > 50 for group in (transfers, batches, tasks, observations))
        active = session.scalar(select(FileTask.id).where(FileTask.state.in_(("QUEUED", "RUNNING"))).limit(1))
        sources = {source.id: source.name for source in session.scalars(select(AnalysisSource))}
        hashes = [item.content_hash for item in observations if item.content_hash]
        duplicates = dict(session.execute(select(AnalyzedContent.content_hash, AnalyzedContent.release_id).where(
            AnalyzedContent.content_hash.in_(hashes))).all())
    return templates.TemplateResponse(request=request, name="activity.html", context={
        "active_file_tasks": bool(active) and not history, "history": history,
        "page": page, "has_next": has_next, "batches": batches[:50], "tasks": tasks[:50],
        "transfers": transfers[:50], "observations": observations[:50],
        "source_names": sources, "duplicate_releases": duplicates,
    })


@router.post("/activity/transfers/{transfer_id}/resume")
def resume_file_transfer(request: Request, transfer_id: str):
    try:
        from app.services.file_tasks import enqueue_resume
        enqueue_resume(transfer_id,request.state.actor)
    except FileOperationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return RedirectResponse("/activity", status_code=303)


@router.post("/activity/transfers/{transfer_id}/close")
def close_file_transfer(transfer_id: str):
    try:
        close_transfer(transfer_id)
    except FileOperationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return RedirectResponse("/activity", status_code=303)


@router.post("/settings/ingestion")
def update_ingestion(request: Request, scan_interval: int = Form(...), settle_seconds: int = Form(...)):
    try:
        save_ingestion_settings(scan_interval, settle_seconds)
    except WorkflowConfigurationError as exc:
        response = render_settings(request, error=str(exc))
        response.status_code = 400
        return response
    return RedirectResponse("/settings#ingestion", status_code=303)


@router.post("/settings/sources/{source_id}/watch")
def toggle_watch(source_id: int):
    with SessionLocal() as session:
        source = session.get(AnalysisSource, source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        source.watch_enabled = not source.watch_enabled
        session.commit()
    return RedirectResponse("/settings#ingestion", status_code=303)


@router.post("/analyses/{job_id}/cancel")
def cancel_analysis(job_id: int):
    with SessionLocal() as session:
        lock_file_operations(session)
        job = session.get(AnalysisJob, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Analysis not found")
        if job.status not in {"QUEUED", "ANALYZING"}:
            raise HTTPException(status_code=409, detail="This job has already finished or is transferring files")
        job.cancel_requested = True
        if job.status == "QUEUED":
            job.status = "CANCELLED"
        session.commit()
    return RedirectResponse("/analyses", status_code=303)


def _review_releases(request, release_ids, decision, note, *, pending_only=False):
    choices = {"approve": "APPROVED", "reject": "REJECTED", "reset": "NONE"}
    if decision not in choices or not release_ids or len(release_ids) > 50:
        raise HTTPException(status_code=400, detail="Select up to 50 albums and a valid decision")
    try:
        with SessionLocal() as session:
            lock_file_operations(session)
            releases = list(session.scalars(select(Release).where(Release.id.in_(set(release_ids))).options(selectinload(Release.tracks))))
            if len(releases) != len(set(release_ids)):
                raise HTTPException(status_code=404, detail="Release not found")
            for release in releases:
                check_pending_transfer(session, release.id)
                check_active_jobs(session, Path(release.source_path))
                if decision == "approve" and any(not track.integrity_ok for track in release.tracks):
                    raise FileOperationError("an album with integrity failures cannot be approved")
                for track in release.tracks:
                    if track.status == "QUARANTINE" and (not pending_only or track.human_review == "NONE"):
                        from app.services.reviews import set_review
                        set_review(session, track, choices[decision], note, getattr(request.state, "actor", "local"))
                recalculate_release_status(release)
            session.commit()
    except FileOperationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/releases/review")
def bulk_review(request: Request, release_ids: list[int] = Form(...), decision: str = Form(...), note: str = Form("", max_length=2000)):
    _review_releases(request, release_ids, decision, note)
    return RedirectResponse("/releases", status_code=303)


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    return render_settings(request)


def render_settings(request: Request, *, error: str | None = None, values: dict | None = None):
    with SessionLocal() as session:
        sources = list(
            session.scalars(
                select(AnalysisSource).order_by(AnalysisSource.name, AnalysisSource.id)
            ).all()
        )
    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            "settings": settings_snapshot(),
            "workflow": values if values is not None else workflow_settings(),
            "error": error,
            "sources": sources,
            "language_preference": request.cookies.get("lv_language", "auto"),
            "effective_language": resolve_language(request),
        },
    )


@router.post("/settings/workflow", response_class=HTMLResponse)
def update_workflow(request: Request, enabled: bool = Form(False), policy: str = Form("manual"),
                    movable_roots: str = Form(""), staging: str = Form(""),
                    quarantine: str = Form(""), rejected: str = Form(""), trash: str = Form("")):
    try:
        save_workflow_settings(enabled=enabled, policy=policy, movable_roots=movable_roots,
                               staging=staging, quarantine=quarantine, rejected=rejected, trash=trash)
    except WorkflowConfigurationError as exc:
        values = dict(enabled=enabled, auto_route=policy != "manual", route_nonpass=policy == "all",
                      movable_roots=movable_roots.splitlines(), staging=staging,
                      quarantine=quarantine, rejected=rejected, trash=trash, **{k: v for k, v in workflow_settings().items() if k not in {"enabled", "auto_route", "route_nonpass", "movable_roots", "staging", "quarantine", "rejected", "trash"}})
        response = render_settings(request, error=str(exc), values=values)
        response.status_code = 400
        return response
    return RedirectResponse("/settings?saved=1#automation", status_code=303)


@router.post("/settings/language")
def set_language(language: str = Form(...)):
    if language not in {"auto", "it", "en"}:
        raise HTTPException(status_code=400, detail="Invalid language")
    response = RedirectResponse("/settings", status_code=303)
    if language == "auto":
        response.delete_cookie("lv_language")
    else:
        response.set_cookie(
            "lv_language",
            language,
            max_age=60 * 60 * 24 * 365,
            httponly=True,
            samesite="lax",
        )
    return response


@router.post("/settings/sources")
def create_source(
    name: str = Form(...),
    path: str = Form(...),
    kind: str = Form(...),
):
    try:
        add_source(name, path, kind)
    except SourceConfigurationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/sources/{source_id}/toggle")
def toggle_source(source_id: int):
    with SessionLocal() as session:
        source = session.get(AnalysisSource, source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Sorgente non trovata")
        source.enabled = not source.enabled
        session.commit()
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/sources/{source_id}/delete")
def delete_source(source_id: int):
    with SessionLocal() as session:
        source = session.get(AnalysisSource, source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Sorgente non trovata")
        session.execute(delete(SourceObservation).where(SourceObservation.source_id == source_id))
        session.delete(source)
        session.commit()
    return RedirectResponse("/settings", status_code=303)


@router.post("/releases/{release_id}/files")
def release_file_action(
    request: Request,
    release_id: int,
    action: str = Form(...),
):
    try:
        if action == "manual-pass":
            move_release(release_id, "STAGING", manual_pass=True, actor=getattr(request.state, "actor", "local"))
        elif action == "quarantine":
            move_release(release_id, "QUARANTINE", actor=getattr(request.state, "actor", "local"))
        elif action == "delete":
            delete_release_files(release_id, actor=getattr(request.state, "actor", "local"))
        else:
            raise HTTPException(status_code=400, detail="Invalid action")
    except FileOperationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return RedirectResponse(
        f"/releases/{release_id}",
        status_code=303,
    )


@router.post("/releases/{release_id}/review")
def review_album(request: Request, release_id: int, decision: str = Form(...), note: str = Form("", max_length=2000)):
    # Reuse the same guarded transaction and review audit as bulk review.
    if decision != "approve":
        raise HTTPException(status_code=400, detail="This action only approves pending tracks")
    _review_releases(request, [release_id], decision, note, pending_only=True)
    return RedirectResponse(f"/releases/{release_id}", status_code=303)

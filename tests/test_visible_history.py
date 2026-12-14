from client import TestClient
from app import main
from app.models import AnalysisJob, FileBatch, FileTask, FileTransfer, SourceObservation


def test_clear_queue_keeps_failures_and_pending_work(setup):
    protected = ("FAILED", "ANALYZING", "ROUTING", "QUEUED", "PAUSED")
    with setup.db() as session:
        for state in (*protected, "COMPLETED", "CANCELLED"):
            session.add(AnalysisJob(source_type="FILESYSTEM", source_path="/" + state,
                display_name="album-" + state, status=state, created_at="today",
                hidden=state == "FAILED"))
        session.commit()
    with TestClient(main.app) as client:
        for state in protected:
            assert client.post("/analyses/clear/" + state.lower()).status_code == 400
        assert client.post("/analyses/clear/all", follow_redirects=False).status_code == 303
        queue = client.get("/analyses").text
        assert "/analyses/clear/failed" not in queue
        assert "/analyses?history=true" in queue
        for state in protected:
            assert "album-" + state in queue
        history = client.get("/analyses?history=true").text
        for state in ("COMPLETED", "CANCELLED"):
            assert "album-" + state not in queue
            assert "album-" + state in history
        assert "/analyses/clear/" not in history


def test_activity_clear_keeps_mixed_batches_and_recovery(setup):
    with setup.db() as session:
        for batch in ("mixed", "finished"):
            session.add(FileBatch(id=batch, actor="local", created_at="today"))
        for state, batch in (("COMPLETE", "finished"), ("CANCELLED", "mixed"),
                             ("FAILED", "mixed"), ("RUNNING", None), ("QUEUED", None)):
            session.add(FileTask(id=state, batch_id=batch, release_id=1, source_path="/task-" + state,
                destination_path="/target", state=state, actor="local", created_at="today"))
        for state in ("COMPLETE", "NEEDS_ATTENTION", "COPYING"):
            session.add(FileTransfer(id=state, release_id=1, source_path="/transfer-" + state,
                destination_path="/target", temporary_path="/tmp", target_kind="STAGING",
                state=state, manifest_json="{}", created_at="today"))
        for state in ("COMPLETED", "CANCELLED", "FAILED", "WAITING"):
            session.add(SourceObservation(source_id=1, path="/watch-" + state,
                fingerprint="abc", stable_since=1, state=state))
        session.commit()
    with TestClient(main.app) as client:
        assert client.post("/activity/clear", follow_redirects=False).status_code == 303
        current = client.get("/activity").text
        history = client.get("/activity?history=true").text
        for item in ("/file-batches/mixed", "/task-RUNNING", "/task-QUEUED",
                     "/transfer-COPYING", "/activity/transfers/NEEDS_ATTENTION/resume",
                     "/watch-FAILED", "/watch-WAITING"):
            assert item in current and item in history
        for item in ("/file-batches/finished", "/transfer-COMPLETE", "/watch-COMPLETED", "/watch-CANCELLED"):
            assert item not in current and item in history


def test_full_history_reaches_older_records(setup):
    with setup.db() as session:
        for number in range(105):
            session.add(AnalysisJob(source_type="FILESYSTEM", source_path=f"/album/{number}",
                display_name=f"record-{number}-end", status="COMPLETED", created_at="today", hidden=True))
            session.add(SourceObservation(source_id=1, path=f"/watch/{number}/end",
                fingerprint="abc", stable_since=1, state="COMPLETED", hidden=True))
        session.commit()
    with TestClient(main.app) as client:
        for path, oldest in (("/analyses", "record-0-end"), ("/activity", "/watch/0/end")):
            first = client.get(path + "?history=true").text
            assert "page=2" in first and oldest not in first
            last = client.get(path + "?history=true&page=3").text
            assert oldest in last and "page=4" not in last

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from app.assistant import AssistantService
from app.mail_index import normalize_gmail_message
from app.mail_sync import MailSync
from app.repository import Repository


def test_api_restricts_browser_origins_hosts_and_caching() -> None:
    client = TestClient(main.app, base_url="http://localhost:8000")
    local = client.get("/api/live", headers={"Origin": "http://localhost:3000"})
    assert local.status_code == 200
    assert local.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert local.headers["cache-control"] == "no-store"
    assert local.headers["referrer-policy"] == "no-referrer"
    foreign = "https://unrelated-3000.app.github.dev"
    assert "access-control-allow-origin" not in client.get("/api/live", headers={"Origin": foreign}).headers
    assert client.put("/api/profile", headers={"Origin": foreign}, json={}).status_code == 403
    assert client.put("/api/profile", headers={"Sec-Fetch-Site": "cross-site"}, json={}).status_code == 403
    assert client.get("/api/live", headers={"Host": "untrusted.example"}).status_code == 400


def test_delete_imported_mail_keeps_connection_and_removes_local_data(tmp_path: Path, monkeypatch) -> None:
    repository = Repository(tmp_path / "api.db")
    main.repository = repository
    main.assistant = AssistantService(repository, main.settings)
    removed = []
    monkeypatch.setattr(main.assistant.mail_vectors, "remove_account", lambda account_id: removed.append(account_id))

    with TestClient(main.app, base_url="http://localhost:8000") as client:
        account = repository.upsert_account("gmail", "owner@example.com", "Owner")
        repository.save_sync_preferences(account["id"], 12, 24, True)
        repository.upsert_mail_message(normalize_gmail_message({"id": "m1", "threadId": "t1", "internalDate": "1790870400000",
            "payload": {"headers": [{"name": "Subject", "value": "Private mail"}]}}, account["id"], account["email"]))
        repository.upsert_mail_source(account["id"], "gmail", "m1", "Private mail", "Private mail text",
                                      "2026-10-01T00:00:00+00:00", "sender@example.com", "inbox")
        session_id = client.post("/api/chat/sessions").json()["session_id"]
        repository.add_turn(session_id, "What was in my mail?", "Private mail text", {
            "sources": [{"source_id": f"{account['id']}:m1"}]}, 10)
        response = client.delete(f"/api/accounts/{account['id']}/mail-data")

    assert response.status_code == 204
    assert repository.get_account(account["id"]) is not None
    assert repository.mail_pipeline_counts(account["id"], "embed")["searchable_messages"] == 0
    assert repository.search_mail_sources("Private mail") == []
    assert repository.list_messages(session_id) == []
    assert repository.get_sync_job(account["id"])["status"] == "canceled"
    assert removed == [account["id"]]


@pytest.mark.asyncio
async def test_manual_and_scheduled_imports_wait_for_mail_purge(tmp_path: Path, monkeypatch) -> None:
    repository = Repository(tmp_path / "api.db")
    repository.initialize()
    account = repository.upsert_account("gmail", "owner@example.test", "Owner")
    account_id = account["id"]
    repository.save_sync_preferences(account_id, 12, 24, True)
    service = MailSync(repository, Mock())
    import_account = AsyncMock()
    monkeypatch.setattr(service, "run", import_account)
    monkeypatch.setattr(main, "repository", repository)
    monkeypatch.setattr(main, "assistant", AssistantService(repository, main.settings))
    monkeypatch.setattr(main, "mail_sync", service)
    monkeypatch.setattr(main.assistant.mail_vectors, "remove_account", Mock())
    started, proceed = asyncio.Event(), asyncio.Event()
    stop = service.stop

    async def pause_at_purge(account_id, status):
        started.set()
        await proceed.wait()
        await stop(account_id, status)

    monkeypatch.setattr(service, "stop", pause_at_purge)
    path = f"/api/accounts/{account_id}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://localhost:8000") as client:
        purge = asyncio.create_task(client.delete(f"{path}/mail-data"))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            assert (await client.post(f"{path}/sync")).status_code == 409
            assert (await client.delete(path)).status_code == 409
            service.schedule(account_id)
            await asyncio.sleep(0)
            import_account.assert_not_awaited()
        finally:
            proceed.set()
            assert (await asyncio.wait_for(purge, timeout=3)).status_code == 204

        assert repository.get_sync_job(account_id)["status"] == "canceled"
        assert (await client.post(f"{path}/sync")).status_code == 200
        await asyncio.sleep(0)
        import_account.assert_awaited_once_with(account_id, manual=True)


@pytest.mark.asyncio
async def test_mail_preferences_can_retry_after_index_cleanup_fails(tmp_path: Path, monkeypatch) -> None:
    repository = Repository(tmp_path / "api.db")
    repository.initialize()
    account = repository.upsert_account("gmail", "owner@example.test", "Owner")
    account_id = account["id"]
    repository.save_sync_preferences(account_id, 12, 24, True)
    service = MailSync(repository, Mock())
    schedule = Mock()
    remove = Mock(side_effect=[RuntimeError("Index unavailable"), None])
    monkeypatch.setattr(main, "repository", repository)
    monkeypatch.setattr(main, "assistant", AssistantService(repository, main.settings))
    monkeypatch.setattr(main, "mail_sync", service)
    monkeypatch.setattr(service, "schedule", schedule)
    monkeypatch.setattr(main.assistant.mail_vectors, "remove_account", remove)

    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8000") as client:
        path = f"/api/accounts/{account_id}/sync-preferences"
        preferences = {"history_months": 6, "interval_hours": 24, "include_sent": True}
        assert (await client.put(path, json=preferences)).status_code == 500
        assert repository.get_sync_preferences(account_id)["history_months"] == 12
        schedule.assert_not_called()
        assert (await client.put(path, json=preferences)).status_code == 200
        assert repository.get_sync_preferences(account_id)["history_months"] == 6
        assert remove.call_count == 2
        schedule.assert_called_once_with(account_id)

        repository.upsert_mail_source(account_id, "gmail", "fixture", "Old mail", "Retain this mail",
                                      "2026-10-01T00:00:00+00:00", "sender@example.test", "inbox")
        assert (await client.put(path, json={**preferences, "interval_hours": 6})).status_code == 200
        assert repository.get_sync_preferences(account_id)["interval_hours"] == 6
        assert repository.search_mail_sources("Retain this mail")
        assert remove.call_count == 2
        schedule.assert_called_once_with(account_id)


@pytest.mark.asyncio
async def test_partial_lancedb_cleanup_requeues_retained_mail_vectors(tmp_path: Path, monkeypatch) -> None:
    import lancedb

    repository = Repository(tmp_path / "api.db")
    repository.initialize()
    account_id = repository.upsert_account("gmail", "fixture@example.test", "Fixture")["id"]
    other_id = repository.upsert_account("gmail", "other@example.test", "Other")["id"]
    original = repository.save_sync_preferences(account_id, 12, 24, True)
    for owner in (account_id, other_id):
        repository.upsert_mail_message(normalize_gmail_message({
            "id": "m1", "internalDate": "1790870400000",
            "payload": {"headers": [{"name": "Subject", "value": "A test message"}]},
        }, owner, "fixture@example.test"))
    repository.start_sync_job(account_id)
    repository.update_sync_job(account_id, "complete")
    original_job = repository.get_sync_job(account_id)
    assistant = AssistantService(repository, main.settings)
    vectors = assistant.mail_vectors
    db = lancedb.connect(str(tmp_path / "lancedb"))
    chunks = repository.pending_mail_vectors(vectors.model)
    rows = [{"chunk_id": c["id"], "account_id": c["account_id"], "message_id": c["message_id"],
             "vector": [1.0, 0.0]} for c in chunks]
    assert {row["account_id"] for row in rows} == {account_id, other_id}
    repository.mark_mail_vectors([row["chunk_id"] for row in rows], vectors.model)
    db.create_table(vectors.table_name, data=rows)
    db.create_table("mail_previous", data=rows)
    visible_during_cleanup = []

    def open_table(name):
        if name == "mail_previous":
            visible_during_cleanup.extend(Repository(repository.path).pending_mail_vectors(vectors.model))
            raise OSError("fixture failed after the active table was cleaned")
        return db.open_table(name)

    cleanup_db = Mock()
    cleanup_db.list_tables.return_value.tables = [vectors.table_name, "mail_previous"]
    cleanup_db.open_table.side_effect = open_table
    monkeypatch.setattr(vectors, "_database", lambda: cleanup_db)
    monkeypatch.setattr(main, "repository", repository)
    monkeypatch.setattr(main, "assistant", assistant)
    monkeypatch.setattr(main, "mail_sync", MailSync(repository, Mock()))

    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8000") as client:
        response = await client.put(f"/api/accounts/{account_id}/sync-preferences",
                                    json={"history_months": 6, "interval_hours": 24, "include_sent": True})
    assert response.status_code == 500
    assert repository.get_sync_preferences(account_id) == original
    assert repository.get_sync_job(account_id) == original_job
    assert repository.mail_pipeline_counts(account_id, vectors.model)["searchable_messages"] == 1
    assert db.open_table(vectors.table_name).count_rows(f"account_id = '{account_id}'") == 0
    assert db.open_table("mail_previous").count_rows(f"account_id = '{account_id}'") == 1
    assert db.open_table(vectors.table_name).count_rows(f"account_id = '{other_id}'") == 1
    assert [chunk["account_id"] for chunk in visible_during_cleanup] == [account_id]
    pending = Repository(repository.path).pending_mail_vectors(vectors.model)
    assert [chunk["account_id"] for chunk in pending] == [account_id]

    def embed(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/embed"
        assert len(json.loads(request.content)["input"]) == 1
        return httpx.Response(200, json={"embeddings": [[1.0, 0.0]]})

    httpx_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: httpx_client(transport=httpx.MockTransport(embed), **kwargs))
    monkeypatch.setattr(vectors, "_database", lambda: db)
    assert await vectors.index_batch() == 1
    assert db.open_table(vectors.table_name).count_rows(f"account_id = '{account_id}'") == 1
    assert not repository.pending_mail_vectors(vectors.model)


@pytest.mark.asyncio
async def test_mail_preferences_roll_back_when_save_fails_after_sqlite_cleanup(tmp_path: Path, monkeypatch) -> None:
    repository = Repository(tmp_path / "api.db")
    repository.initialize()
    account = repository.upsert_account("gmail", "owner@example.test", "Owner")
    account_id = account["id"]
    original = repository.save_sync_preferences(account_id, 12, 24, True)
    repository.upsert_mail_message(normalize_gmail_message({
        "id": "m1", "internalDate": "1790870400000",
        "payload": {"headers": [{"name": "Subject", "value": "Private fixture"}]},
    }, account_id, account["email"]))
    repository.upsert_mail_source(account_id, "gmail", "m1", "Private fixture", "Private fixture text",
                                  "2026-10-01T00:00:00+00:00", "sender@example.test", "inbox")
    repository.start_sync_job(account_id)
    original_job = repository.get_sync_job(account_id)
    with repository.connect() as connection:
        connection.execute("""CREATE TRIGGER fail_preferences_save BEFORE UPDATE ON sync_preferences
            WHEN NOT EXISTS (SELECT 1 FROM mail_messages WHERE account_id=NEW.account_id)
            BEGIN SELECT RAISE(ABORT, 'simulated preference write failure after cleanup'); END""")

    service = MailSync(repository, Mock())
    schedule, remove = Mock(), Mock()
    monkeypatch.setattr(main, "repository", repository)
    monkeypatch.setattr(main, "assistant", AssistantService(repository, main.settings))
    monkeypatch.setattr(main, "mail_sync", service)
    monkeypatch.setattr(service, "schedule", schedule)
    monkeypatch.setattr(main.assistant.mail_vectors, "remove_account", remove)

    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8000") as client:
        path = f"/api/accounts/{account_id}/sync-preferences"
        preferences = {"history_months": 6, "interval_hours": 24, "include_sent": False}
        assert (await client.put(path, json=preferences)).status_code == 500
        assert repository.get_sync_preferences(account_id) == original
        assert repository.get_sync_job(account_id) == original_job
        assert repository.search_mail_sources("Private fixture")
        assert repository.search_mail_messages("Private fixture")
        remove.assert_not_called()
        schedule.assert_not_called()

        with repository.connect() as connection:
            connection.execute("DROP TRIGGER fail_preferences_save")
        assert (await client.put(path, json=preferences)).status_code == 200
        assert repository.get_sync_preferences(account_id)["include_sent"] == 0
        assert repository.get_sync_job(account_id) is None
        assert repository.search_mail_sources("Private fixture") == []
        assert repository.search_mail_messages("Private fixture") == []
        remove.assert_called_once_with(account_id)
        schedule.assert_called_once_with(account_id)


@pytest.mark.asyncio
async def test_document_limit_uses_file_size_and_skips_extraction_above_limit(tmp_path: Path, monkeypatch) -> None:
    repository = Repository(tmp_path / "api.db")
    repository.initialize()
    monkeypatch.setattr(main, "repository", repository)
    extract = Mock(return_value="Synthetic document text.")
    monkeypatch.setattr(main, "extract_pdf_text", extract)
    limit = 10 * 1024 * 1024
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://localhost:8000") as client:
        fixture = b"x" * limit
        upload = await client.post("/api/documents", files={"file": ("fixture.pdf", fixture, "application/pdf")})
        assert upload.status_code == 201
        rejected = await client.post("/api/documents", files={"file": ("over.pdf", fixture + b"x", "application/pdf")})
        assert rejected.status_code == 413
        extract.assert_called_once_with(fixture)
        assert [item["filename"] for item in (await client.get("/api/documents")).json()] == ["fixture.pdf"]


@pytest.mark.asyncio
async def test_slow_pdf_extraction_does_not_block_liveness(tmp_path: Path, monkeypatch) -> None:
    from threading import Event

    repository = Repository(tmp_path / "api.db")
    repository.initialize()
    monkeypatch.setattr(main, "repository", repository)
    started, proceed = Event(), Event()

    def extract(payload):
        assert payload == b"fixture"
        started.set()
        assert proceed.wait(timeout=4), "API did not respond while PDF extraction was running"
        return "A synthetic document for the test."

    monkeypatch.setattr(main, "extract_pdf_text", extract)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://localhost:8000") as client:
        upload = asyncio.create_task(client.post("/api/documents", files={"file": ("fixture.pdf", b"fixture", "application/pdf")}))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            assert (await client.get("/api/live")).status_code == 200
        finally:
            proceed.set()
        assert (await asyncio.wait_for(upload, timeout=3)).status_code == 201


def test_processing_can_pause_and_resume_after_import(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "api.db")
    main.repository = repository
    main.assistant = AssistantService(repository, main.settings)

    with TestClient(main.app, base_url="http://localhost:8000") as client:
        account = repository.upsert_account("gmail", "owner@example.com", "Owner")
        repository.save_sync_preferences(account["id"], 12, 24, True)
        repository.upsert_mail_message(normalize_gmail_message({"id": "m1", "threadId": "t1", "internalDate": "1790870400000",
            "payload": {"headers": [{"name": "Subject", "value": "Pending embedding"}]}}, account["id"], account["email"]))
        repository.start_sync_job(account["id"])
        repository.update_sync_job(account["id"], "complete")
        assert repository.pending_mail_vectors(main.settings.embedding_model)
        assert client.post(f"/api/accounts/{account['id']}/sync/pause").status_code == 200
        assert repository.get_sync_job(account["id"])["status"] == "paused_processing"
        assert repository.pending_mail_vectors(main.settings.embedding_model) == []
        resume = client.post(f"/api/accounts/{account['id']}/sync")
        assert resume.json() == {"status": "resumed"}
        assert repository.pending_mail_vectors(main.settings.embedding_model)
        assert client.post(f"/api/accounts/{account['id']}/sync/cancel").status_code == 200
        assert repository.get_sync_job(account["id"])["status"] == "canceled"
        assert repository.pending_mail_vectors(main.settings.embedding_model) == []
        assert repository.mail_pipeline_counts(account["id"], main.settings.embedding_model)["searchable_messages"] == 1


@pytest.mark.parametrize("generated_by", ["metadata", "coverage"])
def test_direct_chat_response_and_stream_accept_answer_origin(tmp_path: Path, monkeypatch, generated_by: str) -> None:
    repository = Repository(tmp_path / "api.db")
    main.repository = repository
    main.assistant = AssistantService(repository, main.settings)

    async def direct_answer(message, sources, history=None):
        return "Answer from indexed mail.", generated_by

    async def streamed_answer(message, sources, history=None):
        yield {"type": "complete", "content": "Answer from indexed mail.", "generated_by": generated_by}

    monkeypatch.setattr(main.assistant, "answer", direct_answer)
    monkeypatch.setattr(main.assistant, "stream_answer", streamed_answer)
    with TestClient(main.app, base_url="http://localhost:8000") as client:
        session_id = client.post("/api/chat/sessions").json()["session_id"]
        direct = client.post(f"/api/chat/sessions/{session_id}/messages", json={"message": "Latest mail?"})
        stream = client.post(f"/api/chat/sessions/{session_id}/messages/stream", json={"message": "Latest mail?"})
        stored = client.get(f"/api/chat/sessions/{session_id}/messages").json()["messages"]

    assert direct.status_code == 200
    assert direct.json()["generated_by"] == generated_by
    assert json.loads(stream.text.splitlines()[-1])["generated_by"] == generated_by
    assert [item["metadata"].get("generated_by") for item in stored if item["role"] == "assistant"] == [generated_by, generated_by]


def test_model_chat_approval_and_audit(tmp_path: Path, monkeypatch) -> None:
    repository = Repository(tmp_path / "api.db")
    main.repository = repository
    main.assistant = AssistantService(repository, main.settings)

    async def model_answer(message, sources, history=None):
        return "Your manager needs a reply. [Source 1] Approval is required before acting.", "ollama"

    monkeypatch.setattr(main.assistant, "answer", model_answer)

    with TestClient(main.app, base_url="http://localhost:8000") as client:
        assert client.get("/api/live").json() == {"status": "ok"}
        session = client.post("/api/chat/sessions").json()
        response = client.post(
            f"/api/chat/sessions/{session['session_id']}/messages",
            json={"message": "Who is waiting on me?"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["generated_by"] == "ollama"
        assert body["sources"][0]["source_id"] == "email-manager-report"
        action = body["action_cards"][0]

        decision = client.post(
            f"/api/actions/{action['id']}/decision",
            json={"decision": "approve"},
        )
        assert decision.status_code == 200
        assert decision.json()["status"] == "completed"
        assert client.get("/api/reminders").json()["reminders"][0]["action_id"] == action["id"]
        assert client.get("/api/audit").json()["events"][0]["event_type"] == "action.completed"


def test_text_document_upload(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "api.db")
    main.repository = repository
    main.assistant = AssistantService(repository, main.settings)

    with TestClient(main.app, base_url="http://localhost:8000") as client:
        response = client.post(
            "/api/documents",
            files={"file": ("renewal.txt", b"Insurance renewal is due on 15 October 2026.", "text/plain")},
        )

        assert response.status_code == 201
        assert client.get("/api/documents").json()[0]["filename"] == "renewal.txt"


def test_streamed_chat_is_saved_and_reopened_as_history(tmp_path: Path, monkeypatch) -> None:
    repository = Repository(tmp_path / "api.db")
    main.repository = repository
    main.assistant = AssistantService(repository, main.settings)

    async def streamed_answer(message, sources, history=None):
        yield {"type": "status", "text": "Checking sources..."}
        yield {"type": "content", "text": "The uploaded policy renews in October. [Source 1]"}
        yield {"type": "complete", "content": "The uploaded policy renews in October. [Source 1]"}

    monkeypatch.setattr(main.assistant, "stream_answer", streamed_answer)
    with TestClient(main.app, base_url="http://localhost:8000") as client:
        document = client.post("/api/documents", files={"file": ("policy.txt", b"The uploaded policy renews in October 2026.", "text/plain")}).json()
        session_id = client.post("/api/chat/sessions").json()["session_id"]
        response = client.post(f"/api/chat/sessions/{session_id}/messages/stream", json={"message": "When does policy.txt renew?"})
        events = [json.loads(line) for line in response.text.splitlines()]
        stored = client.get(f"/api/chat/sessions/{session_id}/messages").json()["messages"]
        sessions = client.get("/api/chat/sessions").json()["sessions"]

    assert [event["type"] for event in events] == ["status", "content", "complete"]
    assert events[-1]["sources"][0]["source_id"].startswith(document["id"])
    assert len(stored) == 2
    assert stored[0]["turn_id"] == stored[1]["turn_id"] == events[-1]["turn_id"]
    assert stored[1]["content"] == events[-1]["content"]
    assert stored[1]["response_time_ms"] >= 0
    assert sessions[0]["session_id"] == session_id


def test_failed_stream_does_not_save_partial_turn(tmp_path: Path, monkeypatch) -> None:
    repository = Repository(tmp_path / "api.db")
    main.repository = repository
    main.assistant = AssistantService(repository, main.settings)

    async def failed_answer(message, sources, history=None):
        yield {"type": "status", "text": "Checking..."}
        raise main.ModelResponseError("The model stopped responding.", 504)

    monkeypatch.setattr(main.assistant, "stream_answer", failed_answer)
    with TestClient(main.app, base_url="http://localhost:8000") as client:
        session_id = client.post("/api/chat/sessions").json()["session_id"]
        response = client.post(f"/api/chat/sessions/{session_id}/messages/stream", json={"message": "What is due?"})
        events = [json.loads(line) for line in response.text.splitlines()]
        stored = client.get(f"/api/chat/sessions/{session_id}/messages").json()["messages"]

    assert [event["type"] for event in events] == ["status", "error"]
    assert stored == []


def test_delete_conversation_and_document_endpoints(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "api.db")
    main.repository = repository
    main.assistant = AssistantService(repository, main.settings)

    with TestClient(main.app, base_url="http://localhost:8000") as client:
        session_id = client.post("/api/chat/sessions").json()["session_id"]
        repository.add_turn(session_id, "Question", "Answer", {}, 1)
        document = client.post("/api/documents", files={"file": ("secret.txt", b"The project code is ORCHID-42.", "text/plain")}).json()
        kept_session = client.post("/api/chat/sessions").json()["session_id"]
        repository.add_turn(kept_session, "What is the code?", "It is ORCHID-42.", {
            "sources": [{"source_id": f'{document["id"]}#part-1', "snippet": "The project code is ORCHID-42."}],
        }, 1)

        assert client.delete(f"/api/chat/sessions/{session_id}").status_code == 204
        assert client.delete(f"/api/chat/sessions/{session_id}").status_code == 404
        assert client.get(f"/api/chat/sessions/{session_id}/messages").status_code == 404
        assert client.delete(f'/api/documents/{document["id"]}').status_code == 204
        assert client.delete(f'/api/documents/{document["id"]}').status_code == 404
        assert client.get("/api/documents").json() == []
        saved = client.get(f"/api/chat/sessions/{kept_session}/messages").json()["messages"]
        assert [message["content"] for message in saved] == ["What is the code?", "It is ORCHID-42."]
        assert saved[1]["metadata"]["sources"][0]["source_id"].startswith(document["id"])
        future_sources, _ = main.assistant.context_for("What is in secret.txt?")
        assert all(not source.source_id.startswith(document["id"]) for source in future_sources)

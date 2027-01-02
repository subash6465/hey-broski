# Hey Broski API

FastAPI backend for the local MVP. It uses a deliberately small layered structure:

- `main.py`: HTTP boundary and validation
- `assistant.py`: chunk retrieval, action proposals, and streamed local Ollama generation
- `agent_tools.py`: read-only structured mail and document search tools for the assistant
- `connectors.py` and `credential_vault.py`: read-only OAuth scopes, provider verification, and encrypted credentials
- `mail_sync.py`, `mail_index.py`, and `mail_vectors.py`: background imports, Gmail normalization, SQLite search chunks and separate local embeddings
- `repository.py`: SQLite profiles, accounts, sync progress, documents, conversations, actions, and internal safety records
- `schemas.py`: API contracts
- `config.py`: environment configuration

From the repository root:

```bash
pip install -r apps/api/requirements-dev.txt
uvicorn apps.api.app.main:app --reload --host 127.0.0.1 --no-access-log
pytest apps/api/tests
```

Local inference is required for generated content. When using the API outside Docker, start Ollama with the configured chat model. If upgrading an existing `.env`, check `HEYBROSKI_CHAT_MODEL` and `OLLAMA_NUM_PREDICT`, then restart the API. Exact indexed metadata answers can work without a model. Failed generation does not save a partial turn. [OpenAPI documentation](http://localhost:8000/docs)

The UI uses `POST /api/chat/sessions/{id}/messages/stream`, which emits newline-delimited JSON events (`status`, `content`, `complete`, or `error`). Raw model reasoning is never sent to the UI. Only a completed answer is saved. `GET /api/chat/sessions` and `GET /api/chat/sessions/{id}/messages` restore past conversations. Uploaded document text is chunked in SQLite and retrieved by keyword for each question; older uploads are indexed at startup.

`DELETE /api/chat/sessions/{id}` removes a conversation, its messages, related actions/reminders, and linked audit entries. `DELETE /api/documents/{id}` removes only the uploaded document and its search chunks; existing chat messages, saved source snapshots, actions, and reminders remain unchanged. Both return 204 on success or 404 if the ID does not exist.

# Local deployment and security

```mermaid
flowchart LR
  Browser -->|"Same-origin /api"| Web["Next.js"]
  Web --> API["FastAPI"]
  Provider["Gmail and Outlook OAuth and read-only APIs"] --> API
  API --> Vault["Encrypted provider credentials"]
  API --> SQLite["SQLite profile, mail, documents and chat"]
  SQLite --> Assistant["Read-only retrieval and proposed actions"]
  Assistant --> Ollama["Local chat and embeddings"]
  Assistant --> Approval["Owner approval for local reminder"]
```

The intended deployment is one trusted owner on one computer. Keep both host ports bound to loopback. The host and origin checks constrain browsers. An untrusted process on the same host can still access the API. Private Codespaces forwarding relies on its access controls. Public forwarding would expose an API without user authentication.

## Review of main at `29f5fe0`

| Severity | Evidence at the reviewed revision | Change or next step |
| --- | --- | --- |
| High if forwarded or exposed | `apps/api/app/main.py` allowed credentialed CORS reads from a broad set of Codespaces origins. The API has no sign-in and serves owner data. The Next proxy did not constrain the requested host. | Require trusted API hosts and exact web origins, validate the host at the proxy, keep development on loopback, and send no-store headers. Use private forwarding and keep the API port local. |
| Medium | `apps/web/src/app/api/[...path]/route.ts` logged the upstream URL including query values and forwarded internal network errors to the browser. The native API and Docker command used default access logs. | Keep query strings out of proxy and default API access logs. Send no-store and no-referrer response headers. Configure upstream and reverse-proxy logging with the same rule. |
| Medium | `apps/api/app/credential_vault.py` handled keyring exceptions as fallback cases. A headless Windows credential backend propagated error 1312 and broke three onboarding tests. The backend could also create a new key when an existing vault had lost access to its key. | Reuse a portable key if one exists. Allow a private file fallback for a new vault if Windows cannot write to its credential store. Preserve existing ciphertext and fail explicitly when its key is missing. |
| Medium | The proxy buffered entire write bodies before applying a size limit. The document route read the entire spooled upload into application memory. | Bound bytes read by the proxy and limit the API's read of a spooled document to 10 MiB. Direct FastAPI multipart parsing occurs before that file read. The installed Starlette 0.46.2 is within the affected range for rollover blocking. Upgrade FastAPI and the multipart stack together and rerun upload tests before exposing the service. [Starlette advisory](https://github.com/Kludex/starlette/security/advisories/GHSA-2c2j-9gv5-cj73) |
| Medium, applicable to local AI | Mail and documents are untrusted model inputs. Source checks validate citations and retrieval tools are read-only, but the model can still produce misleading text or surface sensitive excerpts. | Retain explicit action approval, validate model outputs, and evaluate with benign synthetic mail and documents. Adding an external action adapter requires reviewed authorization and idempotency. [OWASP prompt injection guidance](https://cheatsheetseries.owasp.org/cheatsheets/LLM_Prompt_Injection_Prevention_Cheat_Sheet.html) |
| Medium, release gap | The base had no CI, Python constraints vary by package, and Compose uses floating tags for auxiliary services. | The checks workflow runs API fixtures and the locked web build without deployment. Audit dependencies and pin reviewed service images before relying on a reproducible release. |

## Configuration and recovery

- Use `HEYBROSKI_WEB_BASE_URL` for the exact browser origin when it differs from the default localhost address. Include the port if there is one. Restart both services. `HEYBROSKI_API_ALLOWED_HOSTS` adds exact API hostnames without ports, for example an internal reverse proxy hostname. The default covers `localhost`, `127.0.0.1`, and the existing Compose host gateway. Keep custom hosts private and avoid wildcards.
- Keep the database, vault file, and portable key together for a recovery exercise in an isolated directory. Use a private directory and restrictive ACLs on Windows. A Windows credential-store key may require the original OS account. Reconnect the mailbox if the key is irrecoverable. Protect mail and embedding data with OS or disk encryption where appropriate.
- After changing configuration, open the local web app, check the API through `/api/live`, and verify that chat history remains visible. Test a document upload and real OAuth reconnect with a disposable mailbox and a new local data directory.
- No SQLite migration is required. A portable key created by this version can be required for its ciphertext. Preserve the key and verify credential access before reverting on Windows.

## Follow-up findings and review coverage

| Priority | Finding and evidence | Result |
| --- | --- | --- |
| High, confirmed dependency matches | The web registry audit reported two critical, three high, and ten moderate entries. The installed Next.js release is in the advisory range for the image optimizer and response forwarding. The proxy constructs a fresh response from a configured local API and drops upstream framing headers. The PyPI audit also matched the PDF parser, Starlette, the multipart parser and other dependencies. | Disable the unused image optimizer and keep all routes private. Dependency upgrades and audits on the upgraded environment are separate release checks. [Next.js image advisory](https://github.com/advisories/GHSA-2464-fhr4-w9xw) · [Next.js forwarding advisory](https://github.com/advisories/GHSA-pc58-hwjq-p385) · [Starlette advisory](https://github.com/advisories/GHSA-2c2j-9gv5-cj73) |
| Medium, confirmed | Mailbox operations in `app/main.py` checked for a running import, then yielded during vector or SQLite cleanup. Scheduled or manual sync could begin before a purge, disconnect or preferences reset finished. A failed vector cleanup could leave new preferences saved against the old index. Even an interval-only edit discarded imported mail. | Reserve the mailbox across these writes, save changed import scope after cleanup, and update interval changes in place. While reserved, the scheduler skips the mailbox and manual sync receives a retryable 409. API tests check a paused purge, retry after cleanup failure, and retention when only the interval changes. |
| Medium, confirmed | PDF extraction executed synchronously inside the upload handler and could delay unrelated API requests. | Extract text on a worker thread. The regression keeps extraction waiting while a liveness request completes. This change preserves PDF upload behavior. Process isolation and dependency upgrades are still relevant for untrusted files. |

The starting PR commit `69fe63d` had 64 tracked paths. Run `git ls-tree -r --name-only 69fe63d` for the inventory.

| Paths | Review and verification |
| --- | --- |
| `apps/api/` (27) | Traced native setup, exact origin and host handling, OAuth, mail import/change control, credential storage, FTS and vectors, model tools, documents, action approval and repository writes. Contract and fixture coverage comes from `tests/test_api.py`, `tests/test_onboarding.py`, `tests/test_credential_vault.py`, and the retrieval and model tests. |
| `apps/web/` (24) | Traced workspace routing and component calls, stream decoding, same-origin proxy, configuration and package lock. Compared the root and web guides with the actual dependencies and scripts. Browser layout and accessibility details, full interactive smoke coverage and upstream framework internals were outside detailed verification. |
| Root (8), `.github/` (1), `scripts/` (3), `docs/` (1) | Compared dotenv and Compose values with runtime reads, reviewed container and CI entry points, and mapped bootstrap and health checks. `plan.md` describes proposed features. Live Docker networking and OAuth callbacks, mail providers, local model accuracy, and production exposure were outside fixture verification. |

Before relying on a build, check both `/api/live` and the inference-specific `/api/health`, and validate a private smoke test with a disposable data directory. Mailbox and chat acceptance needs separately authorized test accounts and an installed local model. Use synthetic mail documents for regression tests. Never use personal mail as a test fixture.

[Next.js backend-for-frontend guide](https://nextjs.org/docs/app/guides/backend-for-frontend) · [OWASP browser request guidance](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html)

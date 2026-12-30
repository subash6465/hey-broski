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
- No SQLite migration is required. Revert the application and configuration before relaxing the host allowlist. A portable key created by this version can be required for its ciphertext. Preserve the key and verify credential access before reverting on Windows.

The review inventoried all 61 tracked paths at the base. It traced setup and OAuth, mail sync and indexes, retrieval and the tool loop, documents and actions, SQLite, vault storage, the web proxy, frontend entry points, configuration and container setup, and API tests. Presentational styles and dependency internals were outside detailed inspection. Real mailbox behavior, model quality and Docker networking still need runtime verification.

[Next.js backend-for-frontend guide](https://nextjs.org/docs/app/guides/backend-for-frontend) · [OWASP browser request guidance](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html)

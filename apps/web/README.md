# Hey Broski web app

The Next.js App Router UI is the single-owner workspace for mail, documents, and local chat. It needs the FastAPI service. Use the [root setup guide](../../README.md#run-locally-on-windows-no-docker) to start both services.

## Workspace

| Area | Behavior |
| --- | --- |
| Setup and accounts | Complete the owner profile, connect a read-only mailbox, and choose the import window and interval. The workspace opens while the initial import runs. View progress, restart or pause sync, remove local mail, or disconnect the account. |
| Desk and chat | Ask about imported mail and documents. The UI renders status and content from the API's NDJSON stream and displays sources when the API supplies them. |
| Actions | Review and dismiss or approve proposals. An approved supported action creates a local reminder. External calendar and workflow execution remain roadmap items. |
| Vault and history | Upload searchable PDF, TXT, Markdown or CSV files up to 10 MiB and manage saved conversations. Deleting a file removes it from future retrieval. Existing conversation snapshots may still contain excerpts. |

## Code map

- [`src/app/page.tsx`](src/app/page.tsx) coordinates setup, workspace views, requests and state. [`src/app/layout.tsx`](src/app/layout.tsx) supplies the shell and styles.
- [`src/components/`](src/components/) contains onboarding, mailbox accounts and progress, and action-card components.
- [`src/lib/api.ts`](src/lib/api.ts) handles JSON calls and streaming chat events. [`src/lib/types.ts`](src/lib/types.ts) describes the frontend's API types.
- [`src/app/api/[...path]/route.ts`](src/app/api/%5B...path%5D/route.ts) forwards the browser's same-origin API calls to FastAPI. The browser does not need the internal service address. The local dev server binds to loopback. A private forwarded preview needs the exact external origin in `HEYBROSKI_WEB_BASE_URL`.

## Development and troubleshooting

The web project uses npm and its lockfile. From the repository root, an environment with the dependencies installed can run:

```text
npm --prefix apps/web run dev
npm --prefix apps/web run lint
npm --prefix apps/web run build
```

The build verifies TypeScript and generates a standalone server. There is no separate web unit or browser suite in `package.json`. The [API tests](../api/README.md) cover contracts for the proxy's backend. For a local smoke check, confirm the browser can read `/api/live`, then review a synthetic document and the connection status. Use the Ollama health check separately when validating model availability. For a private Codespace or Docker setup, see [local deployment and security](../../docs/security-and-operations.md).

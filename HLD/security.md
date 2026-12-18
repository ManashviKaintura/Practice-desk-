# Security

## Tenancy and authorization

Isolation is enforced on the server in dependency functions (`backend/app/security.py`), not in the UI.

| Check | Rule |
|---|---|
| Authentication | Bearer JWT; user must exist and be active |
| Firm | The resource's `firm_id` must equal the caller's firm |
| Client | Owner/Admin: any client in the firm. Accountant/Client user: only clients with a `ClientMembership` row |
| Write | Upload/retry/delete need `OWNER`, `ADMIN`, `ACCOUNTANT` with access, or `CLIENT_USER` with `can_upload` for upload only |
| Admin | Health, faults, member management: `OWNER`/`ADMIN` |

Any violation returns **403**, and a *missing* resource and a *foreign* resource return the same 403, so IDs cannot be probed for existence. Document, page, image, citation, chat-session and graph endpoints all resolve the document's `client_id` and `firm_id` and call the same checks. Search, chat and the cache filter by `firm_id` + `client_id` inside the query; cache hits are re-validated.

## Authentication

- Passwords hashed with bcrypt. JWT signed with `PD_JWT_SECRET`.
- `PD_JWT_SECRET` has a development default in `config.py` that is **not** safe for production; `.env.example` says to replace it. The compose file reads it from the environment.
- Token lifetime is 8 hours (`PD_JWT_EXPIRE_MINUTES`). There is no refresh or server-side revocation (logout is client-side). Documented limitation.
- Tokens are held in `localStorage`, which is exposed to XSS. Production should use HttpOnly SameSite cookies.

## Upload hardening

- Size cap (`max_upload_mb`, 25): the file is read up to the cap plus one byte and rejected if larger (it is held in memory, so very high concurrency of large uploads would need streaming to disk).
- Extension and **magic-byte** sniffing (PDF/PNG/JPEG); mismatches rejected.
- Filenames sanitized; storage paths are generated from IDs, not user input. `LocalStorage` rejects any resolved path outside its root.
- Original files are served only through authorized endpoints, never as static files.
- Files are parsed by PyMuPDF/pdfplumber/image libraries in the worker. A malicious file could still exploit a parser bug; production should sandbox the worker (no network, read-only filesystem, resource limits).

## Prompt-injection and LLM handling

- Retrieved document text is passed to the LLM as data in a delimited block. Instructions inside documents are not followed as instructions.
- The LLM response must be JSON matching a schema. Every citation id in it is checked against the retrieved set; unknown ids invalidate the answer and the extractive fallback is used.
- The LLM is optional and off by default (`PD_LLM_PROVIDER=none`), so by default no document text leaves the deployment.
- A residual risk remains: a document can try to bias what the LLM says within the cited evidence. Citations let a human check.

## Secrets and logging

- `.env` is git-ignored; only `.env.example` ships, with placeholders.
- Logs use a whitelist of fields. Passwords, tokens, API keys and document contents are never logged. Error responses to clients are generic with a `request_id`; stack traces stay in server logs.
- Seed credentials (`Passw0rd!demo`) are for local demos only.

## Transport and headers

TLS is expected to terminate at a reverse proxy or platform. CORS is restricted to configured origins (`PD_CORS_ORIGINS`). Security headers (CSP, HSTS) are not set by the app; add them at the proxy.

## Threat table

| Threat | Mitigation | Status |
|---|---|---|
| Cross-tenant read via guessed ID | 403 on firm/client mismatch, same response as missing | Tested (`test_security.py`) |
| Cross-tenant leak via cache | Tenant in key and in hydration check | Tested |
| Unapproved doc in search | `searchable` + READY gate | Tested |
| Role escalation | Server-side role checks on every route | Tested |
| Malicious upload | Size/type/magic checks; parser sandboxing | Partial (no sandbox) |
| Brute-force login | None built in | Gap: add rate limiting |
| XSS stealing token | React escaping; no `dangerouslySetInnerHTML` | Partial (localStorage) |
| Secret leakage in logs | Field whitelist | Implemented |
| Dependency vulnerabilities | Not scanned | Gap |

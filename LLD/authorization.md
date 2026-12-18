# Authorization

All checks live in `backend/app/security.py` and are applied as FastAPI dependencies or calls at the top of each route. The UI hides things for convenience; the server is the only authority.

## Principal

`get_principal` decodes the JWT, loads the user, and resolves their firm membership into a `Principal(user, firm_id, role)`. Inactive or unknown users get 401.

## Functions

| Function | Rule |
|---|---|
| `require_firm_membership` | A valid firm membership exists |
| `require_role(p, *roles)` | `p.role` is one of the roles, else 403 |
| `accessible_client_ids(db, p)` | OWNER/ADMIN: all clients in the firm. Others: ids from `client_memberships` |
| `require_client_access(db, p, client_id, write=False)` | Client must belong to `p.firm_id` **and** be in the caller's accessible set. With `write=True`, CLIENT_USER additionally needs `can_upload` (and only upload is open to them) |
| `require_document_access(db, p, document_id, write=False)` | Loads the document, then calls `require_client_access` on its `client_id`. Missing → 403 |

## Policy

- **Missing = foreign = 403.** A 404 for unknown ids and 403 for other tenants' ids would let an attacker enumerate valid ids; both are 403 with the same message.
- Role matrix:

| Action | OWNER/ADMIN | ACCOUNTANT (assigned) | CLIENT_USER (assigned) |
|---|---|---|---|
| See clients | all | assigned | assigned |
| Create client / manage members | yes | no | no |
| Upload | yes | yes | only if `can_upload` |
| Retry / reprocess / delete | yes | yes | no |
| View documents, search, chat, graph | yes | yes | yes |
| Admin health, faults | yes | no | no |

- `GET /chat/{session_id}` additionally requires the session to belong to the caller.
- `GET /citations/{id}` loads the citation, rejects a different firm, then checks client access on its `client_id`, then confirms the document still belongs to that firm and client.
- `document_id` filters in search and chat are verified to be in the same firm and client as the already-authorised workspace.
- Query-level scoping: retrieval, cache and graph queries add `firm_id` and `client_id` predicates themselves, so a bug in a route-level check would still not return another tenant's rows.

## Tests

`backend/tests/test_security.py` (12 tests) covers cross-firm and cross-client access to documents, pages, images, file download, search, chat, graph and citations; role restrictions; and unauthenticated access. Each asserts 403 (not 404, not 200) and that no content is leaked.

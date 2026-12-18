"""Password hashing, JWT handling and the reusable authorization functions."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .db import get_db
from .models import Client, ClientMembership, Document, FirmMembership, FirmRole, User

bearer = HTTPBearer(auto_error=False)
ADMIN_ROLES = (FirmRole.OWNER, FirmRole.ADMIN)


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode()[:72], bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode()[:72], hashed.encode())
    except ValueError:
        return False


def create_token(user_id: str) -> str:
    s = get_settings()
    exp = datetime.now(timezone.utc) + timedelta(minutes=s.jwt_expire_minutes)
    return jwt.encode({"sub": user_id, "exp": exp}, s.jwt_secret, algorithm="HS256")


def decode_token(token: str) -> str:
    try:
        return jwt.decode(token, get_settings().jwt_secret, algorithms=["HS256"])["sub"]
    except jwt.PyJWTError:
        raise HTTPException(401, "Session expired or invalid. Please log in again.")


@dataclass
class Principal:
    user: User
    membership: FirmMembership

    @property
    def firm_id(self) -> str:
        return self.membership.firm_id

    @property
    def role(self) -> FirmRole:
        return self.membership.role

    @property
    def is_admin(self) -> bool:
        return self.role in ADMIN_ROLES


def get_principal(request: Request, creds: HTTPAuthorizationCredentials | None = Depends(bearer),
                  db: Session = Depends(get_db)) -> Principal:
    if creds is None:
        raise HTTPException(401, "Not authenticated.")
    user = db.get(User, decode_token(creds.credentials))
    if not user or not user.is_active:
        raise HTTPException(401, "Account not found or disabled.")
    return require_firm_membership(db, user)


def require_firm_membership(db: Session, user: User) -> Principal:
    m = db.scalars(select(FirmMembership).where(FirmMembership.user_id == user.id)
                   .order_by(FirmMembership.created_at)).first()
    if not m:
        raise HTTPException(403, "Access denied: you are not a member of any firm.")
    return Principal(user, m)


def require_role(principal: Principal, *roles: FirmRole) -> None:
    if principal.role not in roles:
        raise HTTPException(403, "Access denied: your role cannot perform this action.")


def require_client_access(db: Session, principal: Principal, client_id: str, *, write: bool = False) -> Client:
    """Server-side tenant check. Always validates BOTH firm_id and client_id.

    Missing and foreign clients return the same 403 so IDs cannot be probed.
    """
    client = db.get(Client, client_id)
    if client is None or client.firm_id != principal.firm_id:
        raise HTTPException(403, "Access denied.")
    if principal.is_admin:
        return client
    cm = db.scalars(select(ClientMembership).where(
        ClientMembership.client_id == client_id, ClientMembership.user_id == principal.user.id,
        ClientMembership.firm_id == principal.firm_id)).first()
    if cm is None:
        raise HTTPException(403, "Access denied: you are not assigned to this client workspace.")
    if write and principal.role == FirmRole.CLIENT_USER and not cm.can_upload:
        raise HTTPException(403, "Access denied: uploads are not enabled for your account.")
    return client


def require_document_access(db: Session, principal: Principal, document_id: str, *, write: bool = False) -> Document:
    doc = db.get(Document, document_id)
    if doc is None or doc.firm_id != principal.firm_id:
        raise HTTPException(403, "Access denied.")
    require_client_access(db, principal, doc.client_id, write=write)
    return doc


def accessible_client_ids(db: Session, principal: Principal) -> list[str]:
    q = select(Client.id).where(Client.firm_id == principal.firm_id)
    if not principal.is_admin:
        q = q.join(ClientMembership, ClientMembership.client_id == Client.id).where(
            ClientMembership.user_id == principal.user.id)
    return list(db.scalars(q))

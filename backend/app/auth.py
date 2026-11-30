from base64 import urlsafe_b64encode
from hashlib import sha256
from hmac import compare_digest
from secrets import token_urlsafe
from time import time
from urllib.parse import urlencode, urlsplit

import requests
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.id_token import verify_oauth2_token
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .models import OWNER_EMAIL, OWNER_ID, LoginSession, User

SESSION_TTL = 8 * 60 * 60
FLOW_TTL = 600


def digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def google_claims(settings, redirect_uri, code, verifier):
    with requests.Session() as client:
        token = client.post("https://oauth2.googleapis.com/token", data={
            "code": code, "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret.get_secret_value(),
            "redirect_uri": redirect_uri, "grant_type": "authorization_code",
            "code_verifier": verifier,
        }, timeout=8)
        token.raise_for_status()

        def transport(*args, **kwargs):
            return GoogleRequest(session=client)(*args, **(kwargs | {"timeout": 8}))

        return verify_oauth2_token(token.json()["id_token"], transport, settings.google_client_id)


class OwnerAuth:
    def __init__(self, settings, engine):
        self.settings = settings
        self.engine = engine
        self.origin = settings.frontend_origin.rstrip("/")
        url = urlsplit(self.origin)
        self.secure = url.scheme == "https"
        local_dev = not settings.scheduled and url.scheme == "http" and url.hostname in {
            "localhost", "127.0.0.1",
        }
        secret = settings.session_secret.get_secret_value()
        self.ready = bool(
            (self.secure or local_dev) and not url.path and not url.query and not url.fragment
            and url.hostname and len(secret) >= 32 and engine is not None
            and settings.google_client_id and settings.google_client_secret.get_secret_value()
        )
        self.serializer = URLSafeTimedSerializer(
            secret, salt="btc-google-flow", signer_kwargs={"digest_method": sha256},
        )
        self.session_cookie = "__Host-btc-session" if self.secure else "btc-session"
        self.flow_cookie = "__Host-btc-google" if self.secure else "btc-google"
        self.redirect_uri = self.origin + "/api/auth/google/callback"

    def _set_cookie(self, response, name, value, max_age):
        response.set_cookie(
            name, value, max_age=max_age, httponly=True, secure=self.secure,
            samesite="lax", path="/",
        )

    def _clear_cookie(self, response, name):
        response.delete_cookie(name, httponly=True, secure=self.secure, samesite="lax", path="/")

    def require(self, request: Request, *, csrf=False) -> int:
        token = request.cookies.get(self.session_cookie, "")
        if not self.ready or not token:
            raise HTTPException(401, "Sign in required")
        try:
            with Session(self.engine) as session:
                user_id = session.scalar(select(User.id).join(LoginSession).where(
                    LoginSession.token_hash == digest(token), LoginSession.expires_at > int(time()),
                    User.id == OWNER_ID, User.email == OWNER_EMAIL, User.role == "owner",
                    User.active.is_(True), User.google_sub.is_not(None),
                ))
        except SQLAlchemyError:
            raise HTTPException(503, "Sign-in database unavailable") from None
        if user_id is None:
            raise HTTPException(401, "Sign in required")
        if csrf and (request.headers.get("origin") != self.origin or not compare_digest(
            request.headers.get("x-csrf-token", "").encode(), digest("csrf:" + token).encode(),
        )):
            raise HTTPException(403, "Invalid CSRF token")
        return user_id

    def router(self):
        router = APIRouter(prefix="/api/auth")

        @router.get("/google")
        def start():
            if not self.ready:
                raise HTTPException(503, "Google sign-in is not configured")
            state, nonce, verifier = token_urlsafe(32), token_urlsafe(32), token_urlsafe(48)
            challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
            query = urlencode({
                "client_id": self.settings.google_client_id, "redirect_uri": self.redirect_uri,
                "response_type": "code", "scope": "openid email", "state": state,
                "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256",
                "login_hint": OWNER_EMAIL,
            })
            response = RedirectResponse("https://accounts.google.com/o/oauth2/v2/auth?" + query)
            self._set_cookie(response, self.flow_cookie, self.serializer.dumps([state, nonce, verifier]), FLOW_TTL)
            return response

        @router.get("/google/callback")
        def callback(request: Request, code: str = "", state: str = ""):
            denied = RedirectResponse(self.origin + "/?signin=denied", status_code=303)
            self._clear_cookie(denied, self.flow_cookie)
            if not self.ready or not code or not state:
                return denied
            try:
                expected, nonce, verifier = self.serializer.loads(
                    request.cookies.get(self.flow_cookie, ""), max_age=FLOW_TTL,
                )
                if not compare_digest(expected.encode(), state.encode()):
                    return denied
                claims = google_claims(self.settings, self.redirect_uri, code, verifier)
            except (BadData, ValueError, KeyError, GoogleAuthError, requests.RequestException):
                return denied
            subject = claims.get("sub")
            if (
                claims.get("email_verified") is not True or claims.get("email") != OWNER_EMAIL
                or claims.get("nonce") != nonce or not isinstance(subject, str) or not 0 < len(subject) <= 255
                or claims.get("azp", self.settings.google_client_id) != self.settings.google_client_id
            ):
                return denied

            token = token_urlsafe(32)
            now = int(time())
            try:
                with Session(self.engine) as session, session.begin():
                    user = session.get(User, OWNER_ID, with_for_update=True)
                    if (
                        user is None or not user.active or user.role != "owner" or user.email != OWNER_EMAIL
                        or user.google_sub not in {None, subject}
                    ):
                        return denied
                    user.google_sub = subject
                    session.execute(delete(LoginSession).where(LoginSession.expires_at <= now))
                    previous = request.cookies.get(self.session_cookie)
                    if previous:
                        session.execute(delete(LoginSession).where(LoginSession.token_hash == digest(previous)))
                    session.add(LoginSession(token_hash=digest(token), user_id=user.id, expires_at=now + SESSION_TTL))
            except SQLAlchemyError:
                raise HTTPException(503, "Sign-in database unavailable") from None
            response = RedirectResponse(self.origin + "/", status_code=303)
            self._clear_cookie(response, self.flow_cookie)
            self._set_cookie(response, self.session_cookie, token, SESSION_TTL)
            return response

        @router.post("/logout")
        def logout(request: Request):
            self.require(request, csrf=True)
            with Session(self.engine) as session, session.begin():
                session.execute(delete(LoginSession).where(
                    LoginSession.token_hash == digest(request.cookies[self.session_cookie]),
                ))
            response = RedirectResponse(self.origin + "/", status_code=303)
            self._clear_cookie(response, self.session_cookie)
            return response

        return router

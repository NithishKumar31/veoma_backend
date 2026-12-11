import json
from pathlib import Path
from typing import Dict, Any

import firebase_admin
from firebase_admin import auth as firebase_auth, credentials
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from fastapi import HTTPException, status

from ..config import (
    FIREBASE_PROJECT_ID,
    FIREBASE_CREDENTIALS_PATH,
    FIREBASE_CREDENTIALS_JSON,
)

_GOOGLE_REQUEST = google_requests.Request()


def _has_service_account() -> bool:
    if FIREBASE_CREDENTIALS_JSON:
        return True
    if FIREBASE_CREDENTIALS_PATH and Path(FIREBASE_CREDENTIALS_PATH).is_file():
        return True
    return False


def _get_firebase_app() -> firebase_admin.App:
    """Initialize and return the singleton Firebase Admin app (when service account is configured)."""
    if firebase_admin._apps:
        return firebase_admin.get_app()

    if FIREBASE_CREDENTIALS_JSON:
        try:
            cert_dict = json.loads(FIREBASE_CREDENTIALS_JSON)
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Invalid FIREBASE_CREDENTIALS_JSON configuration.",
            ) from exc
        cred = credentials.Certificate(cert_dict)
        return firebase_admin.initialize_app(cred)

    if FIREBASE_CREDENTIALS_PATH:
        cred_path = Path(FIREBASE_CREDENTIALS_PATH)
        if not cred_path.is_file():
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="FIREBASE_CREDENTIALS_PATH file not found.",
            )
        cred = credentials.Certificate(str(cred_path))
        return firebase_admin.initialize_app(cred)

    if FIREBASE_PROJECT_ID:
        return firebase_admin.initialize_app(options={"projectId": FIREBASE_PROJECT_ID})

    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Firebase authentication is not configured on the server.",
    )


def verify_firebase_id_token(id_token: str) -> Dict[str, Any]:
    """Verify a Firebase ID token and return its decoded claims."""
    if not _has_service_account():
        if not FIREBASE_PROJECT_ID:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Firebase authentication is not configured on the server.",
            )
        try:
            return google_id_token.verify_firebase_token(
                id_token,
                _GOOGLE_REQUEST,
                audience=FIREBASE_PROJECT_ID,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired Firebase ID token.",
                headers={"WWW-Authenticate": "Bearer"},
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Unable to verify Firebase token with Firebase Auth.",
            ) from exc

    app = _get_firebase_app()
    try:
        return firebase_auth.verify_id_token(id_token, app=app)
    except firebase_auth.ExpiredIdTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Firebase token has expired. Please sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except (firebase_auth.InvalidIdTokenError, firebase_auth.RevokedIdTokenError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Firebase ID token.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to verify Firebase token with Firebase Auth.",
        ) from exc

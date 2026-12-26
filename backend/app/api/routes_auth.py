import asyncio
import hashlib
import logging
import os
import re
import secrets
from typing import Optional
from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel
from app.core.db import get_vendor, update_vendor_fields
from app.core.network import get_base_url
from app.api.routes_vendor import (
    DEFAULT_VENDOR_NAME,
    DEFAULT_VENDOR_UPI_ID,
    VENDORS,
    generate_vendor_id_from_email,
)

logger = logging.getLogger("printpulse.auth")
router = APIRouter()


def get_google_web_client_id() -> Optional[str]:
    return os.getenv("GOOGLE_WEB_CLIENT_ID") or os.getenv("GOOGLE_CLIENT_ID")


def is_mock_auth_allowed() -> bool:
    return os.getenv("ALLOW_MOCK_AUTH", "false").strip().lower() == "true"


class GoogleAuthRequest(BaseModel):
    token: Optional[str] = None
    id_token: Optional[str] = None
    email: Optional[str] = None


def generate_vendor_id(email: str, sub: Optional[str] = None) -> str:
    """
    Derives a deterministic, URL-safe vendor_id directly from the verified email prefix
    or Google sub claim, ensuring unique multi-vendor namespaces.
    """
    if email and "@" in email:
        handle = email.strip().lower().split("@")[0].strip()
        sanitized = re.sub(r"[^a-z0-9_-]+", "_", handle).strip("_")
        if sanitized:
            return sanitized
    if sub and sub.strip():
        sanitized_sub = re.sub(r"[^a-z0-9_-]+", "", sub.strip().lower())
        if sanitized_sub:
            return f"vendor_{sanitized_sub[:12]}"
    return generate_vendor_id_from_email(email)


def _matches_vendor_owner(existing: dict, cleaned_email: str, sub: Optional[str]) -> bool:
    if not existing:
        return True
    existing_email = str(existing.get("email") or "").strip().lower()
    existing_sub = str(existing.get("google_sub") or existing.get("sub") or "").strip()
    if existing_email and existing_email != cleaned_email:
        return False
    if existing_sub and sub and existing_sub != str(sub):
        return False
    return True


def _resolve_unique_vendor_id(cleaned_email: str, sub: Optional[str]) -> tuple:
    """Avoids cross-domain and pre-registration collisions by verifying owner on every candidate."""
    base_id = generate_vendor_id(cleaned_email, sub=sub)
    existing = get_vendor(base_id) or VENDORS.get(base_id) or {}
    if _matches_vendor_owner(existing, cleaned_email, sub):
        return base_id, existing

    digest = hashlib.sha256(cleaned_email.encode("utf-8")).hexdigest()
    for length in (6, 8, 12, 16):
        candidate_id = f"{base_id}_{digest[:length]}"
        candidate_existing = get_vendor(candidate_id) or VENDORS.get(candidate_id) or {}
        if _matches_vendor_owner(candidate_existing, cleaned_email, sub):
            return candidate_id, candidate_existing

    # Guaranteed unique fallback
    for idx in range(1, 1000):
        candidate_id = f"{base_id}_{digest[:12]}_{idx}"
        candidate_existing = get_vendor(candidate_id) or VENDORS.get(candidate_id) or {}
        if _matches_vendor_owner(candidate_existing, cleaned_email, sub):
            return candidate_id, candidate_existing
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Unable to allocate a unique vendor identifier.",
    )


async def upsert_vendor_in_db(vendor_record: dict) -> None:
    """
    Optional hook for MongoDB via Prisma when installed and configured.
    Never logs or persists plaintext session tokens.
    """
    try:
        from prisma import Prisma
        db = Prisma()
        try:
            if not db.is_connected():
                await db.connect()
            await db.vendor.upsert(
                where={"email": vendor_record["email"]},
                data={
                    "create": {
                        "vendorId": vendor_record["vendor_id"],
                        "googleSub": str(vendor_record.get("google_sub") or ""),
                        "email": vendor_record["email"],
                        "name": vendor_record.get("name") or "",
                        "shopName": vendor_record.get("shop_name") or "",
                        "picture": vendor_record.get("picture") or "",
                        "sessionToken": vendor_record.get("session_token_hash") or "",
                    },
                    "update": {
                        "googleSub": str(vendor_record.get("google_sub") or ""),
                        "name": vendor_record.get("name") or "",
                        "picture": vendor_record.get("picture") or "",
                        "sessionToken": vendor_record.get("session_token_hash") or "",
                    },
                },
            )
        finally:
            if db.is_connected():
                await db.disconnect()
    except ImportError:
        pass
    except Exception as exc:
        logger.debug("Optional Prisma vendor upsert skipped: %s", exc)


@router.post("/google")
async def verify_google_auth(payload: GoogleAuthRequest, request: Request):
    """
    Verifies the shopkeeper's Google ID token via google.oauth2.id_token.verify_oauth2_token.
    Mock bypass is disabled unless ALLOW_MOCK_AUTH=true is explicitly configured.
    """
    token = payload.id_token or payload.token
    email = payload.email
    sub = None
    name = None
    picture = ""

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Google authentication token.",
        )

    token_str = token.strip()
    token_clean = token_str.lower()

    # 1. Mock token bypass ONLY when explicitly enabled for local test suites
    is_mock = False
    if is_mock_auth_allowed():
        if token_str.startswith("mock_token_"):
            is_mock = True
            mock_email = token_str[len("mock_token_"):].strip().lower()
            if "@" in mock_email:
                email = mock_email
            sub = f"sub_{email or 'mock'}"
            name = (email.split("@")[0].replace("_", " ").title()) if email else "PrintPulse Vendor"
        elif token_clean in ("mock_google_token", "mock_valid_token", "mock_token", "test_token"):
            is_mock = True
            email = (payload.email or "shopkeeper@gmail.com").strip().lower()
            sub = f"sub_{email}"
            name = "Shopkeeper"

    # 2. Production Google OAuth ID token verification via google-auth library
    if not is_mock:
        try:
            from google.oauth2 import id_token
            from google.auth.transport import requests as google_requests

            client_id = get_google_web_client_id()
            if not client_id:
                logger.warning("GOOGLE_WEB_CLIENT_ID is not set; Google token audience cannot be strictly checked.")
            request_adapter = google_requests.Request()
            idinfo = await asyncio.to_thread(
                id_token.verify_oauth2_token,
                token_str,
                request_adapter,
                audience=client_id,
            )
            if idinfo.get("email_verified") is not True:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Google account email is not verified.",
                )
            email = idinfo.get("email")
            sub = idinfo.get("sub")
            name = idinfo.get("name") or idinfo.get("given_name") or "PrintPulse Vendor"
            picture = idinfo.get("picture") or ""

            if not email:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Google token does not contain an email claim.",
                )
        except HTTPException:
            raise
        except ValueError as val_err:
            logger.warning("Google ID token verification rejected: %s", val_err)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Google token verification failed.",
            )
        except Exception:
            logger.exception("Unexpected error during Google ID token verification")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid Google ID token.",
            )

    if not email or "@" not in email:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unable to verify shopkeeper identity from Google token.",
        )

    cleaned_email = email.strip().lower()
    vendor_id, existing = _resolve_unique_vendor_id(cleaned_email, sub)
    is_onboarded = bool(existing.get("onboarded") or existing.get("onboarding_completed"))
    upi_id = existing.get("upi_id") or DEFAULT_VENDOR_UPI_ID
    vendor_name = (
        existing.get("vendor_name")
        if is_onboarded and existing.get("vendor_name")
        else (name or existing.get("vendor_name") or existing.get("name") or DEFAULT_VENDOR_NAME)
    )
    shop_name = existing.get("shop_name") or f"{vendor_name}'s Print Shop"
    final_picture = picture or existing.get("picture") or ""
    bw_price = float(existing.get("bw_price", 2.0))
    color_price = float(existing.get("color_price", 10.0))

    session_token = f"pp_sess_{secrets.token_urlsafe(32)}"
    session_token_hash = hashlib.sha256(session_token.encode("utf-8")).hexdigest()

    # Atomically merge auth fields onto SQLite's fresh record so concurrent UPI/pricing edits are preserved.
    vendor_record = update_vendor_fields(
        vendor_id,
        {
            "google_sub": sub,
            "sub": sub,
            "email": cleaned_email,
            "picture": final_picture,
            "session_token_hash": session_token_hash,
            "status": "authenticated",
        },
        defaults={
            "name": vendor_name,
            "vendor_name": vendor_name,
            "shop_name": shop_name,
            "upi_id": upi_id,
            "bw_price": bw_price,
            "color_price": color_price,
            "onboarded": is_onboarded,
            "onboarding_completed": is_onboarded,
        },
        preserve_session_hash=False,
    )
    VENDORS[vendor_id] = vendor_record

    # Reflect the atomically merged profile fields in the response.
    vendor_name = vendor_record.get("vendor_name") or vendor_name
    shop_name = vendor_record.get("shop_name") or shop_name
    upi_id = vendor_record.get("upi_id") or upi_id
    bw_price = float(vendor_record.get("bw_price", bw_price))
    color_price = float(vendor_record.get("color_price", color_price))
    is_onboarded = bool(vendor_record.get("onboarded") or vendor_record.get("onboarding_completed"))

    await upsert_vendor_in_db(vendor_record)

    shop_url = f"{get_base_url(request)}/shop/{vendor_id}"

    return {
        "status": "authenticated",
        "vendor_id": vendor_id,
        "email": cleaned_email,
        "name": vendor_name,
        "vendor_name": vendor_name,
        "shop_name": shop_name,
        "picture": final_picture,
        "upi_id": upi_id,
        "bw_price": bw_price,
        "color_price": color_price,
        "onboarded": is_onboarded,
        "onboarding_completed": is_onboarded,
        "session_token": session_token,
        "shop_url": shop_url,
        "vendor": {
            "vendor_id": vendor_id,
            "google_sub": sub,
            "email": cleaned_email,
            "name": vendor_name,
            "vendor_name": vendor_name,
            "shop_name": shop_name,
            "picture": final_picture,
            "upi_id": upi_id,
            "bw_price": bw_price,
            "color_price": color_price,
            "onboarded": is_onboarded,
            "onboarding_completed": is_onboarded,
        },
    }

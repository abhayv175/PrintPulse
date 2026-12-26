import hashlib
import hmac
import math
import os
import re
from collections import defaultdict
from typing import Dict, List, Optional
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field
from app.core.db import (
    get_orders_by_vendor,
    get_vendor as db_get_vendor,
    normalize_vendor_id,
    update_vendor_fields,
    vendor_exists,
)

router = APIRouter()

DEFAULT_VENDOR_UPI_ID = os.getenv("DEFAULT_VENDOR_UPI_ID", "shop@okaxis")
DEFAULT_VENDOR_NAME = os.getenv("DEFAULT_VENDOR_NAME", "PrintPulse Kiosk")
DEFAULT_BW_PRICE = float(os.getenv("DEFAULT_BW_PRICE", "2.0"))
DEFAULT_COLOR_PRICE = float(os.getenv("DEFAULT_COLOR_PRICE", "10.0"))

# In-memory vendor registry: {vendor_id: {"vendor_id", "email", "upi_id", "vendor_name", "bw_price", "color_price"}}
VENDORS: Dict[str, dict] = {}

EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$")
UPI_REGEX = re.compile(r"^[a-zA-Z0-9._-]{2,256}@[a-zA-Z0-9.-]{2,64}$")


def verify_vendor_session(vendor_id: str, request: Request) -> None:
    """
    Verifies Authorization: Bearer <session_token> against stored SHA-256 hash
    when ENFORCE_VENDOR_AUTH=true. Kept opt-in until installed tester APKs roll out
    the new Authorization header.
    """
    if os.getenv("ENFORCE_VENDOR_AUTH", "false").strip().lower() != "true":
        return
    clean_id = normalize_vendor_id(vendor_id)
    auth_header = request.headers.get("authorization", "")
    if not auth_header.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing vendor bearer token.",
        )
    token = auth_header[7:].strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Empty vendor bearer token.",
        )
    # Read directly from SQLite so multi-worker deployments never validate against a stale cache.
    record = db_get_vendor(clean_id) or VENDORS.get(clean_id)
    stored_hash = str((record or {}).get("session_token_hash") or "")
    candidate_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if not stored_hash or not hmac.compare_digest(stored_hash, candidate_hash):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid vendor session token.",
        )


class RegisterVendorRequest(BaseModel):
    email: str
    upi_id: Optional[str] = None
    vendor_name: Optional[str] = None


class UpdateVendorUpiRequest(BaseModel):
    upi_id: str
    vendor_name: Optional[str] = None


class UpdateVendorPricingRequest(BaseModel):
    bw_price: float = Field(ge=0.01, le=1000, allow_inf_nan=False)
    color_price: float = Field(ge=0.01, le=1000, allow_inf_nan=False)


class VendorOnboardingRequest(BaseModel):
    shop_name: str
    bw_price: float = Field(ge=0.01, le=1000, allow_inf_nan=False)
    color_price: float = Field(ge=0.01, le=1000, allow_inf_nan=False)
    upi_id: str
    vendor_name: Optional[str] = None


def _patch_vendor_profile(
    vendor_id: str,
    updates: dict,
    *,
    defaults: Optional[dict] = None,
) -> dict:
    """
    Atomically merges only changed fields into SQLite's current vendor record while
    preserving session_token_hash and unrelated fields from concurrent workers.
    """
    if not normalize_vendor_id(vendor_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid vendor ID.",
        )
    merged = update_vendor_fields(
        vendor_id,
        updates,
        defaults=defaults,
        preserve_session_hash=True,
    )
    clean_id = merged.get("vendor_id", "")
    if clean_id:
        VENDORS[clean_id] = merged
    return merged


def _public_vendor_profile(profile: dict) -> dict:
    return {
        k: v
        for k, v in profile.items()
        if k not in ("session_token", "session_token_hash")
    }


def get_vendor_profile(vendor_id: str) -> dict:
    """
    Returns an existing vendor record (SQLite first, then memory) or transient default UPI
    settlement & pricing details without registering unknown/typo vendor IDs in SQLite.
    """
    clean_id = normalize_vendor_id(vendor_id) or "kiosk"
    stored = db_get_vendor(clean_id)
    if stored:
        existing = dict(stored)
        VENDORS[clean_id] = existing
    else:
        cached = VENDORS.get(clean_id)
        existing = dict(cached) if cached else None
    if existing:
        if not existing.get("upi_id"):
            existing["upi_id"] = DEFAULT_VENDOR_UPI_ID
        if not existing.get("vendor_name"):
            existing["vendor_name"] = DEFAULT_VENDOR_NAME
        if "bw_price" not in existing:
            existing["bw_price"] = DEFAULT_BW_PRICE
        if "color_price" not in existing:
            existing["color_price"] = DEFAULT_COLOR_PRICE
        if "onboarded" not in existing:
            existing["onboarded"] = False
        if "onboarding_completed" not in existing:
            existing["onboarding_completed"] = False
        return existing

    return {
        "vendor_id": clean_id,
        "upi_id": DEFAULT_VENDOR_UPI_ID,
        "vendor_name": DEFAULT_VENDOR_NAME,
        "bw_price": DEFAULT_BW_PRICE,
        "color_price": DEFAULT_COLOR_PRICE,
        "onboarded": False,
        "onboarding_completed": False,
    }


def generate_vendor_id_from_email(email: str) -> str:
    """
    Derive a URL- and filesystem-safe vendor ID from an email address prefix.
    Strips @domain, lowercases, replaces dots/special chars with '_', and
    falls back to a deterministic hash prefix only if the sanitized slug is empty.
    """
    cleaned = email.strip().lower()
    raw_handle = cleaned.split("@")[0].strip()
    sanitized = re.sub(r"[^a-z0-9_-]+", "_", raw_handle).strip("_")
    if sanitized:
        return sanitized
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:8]
    return f"vendor_{digest}"


generate_vendor_id = generate_vendor_id_from_email


class ConnectionManager:
    """Manages active WebSocket connections per vendor or exact order ID."""

    def __init__(self, normalize_keys: bool = True):
        self.normalize_keys = normalize_keys
        self.active_connections: Dict[str, List[WebSocket]] = defaultdict(list)

    async def connect(self, vendor_id: str, websocket: WebSocket):
        await websocket.accept()
        key = normalize_vendor_id(vendor_id) if self.normalize_keys else vendor_id
        self.active_connections[key].append(websocket)

    def disconnect(self, vendor_id: str, websocket: WebSocket):
        keys = (
            dict.fromkeys([vendor_id, normalize_vendor_id(vendor_id)])
            if self.normalize_keys
            else [vendor_id]
        )
        for key in keys:
            if key in self.active_connections:
                if websocket in self.active_connections[key]:
                    self.active_connections[key].remove(websocket)
                if not self.active_connections[key]:
                    del self.active_connections[key]

    def is_connected(self, vendor_id: str) -> bool:
        """Returns True if the target currently has at least one active WebSocket connection."""
        raw = str(vendor_id).strip()
        if not self.normalize_keys:
            return bool(self.active_connections.get(vendor_id) or self.active_connections.get(raw))
        norm = normalize_vendor_id(vendor_id)
        clean = os.path.basename(raw)
        return bool(
            self.active_connections.get(norm)
            or self.active_connections.get(clean)
            or self.active_connections.get(raw)
        )

    async def broadcast_to_vendor(self, vendor_id: str, message: dict):
        keys = (
            dict.fromkeys([vendor_id, normalize_vendor_id(vendor_id)])
            if self.normalize_keys
            else [vendor_id]
        )
        targets = [key for key in keys if key and key in self.active_connections]
        for key in targets:
            for connection in list(self.active_connections.get(key, [])):
                try:
                    await connection.send_json(message)
                except Exception:
                    self.disconnect(key, connection)


manager = ConnectionManager()


async def broadcast_job(vendor_id: str, job_data: dict):
    """Async helper to push incoming order payloads to the vendor's active WebSocket."""
    await manager.broadcast_to_vendor(vendor_id, job_data)


@router.post("/register")
async def register_vendor(payload: RegisterVendorRequest, request: Request):
    email = payload.email.strip()
    if not EMAIL_REGEX.match(email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid email format. Please provide a valid email address.",
        )

    base_vendor_id = generate_vendor_id(email)
    vendor_id = base_vendor_id
    existing = db_get_vendor(base_vendor_id) or VENDORS.get(base_vendor_id) or {}
    existing_email = str(existing.get("email") or "").strip().lower() if existing else ""
    if existing and existing_email and existing_email != email.lower():
        digest = hashlib.sha256(email.lower().encode("utf-8")).hexdigest()
        matched_id = None
        matched_record = None
        candidates = [f"{base_vendor_id}_{digest[:length]}" for length in (6, 8, 12, 16)]
        candidates.extend(
            f"{base_vendor_id}_{digest[:12]}_{idx}" for idx in range(1, 1000)
        )
        for cand_id in candidates:
            cand = db_get_vendor(cand_id) or VENDORS.get(cand_id) or {}
            if not cand:
                continue
            cand_email = str(cand.get("email") or "").strip().lower()
            if cand_email == email.lower():
                matched_id = cand_id
                matched_record = cand
                break
        if matched_id and matched_record is not None:
            vendor_id = matched_id
            existing = matched_record
            existing_email = email.lower()
        else:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Vendor ID is already registered to a different email address.",
            )
    requested_upi = (payload.upi_id or "").strip()
    requested_name = (payload.vendor_name or "").strip()
    reg_updates: dict = {}
    reg_defaults: dict = {
        "upi_id": DEFAULT_VENDOR_UPI_ID,
        "vendor_name": DEFAULT_VENDOR_NAME,
    }
    if existing:
        # Never allow unauthenticated /register to overwrite an existing vendor's settlement details.
        stored_hash = str(existing.get("session_token_hash") or "")
        tries_mutation = bool(
            (requested_upi and requested_upi != existing.get("upi_id"))
            or (requested_name and requested_name != existing.get("vendor_name"))
        )
        if tries_mutation:
            auth_header = request.headers.get("authorization", "")
            token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
            candidate_hash = hashlib.sha256(token.encode("utf-8")).hexdigest() if token else ""
            if not stored_hash or not candidate_hash or not hmac.compare_digest(stored_hash, candidate_hash):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Authentication is required to update an existing vendor's settlement details.",
                )
        verify_vendor_session(vendor_id, request)
        # Only persist fields explicitly supplied by this request so omitted fields keep stored values.
        if requested_upi:
            reg_updates["upi_id"] = requested_upi
        if requested_name:
            reg_updates["vendor_name"] = requested_name
    else:
        reg_updates["upi_id"] = requested_upi or DEFAULT_VENDOR_UPI_ID
        reg_updates["vendor_name"] = requested_name or DEFAULT_VENDOR_NAME
    if not existing_email:
        reg_updates["email"] = email.lower()
    saved = _patch_vendor_profile(vendor_id, reg_updates, defaults=reg_defaults)

    return {
        "vendor_id": vendor_id,
        "upi_id": saved.get("upi_id") or DEFAULT_VENDOR_UPI_ID,
        "vendor_name": saved.get("vendor_name") or DEFAULT_VENDOR_NAME,
        "portal_url": f"/shop/{vendor_id}",
    }


@router.get("/{vendor_id}/status")
async def get_vendor_status(vendor_id: str):
    """Returns whether the vendor is registered and currently connected via WebSocket."""
    clean_id = normalize_vendor_id(vendor_id)
    exists = bool(clean_id and (clean_id in VENDORS or vendor_exists(clean_id)))
    online = bool(clean_id and manager.is_connected(clean_id))
    return {
        "vendor_id": clean_id,
        "exists": exists,
        "online": online,
    }


@router.get("/{vendor_id}/profile")
async def get_vendor(vendor_id: str):
    return _public_vendor_profile(get_vendor_profile(vendor_id))


@router.patch("/{vendor_id}/upi")
@router.post("/{vendor_id}/upi")
async def update_vendor_upi(vendor_id: str, payload: UpdateVendorUpiRequest, request: Request):
    verify_vendor_session(vendor_id, request)
    upi_clean = payload.upi_id.strip()
    if not UPI_REGEX.match(upi_clean):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid UPI VPA format (expected handle@bank, e.g. shop@okaxis).",
        )
    updates = {"upi_id": upi_clean}
    if payload.vendor_name and payload.vendor_name.strip():
        updates["vendor_name"] = payload.vendor_name.strip()
    saved = _patch_vendor_profile(vendor_id, updates)
    return _public_vendor_profile(saved)


@router.patch("/{vendor_id}/onboard")
@router.post("/{vendor_id}/onboard")
async def onboard_vendor(vendor_id: str, payload: VendorOnboardingRequest, request: Request):
    """
    Saves shop name, print rates, and verified UPI ID during initial vendor onboarding.
    Updates the in-memory profile and persists it in SQLite.
    """
    verify_vendor_session(vendor_id, request)
    clean_id = normalize_vendor_id(vendor_id)
    if not clean_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid vendor ID.",
        )

    clean_shop = payload.shop_name.strip()
    if not clean_shop:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Shop name cannot be empty.",
        )

    if not math.isfinite(payload.bw_price) or not math.isfinite(payload.color_price) or payload.bw_price <= 0 or payload.color_price <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Print prices must be positive finite numbers greater than 0.",
        )

    upi_clean = payload.upi_id.strip()
    if not UPI_REGEX.match(upi_clean):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid UPI VPA format (expected handle@bank, e.g. shop@okaxis).",
        )

    resolved_name = (payload.vendor_name or "").strip() or clean_shop
    saved = _patch_vendor_profile(
        clean_id,
        {
            "shop_name": clean_shop,
            "vendor_name": resolved_name,
            "name": resolved_name,
            "bw_price": round(float(payload.bw_price), 2),
            "color_price": round(float(payload.color_price), 2),
            "upi_id": upi_clean,
            "onboarded": True,
            "onboarding_completed": True,
        },
    )

    return {
        "success": True,
        "vendor_id": clean_id,
        "shop_name": saved["shop_name"],
        "vendor_name": saved["vendor_name"],
        "bw_price": saved["bw_price"],
        "color_price": saved["color_price"],
        "upi_id": saved["upi_id"],
        "onboarded": True,
        "onboarding_completed": True,
    }


@router.get("/{vendor_id}/pricing")
async def get_vendor_pricing(vendor_id: str):
    """Returns the vendor's active per-page print rates for B&W and Color."""
    profile = get_vendor_profile(vendor_id)
    return {
        "vendor_id": profile["vendor_id"],
        "bw_price": float(profile.get("bw_price", DEFAULT_BW_PRICE)),
        "color_price": float(profile.get("color_price", DEFAULT_COLOR_PRICE)),
    }


@router.post("/{vendor_id}/pricing")
async def update_vendor_pricing(
    vendor_id: str,
    payload: UpdateVendorPricingRequest,
    request: Request,
):
    """Updates the shopkeeper's per-page printing rates."""
    verify_vendor_session(vendor_id, request)
    if not math.isfinite(payload.bw_price) or not math.isfinite(payload.color_price) or payload.bw_price <= 0 or payload.color_price <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Print rates must be positive finite numbers greater than 0.",
        )

    saved = _patch_vendor_profile(
        vendor_id,
        {
            "bw_price": round(float(payload.bw_price), 2),
            "color_price": round(float(payload.color_price), 2),
        },
    )

    return {
        "vendor_id": saved["vendor_id"],
        "bw_price": saved["bw_price"],
        "color_price": saved["color_price"],
        "message": "Print rates updated successfully.",
    }


@router.get("/{vendor_id}/stats")
async def get_vendor_stats(vendor_id: str, request: Request):
    """
    Returns daily session revenue and page volume breakdown
    (B&W vs. Color) calculated strictly from completed orders.
    """
    verify_vendor_session(vendor_id, request)
    clean_id = normalize_vendor_id(vendor_id)
    session_revenue = 0.0
    bw_pages_printed = 0
    color_pages_printed = 0
    completed_orders = 0

    for order in get_orders_by_vendor(clean_id):
        if str(order.get("status") or "").lower() == "completed":
            completed_orders += 1
            session_revenue += float(order.get("total_amount", 0.0))
            docs = order.get("documents", [])
            if docs:
                for doc in docs:
                    p = int(doc.get("pages", 1)) * int(doc.get("copies", 1))
                    if doc.get("is_color"):
                        color_pages_printed += p
                    else:
                        bw_pages_printed += p
            else:
                p = int(order.get("total_pages") or order.get("pages") or 1)
                if order.get("color_mode") == "color":
                    color_pages_printed += p
                else:
                    bw_pages_printed += p

    return {
        "vendor_id": clean_id,
        "session_revenue": round(session_revenue, 2),
        "bw_pages_printed": bw_pages_printed,
        "color_pages_printed": color_pages_printed,
        "completed_orders": completed_orders,
    }


@router.get("/{vendor_id}/history")
async def get_vendor_history_endpoint(vendor_id: str, request: Request):
    """
    Returns completed print orders for a given vendor, sorted newest-first with
    UPI payer name and payment timestamps for the vendor app History tab.
    """
    verify_vendor_session(vendor_id, request)
    from app.api.routes_orders import get_vendor_order_history
    return await get_vendor_order_history(vendor_id, request)


@router.delete("/{vendor_id}/history")
async def delete_vendor_history(vendor_id: str, request: Request):
    """
    Deletes all completed and rejected orders for that vendor_id from the database
    (leaving any active/pending queue orders untouched), and cleans up any cached disk files.
    Returns 200 OK.
    """
    verify_vendor_session(vendor_id, request)
    from app.api.routes_upload import ORDERS, delete_order_files, save_orders_to_disk

    clean_vendor_id = normalize_vendor_id(vendor_id)
    orders_to_delete = []

    for order in get_orders_by_vendor(clean_vendor_id):
        oid = order.get("order_id")
        if not oid:
            continue
        st = (order.get("status") or "").lower()
        pst = (order.get("payment_status") or "").upper()
        # Delete only settled history: completed, rejected, or cancelled
        if st in ("completed", "rejected", "cancelled") or pst in ("COMPLETED", "REJECTED"):
            orders_to_delete.append(oid)

    deleted_count = 0
    for oid in orders_to_delete:
        order = ORDERS.pop(oid, None)
        if order:
            try:
                delete_order_files(oid, order)
            except Exception:
                pass
            deleted_count += 1

    if deleted_count > 0:
        save_orders_to_disk()

    # Also permanently clean up from Prisma MongoDB if running
    try:
        from prisma import Prisma
        db = Prisma()
        if not db.is_connected():
            await db.connect()
        await db.printjob.delete_many(
            where={
                "vendor_id": clean_vendor_id,
                "status": {"in": ["completed", "rejected", "cancelled"]},
            }
        )
    except Exception:
        pass

    return {
        "success": True,
        "message": f"Deleted {deleted_count} completed/rejected order history record(s) for vendor '{clean_vendor_id}'.",
        "deleted_count": deleted_count,
        "vendor_id": clean_vendor_id,
    }


@router.websocket("/ws/vendor/{vendor_id}")
async def websocket_vendor(websocket: WebSocket, vendor_id: str):
    await manager.connect(vendor_id, websocket)
    try:
        while True:
            # Keep the socket open; handle ping / client messages
            await websocket.receive_text()
    except (WebSocketDisconnect, Exception):
        manager.disconnect(vendor_id, websocket)

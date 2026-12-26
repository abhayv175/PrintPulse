import asyncio
import io
import json
import logging
import math
import mimetypes
import os
import re
import shutil
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from PIL import Image, ImageOps, UnidentifiedImageError
from pypdf import PdfReader, PdfWriter
import pymupdf
from app.core.network import get_base_url
from app.core.pricing import build_upi_uri, compute_order_amount
from app.core.pdf_processor import build_print_ready_pdf, parse_page_range
from app.api.routes_vendor import get_vendor_profile, manager

logger = logging.getLogger("printpulse.upload")
router = APIRouter()

# PyMuPDF is not thread-safe; serialize all PDF rendering/assembly onto one dedicated worker.
_PDF_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="printpulse-pdf")


async def _run_pdf_task(fn, *args, **kwargs):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_PDF_EXECUTOR, lambda: fn(*args, **kwargs))


def _extract_doc_id_from_filename(order_id: str, filepath: str) -> Optional[str]:
    fname = os.path.basename(filepath)
    prefix = f"{order_id}_"
    if fname.startswith(prefix):
        stem = os.path.splitext(fname[len(prefix):])[0]
        return stem or None
    return None

UPLOAD_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

DEFAULT_HOST_URL = get_base_url()

MAX_FILES_PER_ORDER = 10
MAX_FILE_SIZE_BYTES = 25 * 1024 * 1024  # 25 MB per file
MAX_PDF_PAGES = 200
MAX_COPIES = 100
Image.MAX_IMAGE_PIXELS = 40_000_000
ORDER_ID_REGEX = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Persistent SQLite-backed order store (replaces legacy orders_store.json)
from app.core.db import ORDERS, normalize_vendor_id, save_orders_to_disk, transition_order_status


def _is_safe_subpath(base_dir: str, candidate: str) -> bool:
    try:
        base_real = os.path.realpath(base_dir)
        cand_real = os.path.realpath(candidate)
        return os.path.commonpath([base_real, cand_real]) == base_real
    except (ValueError, OSError):
        return False


def _detect_magic_format(header: bytes) -> Optional[Tuple[str, str]]:
    """Returns (canonical_ext, canonical_mime) from magic bytes, or None if disallowed."""
    if header.startswith(b"%PDF-"):
        return ".pdf", "application/pdf"
    if header.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return ".webp", "image/webp"
    return None


def _save_validated_upload(
    upload_file: UploadFile,
    dest_dir: str,
    stem: str,
    allow_webp: bool = False,
) -> Tuple[str, str, str]:
    """
    Streams an uploaded file with size cap, validates magic bytes (never trusting client
    Content-Type or extension), verifies image integrity, and saves as {stem}{canonical_ext}.
    Returns (filepath, canonical_ext, canonical_mime).
    """
    head = upload_file.file.read(16)
    detected = _detect_magic_format(head)
    if detected is None or (detected[0] == ".webp" and not allow_webp):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Unsupported file content for '{upload_file.filename}'. Only valid PDF, JPG, and PNG files are allowed.",
        )

    canonical_ext, canonical_mime = detected
    dest_filename = f"{stem}{canonical_ext}"
    dest_path = os.path.join(dest_dir, dest_filename)
    if not _is_safe_subpath(dest_dir, dest_path):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid upload destination path.",
        )

    written = len(head)
    try:
        with open(dest_path, "wb") as out:
            if head:
                out.write(head)
            while True:
                chunk = upload_file.file.read(65536)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_FILE_SIZE_BYTES:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail=f"File '{upload_file.filename}' exceeds the 25 MB limit.",
                    )
                out.write(chunk)
        if canonical_ext != ".pdf":
            try:
                with Image.open(dest_path) as img:
                    img.verify()
            except Image.DecompressionBombError:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail=f"Image '{upload_file.filename}' exceeds maximum allowed resolution.",
                )
            except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Corrupted or invalid image '{upload_file.filename}'.",
                )
    except HTTPException:
        if os.path.exists(dest_path):
            os.remove(dest_path)
        raise
    except Exception:
        if os.path.exists(dest_path):
            os.remove(dest_path)
        logger.exception("Failed saving uploaded file '%s'", upload_file.filename)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to save '{upload_file.filename}'.",
        )

    return dest_path, canonical_ext, canonical_mime


def _cleanup_paths(paths: List[str]) -> None:
    for path in paths:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


def _parse_safe_int(val, fallback: int, label: str, min_val: int = 1, max_val: int = MAX_COPIES) -> int:
    if val is None or val == "":
        return fallback
    if isinstance(val, bool):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid {label}: expected an integer.",
        )
    if isinstance(val, float) and (not math.isfinite(val) or not val.is_integer()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid {label}: expected an integer.",
        )
    try:
        parsed = int(val)
    except (ValueError, TypeError, OverflowError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid {label}: expected an integer.",
        )
    if parsed < min_val or parsed > max_val:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} must be between {min_val} and {max_val}.",
        )
    return parsed


# Bounded set of recently cancelled order IDs so disk-only orders cancelled mid-assembly return HTTP 410.
_CANCELLED_ORDER_IDS: dict = {}
_MAX_CANCELLED_TRACKED = 2048


def _mark_order_cancelled(order_id: str) -> None:
    if not order_id:
        return
    _CANCELLED_ORDER_IDS.pop(order_id, None)
    _CANCELLED_ORDER_IDS[order_id] = True
    while len(_CANCELLED_ORDER_IDS) > _MAX_CANCELLED_TRACKED:
        _CANCELLED_ORDER_IDS.pop(next(iter(_CANCELLED_ORDER_IDS)), None)


def _order_has_source_files(order: dict) -> bool:
    for f in (order.get("files") or []):
        if f and isinstance(f, str) and os.path.isfile(f):
            return True
    order_vendor_id = normalize_vendor_id(order.get("vendor_id", ""))
    for doc in (order.get("documents") or []):
        if not isinstance(doc, dict):
            continue
        staged_path = doc.get("staged_path")
        if staged_path and isinstance(staged_path, str) and os.path.isfile(staged_path):
            return True
        staged_file = os.path.basename(str(doc.get("staged_file", "")))
        if staged_file:
            cand = os.path.join(UPLOAD_DIR, order_vendor_id, staged_file)
            if _is_safe_subpath(UPLOAD_DIR, cand) and os.path.isfile(cand):
                return True
            alt = os.path.join(UPLOAD_DIR, staged_file)
            if _is_safe_subpath(UPLOAD_DIR, alt) and os.path.isfile(alt):
                return True
    return False


def _is_order_cancelled_or_gone(clean_order_id: str, had_stored_order: bool) -> bool:
    if clean_order_id in _CANCELLED_ORDER_IDS:
        return True
    fresh_order = ORDERS.get(clean_order_id)
    if had_stored_order and fresh_order is None:
        return True
    if not fresh_order:
        return False
    fresh_status = str(fresh_order.get("status") or "").lower()
    if fresh_status in ("cancelled", "rejected"):
        return True
    if fresh_status == "completed" and not _order_has_source_files(fresh_order):
        return True
    return False


@router.post("/batch-upload")
async def batch_upload_documents(
    request: Request,
    vendor_id: str = Form(...),
    files: List[UploadFile] = File(...),
    copies: int = Form(default=1),
    is_color: bool = Form(default=False),
    page_range: Optional[str] = Form(default="all"),
    orientation: Optional[str] = Form(default="portrait"),
    auto_delete_after_print: Optional[bool] = Form(default=False),
    items_config: Optional[str] = Form(default=None),
):
    if not files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No files selected.",
        )
    if len(files) > MAX_FILES_PER_ORDER:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Maximum {MAX_FILES_PER_ORDER} files allowed per order.",
        )
    copies = _parse_safe_int(copies, 1, "copies", 1, MAX_COPIES)

    # Parse optional per-document copies/color overrides from customer portal
    parsed_configs: List[dict] = []
    if items_config:
        try:
            loaded = json.loads(items_config)
            if not isinstance(loaded, list):
                raise ValueError("items_config must be a list")
            parsed_configs = loaded
        except (ValueError, TypeError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid items_config JSON.",
            )

    # Sanitize and normalize vendor_id consistently with Google Auth slug generation
    clean_vendor_id = normalize_vendor_id(vendor_id)
    if not clean_vendor_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid vendor ID.",
        )

    vendor_upload_dir = os.path.join(UPLOAD_DIR, clean_vendor_id)
    if not _is_safe_subpath(UPLOAD_DIR, vendor_upload_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid vendor ID.",
        )
    os.makedirs(vendor_upload_dir, exist_ok=True)

    vendor = get_vendor_profile(clean_vendor_id)
    bw_price = float(vendor.get("bw_price", 2.0))
    color_price = float(vendor.get("color_price", 10.0))
    base_url = get_base_url(request)

    order_id = f"ORD-{uuid.uuid4().hex[:12].upper()}"
    processed_files = []
    saved_filepaths = []

    for idx, file in enumerate(files):
        if not file.filename:
            continue

        doc_id = str(uuid.uuid4())
        stem = f"{order_id}_{doc_id}"
        upload_task = asyncio.create_task(
            asyncio.to_thread(_save_validated_upload, file, vendor_upload_dir, stem, True)
        )
        try:
            staged_filepath, file_ext, canonical_mime = await asyncio.shield(upload_task)
            saved_filepaths.append(staged_filepath)
        except asyncio.CancelledError:
            while not upload_task.done():
                try:
                    await asyncio.shield(upload_task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not upload_task.cancelled():
                try:
                    res = upload_task.result()
                    if res and res[0]:
                        saved_filepaths.append(res[0])
                except Exception:
                    pass
            _cleanup_paths(saved_filepaths)
            raise
        except HTTPException:
            _cleanup_paths(saved_filepaths)
            raise

        staged_filename = os.path.basename(staged_filepath)

        # Compute page count (1 for images, actual count for PDFs)
        total_pages = 1
        if canonical_mime == "application/pdf":
            try:
                def _count_pdf_pages(path: str) -> int:
                    with open(path, "rb") as pf:
                        reader = PdfReader(pf)
                        return len(reader.pages)
                total_pages = await asyncio.to_thread(_count_pdf_pages, staged_filepath)
                if total_pages == 0:
                    raise ValueError("PDF has 0 pages.")
                if total_pages > MAX_PDF_PAGES:
                    _cleanup_paths(saved_filepaths)
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"PDF '{file.filename}' has {total_pages} pages (max {MAX_PDF_PAGES}).",
                    )
            except asyncio.CancelledError:
                _cleanup_paths(saved_filepaths)
                raise
            except HTTPException:
                raise
            except Exception:
                _cleanup_paths(saved_filepaths)
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Corrupted or invalid PDF '{file.filename}'.",
                )

        # Calculate individual item pricing (honor per-item config when supplied)
        item_cfg = parsed_configs[idx] if idx < len(parsed_configs) and isinstance(parsed_configs[idx], dict) else {}
        try:
            item_copies = _parse_safe_int(item_cfg.get("copies", copies), copies, "copies", 1, MAX_COPIES)
        except HTTPException:
            _cleanup_paths(saved_filepaths)
            raise
        item_is_color = bool(item_cfg.get("is_color", is_color))
        item_page_range = str(item_cfg.get("page_range", page_range or "all")).strip() or "all"
        default_orient = (orientation or "portrait").strip().lower()
        if default_orient not in ("portrait", "landscape"):
            default_orient = "portrait"
        item_orientation = str(item_cfg.get("orientation", default_orient)).strip().lower()
        if item_orientation not in ("portrait", "landscape"):
            item_orientation = default_orient
        try:
            effective_pages = (
                len(parse_page_range(item_page_range, total_pages))
                if canonical_mime == "application/pdf"
                else 1
            )
            pricing = compute_order_amount(
                pages=effective_pages,
                copies=item_copies,
                is_color=item_is_color,
                bw_rate=bw_price,
                color_rate=color_price,
            )
        except ValueError as exc:
            _cleanup_paths(saved_filepaths)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            )

        file_size_kb = round(os.path.getsize(staged_filepath) / 1024, 1)

        processed_files.append(
            {
                "doc_id": doc_id,
                "original_filename": os.path.basename(file.filename),
                "staged_file": staged_filename,
                "staged_path": f"/uploads/{clean_vendor_id}/{staged_filename}",
                "download_url": f"{base_url}/api/documents/{order_id}/download?doc_id={doc_id}",
                "pages": pricing.pages,
                "copies": pricing.copies,
                "is_color": pricing.is_color,
                "page_range": item_page_range,
                "orientation": item_orientation,
                "rate_per_page": pricing.rate_per_page,
                "total_amount": pricing.total_amount,
                "size_kb": file_size_kb,
            }
        )

    if not processed_files:
        _cleanup_paths(saved_filepaths)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No valid files were uploaded.",
        )

    total_amount = round(sum(item["total_amount"] for item in processed_files), 2)
    total_pages = sum(item["pages"] * item["copies"] for item in processed_files)
    total_copies = sum(item["copies"] for item in processed_files)
    has_color = any(item["is_color"] for item in processed_files)
    primary_orientation = (
        processed_files[0]["orientation"]
        if processed_files
        else (orientation or "portrait").strip().lower()
    )
    if primary_orientation not in ("portrait", "landscape"):
        primary_orientation = "portrait"
    transaction_ref = f"TXN_{order_id}"
    try:
        upi_uri = build_upi_uri(
            vendor_vpa=vendor["upi_id"],
            vendor_name=vendor["vendor_name"],
            total_amount=total_amount,
            order_id=order_id,
            transaction_ref=transaction_ref,
        )
    except ValueError as exc:
        _cleanup_paths(saved_filepaths)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )

    auto_delete_flag = False
    if auto_delete_after_print is not None:
        if isinstance(auto_delete_after_print, bool):
            auto_delete_flag = auto_delete_after_print
        elif isinstance(auto_delete_after_print, str):
            auto_delete_flag = auto_delete_after_print.strip().lower() in ("true", "1", "yes")

    # Store order info for order lifecycle, UPI verification, and cancellation
    ORDERS[order_id] = {
        "order_id": order_id,
        "vendor_id": clean_vendor_id,
        "files": saved_filepaths,
        "documents": processed_files,
        "total_amount": total_amount,
        "pages": total_pages,
        "total_pages": total_pages,
        "copies": total_copies,
        "color_mode": "color" if has_color else "bw",
        "page_range": (page_range or "all").strip() or "all",
        "orientation": primary_orientation,
        "auto_delete_after_print": auto_delete_flag,
        "download_url": f"{base_url}/api/documents/{order_id}/download",
        "print_ready_url": f"{base_url}/api/documents/{order_id}/print-ready",
        "transaction_ref": transaction_ref,
        "upi_uri": upi_uri,
        "created_at": datetime.now(),
        "status": "awaiting_payment",
        "locked_amount": total_amount,
        "cart_invalidated": False,
    }
    save_orders_to_disk()

    return {
        "order_id": order_id,
        "vendor_id": clean_vendor_id,
        "uploaded_documents": processed_files,
        "total_amount": total_amount,
        "total_pages": total_pages,
        "copies": total_copies,
        "color_mode": "color" if has_color else "bw",
        "page_range": (page_range or "all").strip() or "all",
        "orientation": primary_orientation,
        "auto_delete_after_print": auto_delete_flag,
        "download_url": f"{base_url}/api/documents/{order_id}/download",
        "print_ready_url": f"{base_url}/api/documents/{order_id}/print-ready",
        "transaction_ref": transaction_ref,
        "upi_uri": upi_uri,
        "status": "awaiting_payment",
        "locked_amount": total_amount,
        "cart_invalidated": False,
    }


def delete_order_files(order_id: str, order: Optional[dict] = None) -> List[str]:
    """
    Permanently deletes all staged files and compiled artifacts associated with an order
    matching {order_id}_* or {order_id}.* or paths in order['files'] inside UPLOAD_DIR.
    """
    clean_order_id = os.path.basename(str(order_id or "").strip())
    if not clean_order_id or not ORDER_ID_REGEX.match(clean_order_id):
        return []
    deleted_files = []
    if not order and clean_order_id in ORDERS:
        order = ORDERS.get(clean_order_id)

    # 1. Clean tracked files from order dictionary (strictly inside UPLOAD_DIR)
    if order:
        for filepath in order.get("files", []):
            if not filepath or not _is_safe_subpath(UPLOAD_DIR, filepath):
                continue
            try:
                if os.path.isfile(filepath):
                    os.remove(filepath)
                    deleted_files.append(os.path.basename(filepath))
            except (FileNotFoundError, OSError):
                pass

    # 2. Clean any staged files in vendor directories matching {order_id}_* or {order_id}.*
    if os.path.exists(UPLOAD_DIR):
        for v_dir_name in os.listdir(UPLOAD_DIR):
            v_dir = os.path.join(UPLOAD_DIR, v_dir_name)
            if os.path.isdir(v_dir) and _is_safe_subpath(UPLOAD_DIR, v_dir):
                for fname in os.listdir(v_dir):
                    if fname.startswith(f"{clean_order_id}_") or fname.startswith(f"{clean_order_id}."):
                        fpath = os.path.join(v_dir, fname)
                        if not _is_safe_subpath(UPLOAD_DIR, fpath):
                            continue
                        try:
                            os.remove(fpath)
                            if fname not in deleted_files:
                                deleted_files.append(fname)
                        except (FileNotFoundError, OSError):
                            pass
    return deleted_files


@router.post("/orders/{order_id}/cancel")
@router.post("/orders/{order_id}/invalidate")
async def cancel_order(order_id: str):
    """
    Cancels an order, marks cart_invalidated=True, and permanently deletes order-related files matching {order_id}_* from disk.
    Broadcasts the cancellation event to the vendor's active WebSocket connection.
    """
    clean_order_id = os.path.basename(str(order_id or "").strip())
    if not ORDER_ID_REGEX.match(clean_order_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid order ID format.",
        )

    order = ORDERS.get(clean_order_id)
    vendor_id = order.get("vendor_id") if order else None
    deleted_files = []
    if order:
        updated, err = transition_order_status(
            clean_order_id, "cancelled", {"cart_invalidated": True}
        )
        if err == "invalid_transition":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Order '{clean_order_id}' cannot be cancelled from its current state.",
            )
        if err == "terminal_state":
            fresh = ORDERS.get(clean_order_id)
            fresh_status = str((fresh or {}).get("status") or "").lower()
            if fresh_status == "completed":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Order '{clean_order_id}' is already completed and cannot be cancelled.",
                )
            if fresh_status == "rejected":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Order '{clean_order_id}' is already rejected and cannot be cancelled.",
                )
            if fresh:
                order = fresh
        elif updated:
            order = updated
        deleted_files = delete_order_files(clean_order_id, order)
    else:
        deleted_files = delete_order_files(clean_order_id, None)

    if not order and not deleted_files:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Order '{clean_order_id}' not found.",
        )

    _mark_order_cancelled(clean_order_id)

    # Notify vendor WebSocket about cancellation
    if vendor_id:
        try:
            await manager.broadcast_to_vendor(
                vendor_id,
                {
                    "event": "ORDER_CANCELLED",
                    "order_id": clean_order_id,
                    "vendor_id": vendor_id,
                    "message": f"Order {clean_order_id} was cancelled and staged files were removed.",
                },
            )
        except Exception:
            pass

    return {
        "status": "cancelled",
        "order_id": clean_order_id,
        "vendor_id": vendor_id,
        "deleted_files": deleted_files,
        "message": f"Order '{clean_order_id}' has been cancelled and staged files were deleted.",
    }


def _collect_order_print_entries(order_id: str) -> tuple:
    """Resolves staged filepaths and metadata for `order_id` from memory or disk."""
    clean_order_id = os.path.basename(order_id.strip())
    if not ORDER_ID_REGEX.match(clean_order_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid order ID format.",
        )
    order = ORDERS.get(clean_order_id)
    document_entries = []

    if order:
        curr_status = str(order.get("status") or "").lower()
        if curr_status in ("cancelled", "rejected"):
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail=f"Order '{clean_order_id}' was {curr_status}.",
            )

        order_vendor_id = normalize_vendor_id(order.get("vendor_id", ""))
        order_color_mode = order.get("color_mode", "bw")
        order_copies = int(order.get("copies") or 1)
        order_page_range = order.get("page_range") or "all"
        order_orientation = (order.get("orientation") or "portrait").strip().lower()

        for doc in order.get("documents", []):
            staged_file = os.path.basename(str(doc.get("staged_file", "")))
            if not staged_file:
                continue
            fpath = os.path.join(UPLOAD_DIR, order_vendor_id, staged_file)
            if not _is_safe_subpath(UPLOAD_DIR, fpath) or not os.path.exists(fpath):
                alt_path = os.path.join(UPLOAD_DIR, staged_file)
                if _is_safe_subpath(UPLOAD_DIR, alt_path) and os.path.exists(alt_path):
                    fpath = alt_path
            if not os.path.exists(fpath):
                v_dir = os.path.join(UPLOAD_DIR, order_vendor_id)
                if os.path.isdir(v_dir) and _is_safe_subpath(UPLOAD_DIR, v_dir):
                    for fn in sorted(os.listdir(v_dir)):
                        if (
                            fn == staged_file
                            or fn.endswith(f"_{staged_file}")
                            or (doc.get("doc_id") and doc["doc_id"] in fn)
                        ):
                            cand = os.path.join(v_dir, fn)
                            if _is_safe_subpath(UPLOAD_DIR, cand):
                                fpath = cand
                                break
            if _is_safe_subpath(UPLOAD_DIR, fpath) and os.path.isfile(fpath):
                doc_is_color = bool(doc.get("is_color", False)) if "is_color" in doc else (order_color_mode == "color")
                document_entries.append(
                    {
                        "filepath": fpath,
                        "copies": max(1, min(MAX_COPIES, int(doc.get("copies") or order_copies or 1))),
                        "is_color": doc_is_color,
                        "color_mode": "color" if doc_is_color else "bw",
                        "page_range": doc.get("page_range") or order_page_range,
                        "orientation": (doc.get("orientation") or order_orientation or "portrait").strip().lower(),
                        "doc_id": doc.get("doc_id"),
                        "original_filename": doc.get("original_filename"),
                    }
                )

        if not document_entries and order.get("files"):
            order_files = list(order["files"])
            per_file_copies = max(1, min(MAX_COPIES, order_copies)) if len(order_files) == 1 else 1
            for fpath in order_files:
                if _is_safe_subpath(UPLOAD_DIR, fpath) and os.path.isfile(fpath):
                    document_entries.append(
                        {
                            "filepath": fpath,
                            "copies": per_file_copies,
                            "is_color": order_color_mode.lower() == "color",
                            "color_mode": order_color_mode.lower(),
                            "page_range": order_page_range,
                            "orientation": order_orientation,
                            "doc_id": _extract_doc_id_from_filename(clean_order_id, fpath),
                        }
                    )

        if document_entries:
            return document_entries, order_color_mode, order_copies, order_page_range, order_orientation
        if curr_status == "completed":
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail=f"Source files for completed order '{clean_order_id}' were removed.",
            )

    # Fallback: scan UPLOAD_DIR for files matching {order_id}_*
    matching_files = []
    if clean_order_id and os.path.exists(UPLOAD_DIR):
        for entry_name in sorted(os.listdir(UPLOAD_DIR)):
            vpath = os.path.join(UPLOAD_DIR, entry_name)
            if os.path.isdir(vpath) and _is_safe_subpath(UPLOAD_DIR, vpath):
                for fname in sorted(os.listdir(vpath)):
                    if fname.startswith(f"{clean_order_id}_"):
                        cand = os.path.join(vpath, fname)
                        if _is_safe_subpath(UPLOAD_DIR, cand):
                            matching_files.append(cand)
            elif entry_name.startswith(f"{clean_order_id}_") and _is_safe_subpath(UPLOAD_DIR, vpath):
                matching_files.append(vpath)

    fallback_color = "bw"
    fallback_copies = 1
    fallback_page_range = "all"
    fallback_orientation = "portrait"
    if order:
        fallback_color = order.get("color_mode", "bw")
        fallback_orientation = (order.get("orientation") or "portrait").strip().lower()
        fallback_copies = max(1, min(MAX_COPIES, int(order.get("copies") or 1)))
        fallback_page_range = order.get("page_range") or "all"

    per_fallback_copies = fallback_copies if len(matching_files) == 1 else 1
    for fpath in matching_files:
        document_entries.append(
            {
                "filepath": fpath,
                "copies": per_fallback_copies,
                "is_color": fallback_color.lower() == "color",
                "color_mode": fallback_color.lower(),
                "page_range": fallback_page_range,
                "orientation": fallback_orientation,
                "doc_id": _extract_doc_id_from_filename(clean_order_id, fpath),
            }
        )

    return document_entries, fallback_color, fallback_copies, fallback_page_range, fallback_orientation


def assemble_order_pdf(
    document_entries: List[dict],
    order_id: str,
    default_color_mode: str = "bw",
    default_copies: int = 1,
    default_orientation: str = "portrait",
) -> bytes:
    """
    Renders all image and PDF items into a single master PDF document:
      - Images (.png, .jpg, .jpeg, .webp): Sized to full-bleed standard A4 Portrait
        (595.28 x 841.89 pt) or A4 Landscape (841.89 x 595.28 pt) with 20pt margins,
        proportional scaling, and grayscale conversion if B&W.
      - PDFs: Slices requested page range, converted to grayscale if B&W.
      - Repeats pages per each item's copy count.
    """
    master_writer = PdfWriter()

    for entry in document_entries:
        fpath = entry.get("filepath", "")
        if not fpath or not os.path.exists(fpath):
            raise FileNotFoundError(
                "One or more staged files were removed before PDF assembly completed."
            )

        item_copies = max(1, int(entry.get("copies") or default_copies or 1))
        item_color_mode = (
            entry.get("color_mode")
            or ("color" if entry.get("is_color") else default_color_mode)
            or "bw"
        ).strip().lower()
        is_bw = item_color_mode == "bw"
        page_range = entry.get("page_range", "all")

        ext = os.path.splitext(fpath)[1].lower()
        item_pages = []

        if ext in (".png", ".jpg", ".jpeg", ".webp"):
            with Image.open(fpath) as raw_img:
                raw_img = ImageOps.exif_transpose(raw_img)
                raw_img.info.pop("dpi", None)
                raw_img.info.pop("icc_profile", None)

                if raw_img.mode in ("RGBA", "LA") or (
                    raw_img.mode == "P" and "transparency" in raw_img.info
                ):
                    raw_rgba = raw_img.convert("RGBA")
                    bg = Image.new("RGBA", raw_rgba.size, (255, 255, 255, 255))
                    bg.paste(raw_rgba, (0, 0), raw_rgba)
                    processed_img = bg.convert("RGB")
                else:
                    processed_img = raw_img.convert("RGB")

                # Resolve orientation: explicit entry orientation > default_orientation > aspect ratio
                item_orient = (
                    entry.get("orientation")
                    or default_orientation
                    or ("landscape" if processed_img.width > processed_img.height else "portrait")
                ).strip().lower()

                if item_orient == "landscape":
                    page_w, page_h = 841.89, 595.28
                else:
                    page_w, page_h = 595.28, 841.89

                margin = 20.0
                avail_w = page_w - (2 * margin)
                avail_h = page_h - (2 * margin)

                img_w, img_h = processed_img.size
                scale = min(avail_w / img_w, avail_h / img_h)
                draw_w = img_w * scale
                draw_h = img_h * scale
                x = (page_w - draw_w) / 2
                y = (page_h - draw_h) / 2

                # Sharpen/rescale source image into high-res buffer
                max_w = int(page_w * 300 / 72)
                max_h = int(page_h * 300 / 72)
                processed_img.thumbnail((max_w, max_h), Image.Resampling.LANCZOS)
                if is_bw:
                    processed_img = processed_img.convert("L")

                img_buf = io.BytesIO()
                processed_img.save(img_buf, format="PNG")
                img_bytes = img_buf.getvalue()

                # Embed centered onto fixed standard A4 PDF page
                with pymupdf.open() as doc:
                    page = doc.new_page(width=page_w, height=page_h)
                    content_rect = pymupdf.Rect(x, y, x + draw_w, y + draw_h)
                    page.insert_image(
                        content_rect, stream=img_bytes, keep_proportion=True
                    )
                    pdf_bytes = doc.tobytes()

                reader = PdfReader(io.BytesIO(pdf_bytes))
                item_pages = list(reader.pages)

        elif ext == ".pdf":
            if not is_bw:
                with open(fpath, "rb") as pf:
                    raw_pdf = pf.read()
                reader = PdfReader(io.BytesIO(raw_pdf))
                indices = parse_page_range(page_range, len(reader.pages))
                item_pages = [reader.pages[i] for i in indices]
            else:
                with pymupdf.open(fpath) as doc:
                    indices = parse_page_range(page_range, len(doc))
                    with pymupdf.open() as out_doc:
                        for idx in indices:
                            src_page = doc[idx]
                            pix = src_page.get_pixmap(colorspace=pymupdf.csGRAY, dpi=200)
                            new_p = out_doc.new_page(
                                width=src_page.rect.width, height=src_page.rect.height
                            )
                            new_p.insert_image(
                                new_p.rect,
                                stream=pix.tobytes("png"),
                                keep_proportion=True,
                            )
                        pdf_bytes = out_doc.tobytes()
                reader = PdfReader(io.BytesIO(pdf_bytes))
                item_pages = list(reader.pages)
        else:
            continue

        for _ in range(item_copies):
            for p in item_pages:
                master_writer.add_page(p)

    if len(master_writer.pages) == 0:
        raise ValueError(
            f"No printable pages could be assembled for order '{order_id}'."
        )

    out_io = io.BytesIO()
    master_writer.write(out_io)
    return out_io.getvalue()


@router.api_route("/{order_id}/download", methods=["GET", "HEAD"])
async def download_order_document(order_id: str, doc_id: Optional[str] = None):
    """
    Assembles all files attached to `order_id` into a single print-ready PDF
    with grayscale conversion for B&W and copy count expansion.
    Streams back the merged PDF as StreamingResponse.
    """
    clean_order_id = os.path.basename(order_id.strip())
    had_stored_order = ORDERS.get(clean_order_id) is not None
    try:
        (
            document_entries,
            order_color_mode,
            order_copies,
            order_page_range,
            order_orientation,
        ) = _collect_order_print_entries(clean_order_id)

        if not document_entries:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Uploaded document for order '{order_id}' not found.",
            )

        if doc_id:
            filtered = [d for d in document_entries if d.get("doc_id") == doc_id]
            if not filtered:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Document '{doc_id}' not found in order '{clean_order_id}'.",
                )
            document_entries = filtered

        pdf_bytes = await _run_pdf_task(
            assemble_order_pdf,
            document_entries=document_entries,
            order_id=clean_order_id,
            default_color_mode=order_color_mode,
            default_copies=order_copies,
            default_orientation=order_orientation,
        )
        # Re-check order wasn't cancelled or purged mid-assembly
        if _is_order_cancelled_or_gone(clean_order_id, had_stored_order):
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail=f"Order '{clean_order_id}' is no longer available.",
            )

        safe_filename = f"{clean_order_id}.pdf"
        return StreamingResponse(
            io.BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'inline; filename="{safe_filename}"',
                "Content-Length": str(len(pdf_bytes)),
                "Cache-Control": "no-store",
            },
        )
    except HTTPException:
        raise
    except Exception:
        if _is_order_cancelled_or_gone(clean_order_id, had_stored_order):
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail=f"Order '{clean_order_id}' is no longer available.",
            )
        logger.exception("Failed to assemble PDF for order '%s'", clean_order_id)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "error": "Failed to assemble order documents into print-ready PDF",
                "order_id": clean_order_id,
            },
        )


@router.get("/{order_id}/print-ready")
async def get_print_ready_pdf(
    order_id: str,
    page_range: Optional[str] = None,
    color_mode: Optional[str] = None,
    copies: Optional[int] = None,
):
    """
    Pre-processes the order's staged documents into a print-ready A4/PDF stream:
      - Filters pages per saved or requested `page_range`
      - Converts pages/images to DeviceGray monochrome when `color_mode == 'bw'`
      - Repeats the page sequence `copies` times so one-tap printing outputs all copies
    """
    if copies is not None and (copies < 1 or copies > MAX_COPIES):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"copies must be between 1 and {MAX_COPIES}.",
        )
    clean_order_id = os.path.basename(order_id.strip())
    had_stored_order = ORDERS.get(clean_order_id) is not None
    (
        document_entries,
        order_color_mode,
        order_copies,
        order_page_range,
        order_orientation,
    ) = _collect_order_print_entries(order_id)

    if not document_entries:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No staged files found for order '{order_id}'.",
        )

    try:
        pdf_bytes = await _run_pdf_task(
            build_print_ready_pdf,
            document_entries=document_entries,
            order_color_mode=order_color_mode,
            order_copies=order_copies,
            order_page_range=order_page_range,
            override_copies=copies,
            override_color_mode=color_mode,
            override_page_range=page_range,
        )
        # Re-check order wasn't cancelled or purged while worker was generating the PDF
        if _is_order_cancelled_or_gone(clean_order_id, had_stored_order):
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail=f"Order '{order_id}' is no longer available.",
            )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except Exception:
        if _is_order_cancelled_or_gone(clean_order_id, had_stored_order):
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail=f"Order '{order_id}' is no longer available.",
            )
        logger.exception("Failed to prepare print-ready PDF for order '%s'", order_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to prepare print-ready PDF.",
        )

    safe_order_id = os.path.basename(order_id.strip())
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{safe_order_id}_print_ready.pdf"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/preview-pdf")
async def preview_document_pdf(
    file: Optional[UploadFile] = File(default=None),
    files: Optional[List[UploadFile]] = File(default=None),
    color_mode: str = Form(default="bw"),
    is_color: bool = Form(default=False),
    orientation: str = Form(default="portrait"),
    page_range: Optional[str] = Form(default="all"),
    items_config: Optional[str] = Form(default=None),
):
    """
    Renders an exact preview PDF of the uploaded file(s) applying
    the customer's selected orientation, color mode (B&W/Color), and page range
    with standard A4 dimensions (595.28 x 841.89 pt or 841.89 x 595.28 pt)
    and 20pt margins, identical to the print spooler output.
    """
    upload_files: List[UploadFile] = []
    if file and file.filename:
        upload_files.append(file)
    if files:
        for f in files:
            if f.filename:
                upload_files.append(f)

    if not upload_files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No files provided for preview.",
        )
    if len(upload_files) > MAX_FILES_PER_ORDER:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Maximum {MAX_FILES_PER_ORDER} files allowed per preview.",
        )

    parsed_configs: List[dict] = []
    if items_config:
        try:
            loaded = json.loads(items_config)
            if isinstance(loaded, list):
                parsed_configs = loaded
        except (ValueError, TypeError):
            parsed_configs = []

    default_color = "color" if is_color or color_mode.lower() == "color" else "bw"
    default_orient = (orientation or "portrait").strip().lower()
    if default_orient not in ("portrait", "landscape"):
        default_orient = "portrait"

    document_entries: List[dict] = []
    try:
        with tempfile.TemporaryDirectory(prefix="printpulse_prev_") as temp_dir:
            for idx, f in enumerate(upload_files):
                tmp_path, _, _ = await asyncio.to_thread(
                    _save_validated_upload, f, temp_dir, f"prev_{idx}", True
                )
                cfg = (
                    parsed_configs[idx]
                    if idx < len(parsed_configs) and isinstance(parsed_configs[idx], dict)
                    else {}
                )
                item_orient = str(cfg.get("orientation", default_orient)).strip().lower()
                if item_orient not in ("portrait", "landscape"):
                    item_orient = default_orient
                item_is_color = bool(
                    cfg.get("is_color", is_color or (color_mode.lower() == "color"))
                )
                item_color_mode = "color" if item_is_color else "bw"
                item_page_range = str(cfg.get("page_range", page_range or "all")).strip() or "all"

                document_entries.append(
                    {
                        "filepath": tmp_path,
                        "copies": 1,
                        "color_mode": item_color_mode,
                        "is_color": item_is_color,
                        "orientation": item_orient,
                        "page_range": item_page_range,
                        "original_filename": os.path.basename(f.filename or "preview"),
                    }
                )

            pdf_bytes = await _run_pdf_task(
                assemble_order_pdf,
                document_entries=document_entries,
                order_id="PREVIEW",
                default_color_mode=default_color,
                default_copies=1,
                default_orientation=default_orient,
            )

        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": 'inline; filename="exact_print_preview.pdf"',
                "Content-Length": str(len(pdf_bytes)),
                "Cache-Control": "no-store",
            },
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except Exception:
        logger.exception("Failed to generate print preview")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate print preview.",
        )

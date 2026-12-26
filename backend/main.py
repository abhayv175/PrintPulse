import asyncio
import hashlib
import hmac
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from app.api.routes_upload import router as upload_router
from app.api.routes_vendor import router as vendor_router, websocket_vendor, get_vendor_profile, manager
from app.core.db import init_db, cleanup_expired_orders, normalize_vendor_id, vendor_exists
from app.api.routes_auth import router as auth_router
from app.api.routes_orders import router as orders_router, websocket_order_status
from app.core.network import get_lan_ip, get_base_url, udp_discovery


async def _periodic_cleanup_loop():
    """Runs every 15 minutes to purge orders and PDF files older than 24 hours."""
    while True:
        try:
            await asyncio.sleep(900)  # 15 minutes
            purged = cleanup_expired_orders(ttl_hours=24)
            if purged > 0:
                print(f"[Cleanup] Purged {purged} expired order(s) and their files from disk.")
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[Cleanup] Error during periodic 24h cleanup: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifecycle manager: initializes SQLite database, runs discovery, and handles 24h cleanup loop."""
    init_db()
    # Initial cleanup pass on startup
    purged = cleanup_expired_orders(ttl_hours=24)
    if purged > 0:
        print(f"[Cleanup] Startup: Purged {purged} expired order(s) and files from disk.")

    lan_ip = get_lan_ip()
    base_url = get_base_url()
    print("\n" + "=" * 62)
    print("  PrintPulse Backend Active (SQLite Storage)")
    print(f"  LAN Serving URL    : {base_url}")
    print(f"  Customer Web Portal: {base_url}/shop/<vendor_id>")
    print("  UDP Discovery Beacon: Listening on port 8002")
    print("=" * 62 + "\n")
    udp_discovery.start()
    cleanup_task = asyncio.create_task(_periodic_cleanup_loop())
    try:
        yield
    finally:
        cleanup_task.cancel()
        try:
            await cleanup_task
        except asyncio.CancelledError:
            pass
        udp_discovery.stop()


app = FastAPI(
    title="PrintPulse API",
    description="Automated Kiosk & Shop Print-on-Demand Backend",
    version="1.0.0",
    lifespan=lifespan,
)

raw_cors_origins = os.getenv("CORS_ORIGINS", "").strip()
cors_origins = [o.strip() for o in raw_cors_origins.split(",") if o.strip()] if raw_cors_origins else ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=(cors_origins != ["*"]),
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    return response


# Directories
BASE_DIR = os.path.dirname(__file__)
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")
STATIC_DIR = os.path.join(BASE_DIR, "static")
UPLOADS_DIR = os.path.join(BASE_DIR, "uploads")
os.makedirs(UPLOADS_DIR, exist_ok=True)

# Mount public static assets only; uploaded customer documents are served strictly via API routes.
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

templates = Jinja2Templates(directory=TEMPLATES_DIR)

# Mount API routes
app.include_router(upload_router, prefix="/api/documents", tags=["Documents"])
app.include_router(vendor_router, prefix="/api/vendor", tags=["Vendor"])
app.include_router(vendor_router, prefix="/api/vendors", tags=["Vendors"])
app.include_router(auth_router, prefix="/api/auth", tags=["Auth"])
app.include_router(auth_router, prefix="/api/vendor/auth", tags=["Vendor Auth"])
app.include_router(orders_router, prefix="/api/orders", tags=["Orders & Payments"])
app.include_router(orders_router, prefix="/api/jobs", tags=["Jobs & Payments"])


@app.post("/api/payments/verify")
async def payments_verify_alias(request: Request):
    """Alias endpoint for payment gateway webhooks or direct verification requests."""
    raw_body = await request.body()
    webhook_secret = os.getenv("PAYMENT_WEBHOOK_SECRET", "").strip()
    if webhook_secret:
        sig_header = request.headers.get("X-Webhook-Signature", "").strip()
        expected = hmac.new(
            webhook_secret.encode("utf-8"), raw_body, hashlib.sha256
        ).hexdigest()
        is_valid_hex = (
            len(sig_header) == len(expected)
            and sig_header.isascii()
            and all(c in "0123456789abcdefABCDEF" for c in sig_header)
        )
        if not is_valid_hex or not hmac.compare_digest(sig_header.lower(), expected.lower()):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid webhook signature.",
            )

    import json
    try:
        data = json.loads(raw_body.decode("utf-8")) if raw_body else None
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid JSON payload.",
        )
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="JSON object payload expected.",
        )
    order_id = str(data.get("order_id") or "").strip()
    if not order_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Missing order_id"
        )
    from app.api.routes_orders import verify_order_payment, VerifyPaymentRequest
    from pydantic import ValidationError

    try:
        verify_req = VerifyPaymentRequest(
            transaction_ref=data.get("transaction_ref"),
            utr=data.get("utr"),
            utr_number=data.get("utr_number"),
            verified_by=data.get("verified_by", "webhook"),
            payer_name=data.get("payer_name"),
            payer_vpa=data.get("payer_vpa"),
            amount=data.get("amount"),
            approved=True if data.get("approved") is None else data.get("approved"),
        )
    except (ValidationError, ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid payment verification payload.",
        )
    return await verify_order_payment(order_id, verify_req)


@app.delete("/api/vendor/{vendor_id}/history")
@app.delete("/api/vendors/{vendor_id}/history")
async def delete_vendor_history_route(vendor_id: str, request: Request):
    """Deletes all completed and rejected orders for that vendor_id from the database."""
    from app.api.routes_vendor import delete_vendor_history
    return await delete_vendor_history(vendor_id, request)

# WebSocket direct endpoints for vendor APK live queue and customer payment status
app.add_api_websocket_route("/ws/vendor/{vendor_id}", websocket_vendor)
app.add_api_websocket_route("/ws/{vendor_id}", websocket_vendor)
app.add_api_websocket_route("/ws/orders/{order_id}", websocket_order_status)
app.add_api_websocket_route("/ws/order/{order_id}", websocket_order_status)


# --- Favicon & Apple Touch Icon Handlers ---
@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(
        os.path.join(STATIC_DIR, "favicon.ico"), media_type="image/x-icon"
    )


@app.get("/favicon.svg", include_in_schema=False)
async def favicon_svg():
    return FileResponse(
        os.path.join(STATIC_DIR, "favicon.svg"), media_type="image/svg+xml"
    )


@app.get("/favicon.png", include_in_schema=False)
async def favicon_png():
    return FileResponse(
        os.path.join(STATIC_DIR, "favicon.png"), media_type="image/png"
    )


@app.get("/apple-touch-icon.png", include_in_schema=False)
@app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
async def apple_touch_icon():
    return FileResponse(
        os.path.join(STATIC_DIR, "favicon.svg"), media_type="image/svg+xml"
    )


# --- Customer Portal strictly at /shop/{vendor_id} ---
@app.get("/shop/{vendor_id}", response_class=HTMLResponse)
async def serve_shop_portal(request: Request, vendor_id: str):
    clean_vendor_id = normalize_vendor_id(vendor_id)
    exists = bool(clean_vendor_id and vendor_exists(clean_vendor_id))
    online = bool(clean_vendor_id and manager.is_connected(clean_vendor_id))
    profile = get_vendor_profile(clean_vendor_id)
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "vendor_id": clean_vendor_id,
            "vendor_exists": exists,
            "vendor_online": online,
            "bw_price": float(profile.get("bw_price", 2.0)),
            "color_price": float(profile.get("color_price", 10.0)),
        },
    )


@app.get("/")
@app.get("/health")
def health_check(request: Request):
    return {
        "status": "ok",
        "service": "printpulse-backend",
        "host_ip": get_lan_ip(),
        "base_url": get_base_url(request),
    }

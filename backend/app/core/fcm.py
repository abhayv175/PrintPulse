import os
import re
import json
import time
import logging
import asyncio
import threading
from typing import Optional, Dict, Any, Tuple

logger = logging.getLogger("fcm")

_cached_token: Optional[str] = None
_token_expiry: float = 0.0
_cached_project_id: Optional[str] = None
_missing_credentials_warned = False
_background_tasks: set = set()
_token_lock = threading.Lock()


def _invalidate_cached_token(failed_token: Optional[str] = None) -> None:
    global _cached_token, _token_expiry
    with _token_lock:
        if failed_token is not None and _cached_token != failed_token:
            return
        _cached_token = None
        _token_expiry = 0.0


def _invalidate_and_refresh_token(failed_token: str) -> Optional[Tuple[str, str]]:
    """Worker-thread helper so lock contention never blocks the asyncio event loop."""
    _invalidate_cached_token(failed_token)
    return get_fcm_access_token()


def find_service_account_path() -> Optional[str]:
    """Locates a Firebase/Google Cloud service account JSON file."""
    # 1. Explicit env vars
    for env_var in [
        "FIREBASE_SERVICE_ACCOUNT_KEY",
        "FIREBASE_SERVICE_ACCOUNT_PATH",
        "GOOGLE_APPLICATION_CREDENTIALS",
    ]:
        val = os.getenv(env_var)
        if val and os.path.isfile(val):
            return val

    # 2. Search in backend/ root directory
    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for fname in os.listdir(base_dir):
        if fname.endswith(".json") and any(
            k in fname.lower() for k in ["service-account", "firebase", "adminsdk"]
        ):
            candidate = os.path.join(base_dir, fname)
            try:
                with open(candidate, "r") as f:
                    data = json.load(f)
                    if "private_key" in data and "client_email" in data:
                        return candidate
            except Exception:
                continue

    return None


def _get_sa_info(key_path: Optional[str], env_json: Optional[str]) -> Optional[Dict[str, Any]]:
    if key_path and os.path.isfile(key_path):
        try:
            with open(key_path, "r") as f:
                return json.load(f)
        except Exception:
            pass
    if env_json:
        try:
            return json.loads(env_json)
        except Exception:
            pass
    return None


def _generate_jwt_and_fetch_token(sa_dict: Dict[str, Any]) -> Optional[Tuple[str, str, float]]:
    """Generates an OAuth2 token using standard library and openssl without requiring google-auth."""
    import base64
    import tempfile
    import subprocess
    import urllib.request
    import urllib.parse

    client_email = sa_dict.get("client_email")
    private_key = sa_dict.get("private_key")
    project_id = sa_dict.get("project_id", "printpulse-abhayv175")
    if not client_email or not private_key:
        return None

    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=")
    now = int(time.time())
    claims = {
        "iss": client_email,
        "scope": "https://www.googleapis.com/auth/firebase.messaging",
        "aud": "https://oauth2.googleapis.com/token",
        "exp": now + 3600,
        "iat": now,
    }
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    signing_input = header + b"." + payload

    kpath = None
    try:
        with tempfile.NamedTemporaryFile("w", delete=False) as kf:
            kpath = kf.name
            kf.write(private_key)
        proc = subprocess.Popen(
            ["openssl", "dgst", "-sha256", "-sign", kpath],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            sig, err = proc.communicate(input=signing_input, timeout=10.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            logger.warning("FCM: openssl signing timed out after 10s; process killed.")
            return None
    finally:
        if kpath:
            try:
                os.remove(kpath)
            except OSError:
                pass

    if proc.returncode != 0:
        logger.warning(f"FCM: openssl signing failed: {err.decode('utf-8', errors='ignore')}")
        return None

    assertion = (signing_input + b"." + base64.urlsafe_b64encode(sig).rstrip(b"=")).decode("utf-8")
    data = urllib.parse.urlencode({
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": assertion,
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        res_data = json.loads(resp.read().decode("utf-8"))
        token = res_data.get("access_token")
        expires_in = res_data.get("expires_in", 3600)
        if token:
            return token, project_id, time.time() + float(expires_in)
    return None


def get_fcm_access_token() -> Optional[Tuple[str, str]]:
    """
    Obtains a valid OAuth2 Bearer token with the firebase.messaging scope
    using google-auth (or openssl JWT fallback) and returns (token, project_id).
    Tokens are cached in memory until near expiry.
    """
    global _cached_token, _token_expiry, _cached_project_id, _missing_credentials_warned

    with _token_lock:
        # Return cached token if valid (buffered by 90 seconds)
        if _cached_token and _cached_project_id and time.time() < (_token_expiry - 90):
            return _cached_token, _cached_project_id

        # Check for direct JSON string in env
        env_json = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON")
        key_path = find_service_account_path()

        if not key_path and not env_json:
            if not _missing_credentials_warned:
                logger.info(
                    "FCM: No service account JSON found. Push notifications to killed apps will be skipped "
                    "until service-account.json is provided in backend/."
                )
                _missing_credentials_warned = True
            return None

        # First attempt: standard google-auth library
        try:
            from google.oauth2 import service_account
            from google.auth.transport.requests import Request

            scopes = ["https://www.googleapis.com/auth/firebase.messaging"]

            if key_path:
                creds = service_account.Credentials.from_service_account_file(
                    key_path, scopes=scopes
                )
            else:
                info = json.loads(env_json)
                creds = service_account.Credentials.from_service_account_info(
                    info, scopes=scopes
                )

            creds.refresh(Request())
            _cached_token = creds.token
            _token_expiry = (
                creds.expiry.timestamp() if creds.expiry else (time.time() + 3500)
            )
            _cached_project_id = creds.project_id or "printpulse-abhayv175"
            return _cached_token, _cached_project_id
        except Exception as e:
            logger.debug(f"FCM: google-auth failed or unavailable ({e}); trying openssl JWT fallback...")

        # Second attempt: standard library + openssl JWT fallback
        sa_info = _get_sa_info(key_path, env_json)
        if sa_info:
            try:
                token_res = _generate_jwt_and_fetch_token(sa_info)
                if token_res:
                    _cached_token, _cached_project_id, _token_expiry = token_res
                    return _cached_token, _cached_project_id
            except Exception as e:
                logger.warning(f"FCM: Fallback JWT signing failed: {e}")

        logger.warning("FCM: Failed to obtain OAuth2 access token via both google-auth and fallback.")
        return None


async def _post_fcm_payload(url: str, headers: Dict[str, str], message_payload: Dict[str, Any]) -> Tuple[int, str]:
    try:
        import httpx
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(url, headers=headers, json=message_payload)
            return resp.status_code, resp.text
    except ImportError:
        import urllib.request
        import urllib.error

        def _sync_send() -> Tuple[int, str]:
            req = urllib.request.Request(
                url,
                data=json.dumps(message_payload).encode("utf-8"),
                headers=headers,
            )
            try:
                with urllib.request.urlopen(req, timeout=8.0) as resp:
                    return resp.status, resp.read().decode("utf-8", errors="ignore")
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode("utf-8", errors="ignore")

        return await asyncio.to_thread(_sync_send)


def _compact_fcm_data(title: str, body: str, data: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """Builds a compact FCM data payload guaranteed to stay well under the 4 KB limit."""
    sanitized_data: Dict[str, str] = {
        "title": str(title)[:200],
        "body": str(body)[:400],
        "click_action": "FLUTTER_NOTIFICATION_CLICK",
    }
    if not data:
        return sanitized_data
    allowed_scalar_keys = (
        "event",
        "type",
        "order_id",
        "job_id",
        "vendor_id",
        "status",
        "payment_status",
        "payment_method",
        "total_amount",
        "amount",
        "token_code",
        "pages",
        "total_pages",
        "copies",
    )
    for k in allowed_scalar_keys:
        val = data.get(k)
        if val is not None and not isinstance(val, (dict, list)):
            sanitized_data[k] = str(val)[:200]
    return sanitized_data


async def send_fcm_message(
    target: str,
    title: str,
    body: str,
    data: Optional[Dict[str, Any]] = None,
    is_topic: bool = True,
) -> bool:
    """
    Sends an FCM HTTP v1 push notification to a topic or device token.
    Configured with high priority, custom 'new_job' sound, and channel 'printpulse_urgent_jobs_v2'
    so Android SystemUI displays a heads-up alert even when the app is killed.
    """
    auth = await asyncio.to_thread(get_fcm_access_token)
    if not auth:
        return False

    token, project_id = auth
    sanitized_data = _compact_fcm_data(title, body, data)

    message_target = {"topic": target} if is_topic else {"token": target}

    android_notification: Dict[str, Any] = {
        "channel_id": "printpulse_urgent_jobs_v2",
        "sound": "new_job",
        "default_sound": False,
        "icon": "ic_notification",
        "notification_priority": "PRIORITY_MAX",
        "visibility": "PRIVATE",
    }
    order_id = (data or {}).get("order_id")
    if order_id:
        android_notification["tag"] = f"order_{order_id}"

    message_payload = {
        "message": {
            **message_target,
            "notification": {
                "title": title,
                "body": body,
            },
            "data": sanitized_data,
            "android": {
                "priority": "HIGH",
                "notification": android_notification,
            },
        }
    }

    url = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"

    try:
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; UTF-8",
        }
        status_code, resp_text = await _post_fcm_payload(url, headers, message_payload)
        if status_code == 401:
            auth = await asyncio.to_thread(_invalidate_and_refresh_token, token)
            if not auth:
                return False
            token, _ = auth
            headers["Authorization"] = f"Bearer {token}"
            status_code, resp_text = await _post_fcm_payload(url, headers, message_payload)

        if status_code == 200:
            logger.info(f"FCM: Successfully sent push notification to {target} (status {status_code})")
            return True
        logger.warning(f"FCM: Google API error {status_code} sending to {target}: {resp_text[:300]}")
        return False
    except Exception as e:
        logger.warning(f"FCM: Network error dispatching push notification: {e}")
        return False


def trigger_fcm_notification(
    vendor_id: str,
    title: str,
    body: str,
    data: Optional[Dict[str, Any]] = None,
):
    """
    Non-blocking, fire-and-forget helper that dispatches an FCM push to the vendor's topic.
    """
    if not vendor_id:
        return
    clean = re.sub(r"[^a-z0-9_-]", "_", str(vendor_id).strip().lower()).strip("_")
    if not clean:
        return
    topic = f"vendor-{clean}"

    try:
        loop = asyncio.get_running_loop()
        task = loop.create_task(
            send_fcm_message(
                target=topic,
                title=title,
                body=body,
                data=data,
                is_topic=True,
            )
        )
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
    except RuntimeError:
        # No running event loop (e.g. background thread or test)
        try:
            asyncio.run(
                send_fcm_message(
                    target=topic,
                    title=title,
                    body=body,
                    data=data,
                    is_topic=True,
                )
            )
        except Exception:
            pass
    except Exception as e:
        logger.debug(f"FCM trigger note: {e}")

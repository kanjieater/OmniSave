"""
RomM metadata fetcher — resolves rom_id → name + icon_url and caches in SQLite.

Called at startup to warm the cache for all mapped titles, and on-demand when
a new title→rom mapping is added via the UI.

Auth header: Authorization: Bearer <ROMM_API_KEY>  (NOT X-Api-Key)
"""

import http.client
import json
import logging
import os
import pathlib
import random
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import database

log = logging.getLogger(__name__)


def normalize_host(host: str) -> str:
    """Normalize a user-supplied RomM base URL.

    - Trims whitespace and trailing slashes.
    - Prepends http:// if no scheme is given (e.g. '192.168.0.164:8077').
    - Strips a trailing '/api' path segment so OmniSave's '/api/...' requests
      never double up into '/api/api/...'.
    """
    raw = (host or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urllib.parse.urlsplit(raw)
    path = parsed.path.rstrip("/")
    if path.lower() == "/api":
        path = ""
    elif path.lower().endswith("/api"):
        path = path[:-4].rstrip("/")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", "")).rstrip("/")


ROMM_HOST = normalize_host(os.environ.get("ROMM_HOST", ""))
ROMM_API_KEY = os.environ.get("ROMM_API_KEY", "")

_db_path: pathlib.Path | None = None
_in_flight: set[str] = set()
_in_flight_lock = threading.Lock()
_request_local = threading.local()

_PLATFORM_CACHE_TTL = 6 * 3600  # 6 hours
_switch_platform_cache: dict[str, tuple[float, list[int]]] = {}
_switch_platform_cache_lock = threading.Lock()

_AUTH_BACKOFF_SECONDS = 3600  # pause retries for 1h on HTTP 401/403 until creds change
_auth_backoff_until: dict[str, float] = {}  # user_id → monotonic deadline
_auth_generation: dict[str, int] = {}  # user_id → monotonic credential generation
_auth_lock = threading.Lock()


def get_auth_generation(user_id: str) -> int:
    """Return the current credential generation for user_id (for TOCTOU-safe auth reporting)."""
    with _auth_lock:
        return _auth_generation.get(user_id, 0)


def is_auth_backed_off(user_id: str) -> bool:
    """Return True if user_id is currently paused due to a recent HTTP 401/403."""
    with _auth_lock:
        return time.monotonic() < _auth_backoff_until.get(user_id, 0.0)


def clear_auth_backoff(user_id: str | None = None) -> None:
    """Clear auth-failure backoff and bump credential generation (for one user or all)."""
    with _auth_lock:
        if user_id is None:
            for uid in set(_auth_backoff_until) | set(_auth_generation):
                _auth_generation[uid] = _auth_generation.get(uid, 0) + 1
            _auth_backoff_until.clear()
        else:
            _auth_backoff_until.pop(user_id, None)
            _auth_generation[user_id] = _auth_generation.get(user_id, 0) + 1


def record_auth_failure(conn, user_id: str, detail: str, expected_gen: int | None = None) -> bool:
    """Arm auth backoff and persist auth_failed unless credentials changed in flight."""
    with _auth_lock:
        if expected_gen is not None and _auth_generation.get(user_id, 0) != expected_gen:
            return False
        _auth_backoff_until[user_id] = time.monotonic() + _AUTH_BACKOFF_SECONDS
        clear_platform_cache()
        database.set_user_config(conn, user_id, "romm_connect_status", "auth_failed")
        database.set_user_config(conn, user_id, "romm_connect_detail", (detail or "HTTP 401")[:200])
        return True


def record_auth_success(conn, user_id: str, expected_gen: int | None = None) -> None:
    """Clear backoff and reset stale auth_failed status back to ok after a successful call."""
    with _auth_lock:
        if expected_gen is not None and _auth_generation.get(user_id, 0) != expected_gen:
            return
        _auth_backoff_until.pop(user_id, None)
        if database.get_user_config(conn, user_id, "romm_connect_status") == "auth_failed":
            database.set_user_config(conn, user_id, "romm_connect_status", "ok")
            database.set_user_config(conn, user_id, "romm_connect_detail", "")


def set_request_creds(host: str, api_key: str) -> None:
    """Bind per-request RomM credentials to the current thread (request handlers only)."""
    _request_local.host = normalize_host(host)
    _request_local.api_key = api_key


def clear_request_creds() -> None:
    """Clear per-request RomM credentials from the current thread."""
    _request_local.host = None
    _request_local.api_key = None


def _effective_host() -> str:
    return getattr(_request_local, "host", None) or normalize_host(ROMM_HOST)


def _effective_key() -> str:
    return getattr(_request_local, "api_key", None) or ROMM_API_KEY


def clear_platform_cache(host: str = "") -> None:
    """Clear cached Switch platform IDs (all hosts, or one normalized host)."""
    with _switch_platform_cache_lock:
        if host:
            _switch_platform_cache.pop(normalize_host(host), None)
        else:
            _switch_platform_cache.clear()


def init(db_path) -> None:
    global _db_path
    _db_path = pathlib.Path(db_path)


def reload_config(conn) -> None:
    """Apply server_config overrides to module globals — enables runtime toggle without restart.

    Reads romm_host, romm_api_key, romm_enabled from server_config and overwrites the
    env-var-sourced globals. Called at the start of each worker/pull cycle so the
    disable toggle takes effect immediately without a server restart.
    """
    global ROMM_HOST, ROMM_API_KEY
    enabled = database.get_config(conn, "romm_enabled")
    if enabled == "0":
        ROMM_HOST = ""
        ROMM_API_KEY = ""
        return
    host_override = database.get_config(conn, "romm_host")
    key_override = database.get_config(conn, "romm_api_key")
    if host_override:
        ROMM_HOST = normalize_host(host_override)
    if key_override:
        ROMM_API_KEY = key_override


def load_or_create_device_id(conn) -> str:
    """Return the stored romm_device_id, generating and persisting one if absent."""
    import uuid as _uuid

    stored = database.get_config(conn, "romm_device_id")
    if stored:
        return stored
    new_id = str(_uuid.uuid4())
    database.set_config(conn, "romm_device_id", new_id)
    log.info("romm: generated device_id=%s", new_id)
    return new_id


_SWITCH_PLATFORM_ID = 21  # Fallback Nintendo Switch platform_id in RomM


def get_switch_platform_ids(raise_on_auth_error: bool = False) -> list[int] | None:
    """Discover Nintendo Switch platform ID(s) from RomM's /api/platforms endpoint.

    RomM platform IDs are instance-local primary keys (not globally fixed to 21).
    Returns:
      - list[int] (possibly empty, cached) when /api/platforms returned a valid JSON list.
      - None when discovery failed transiently or credentials are missing.
    When raise_on_auth_error=True, HTTP 401/403 is re-raised so callers can surface
    auth_failed instead of falling back to an unfiltered full-library scan.
    """
    host = _effective_host()
    if not host or not _effective_key():
        return None
    now = time.monotonic()
    with _switch_platform_cache_lock:
        cached = _switch_platform_cache.get(host)
        if cached and now < cached[0]:
            return list(cached[1])
    try:
        req = urllib.request.Request(
            f"{host}/api/platforms",
            headers=_auth_headers(),
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        if not isinstance(data, list):
            return None
        ids: list[int] = []
        for p in data:
            if not isinstance(p, dict) or not isinstance(p.get("id"), int):
                continue
            slug = (p.get("slug") or "").strip().lower()
            igdb_slug = (p.get("igdb_slug") or "").strip().lower()
            fs_slug = (p.get("fs_slug") or "").strip().lower()
            name = (p.get("name") or "").strip().lower()
            if (
                slug == "switch"
                or igdb_slug == "switch"
                or fs_slug == "switch"
                or name == "nintendo switch"
            ):
                ids.append(p["id"])
        with _switch_platform_cache_lock:
            _switch_platform_cache[host] = (now + _PLATFORM_CACHE_TTL, list(ids))
        return ids
    except urllib.error.HTTPError as exc:
        if raise_on_auth_error and exc.code in (401, 403):
            raise
        log.debug("romm_meta: platform discovery HTTP error: %s", exc)
        return None
    except Exception as exc:
        log.debug("romm_meta: platform discovery failed: %s", exc)
        return None


def _auth_headers() -> dict:
    return {
        "Authorization": f"Bearer {_effective_key()}",
        "User-Agent": "OmniSave/1.0",
    }


def _abs_url(path: str | None) -> str | None:
    """Prepend effective host if path is relative (starts with '/')."""
    if not path:
        return None
    if path.startswith("/"):
        return f"{_effective_host()}{path}"
    return path


def fetch_rom_metadata(rom_id: int) -> dict | None:
    """Fetch name + icon_url for a single rom_id from RomM. Returns None on failure."""
    if not _effective_host() or not _effective_key():
        return None
    try:
        req = urllib.request.Request(
            f"{_effective_host()}/api/roms/{rom_id}",
            headers=_auth_headers(),
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        name = data.get("name") or data.get("fs_name_no_tags") or data.get("fs_name")
        raw_icon = (
            data.get("url_cover")
            or data.get("path_cover_large")
            or None
            or data.get("path_cover_small")
            or None
        )
        icon_url = _abs_url(raw_icon)
        return {"rom_id": rom_id, "name": name, "icon_url": icon_url}
    except Exception as exc:
        log.warning("romm_meta: fetch failed for rom_id=%d: %s", rom_id, exc)
        return None


def search_roms(query: str, limit: int = 10) -> list:
    """Search RomM for Switch ROMs matching query. Returns [{id, name, icon_url}]."""
    if not _effective_host() or not _effective_key():
        return []
    try:
        discovered = get_switch_platform_ids()
        if discovered == []:
            return []
        platform_ids = discovered if discovered is not None else [_SWITCH_PLATFORM_ID]
        params: list[tuple[str, str | int]] = [
            ("search_term", query),
            ("limit", limit),
            ("with_provider_metadata", "false"),
        ]
        for pid in platform_ids:
            params.append(("platform_ids", pid))
        qs = urllib.parse.urlencode(params)
        req = urllib.request.Request(
            f"{_effective_host()}/api/roms?{qs}",
            headers=_auth_headers(),
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        return [
            {
                "id": r["id"],
                "name": r.get("name") or r.get("fs_name_no_tags") or r.get("fs_name", ""),
                "icon_url": _abs_url(
                    r.get("url_cover")
                    or r.get("path_cover_large")
                    or None
                    or r.get("path_cover_small")
                    or None
                ),
            }
            for r in data.get("items", [])
        ]
    except Exception as exc:
        log.warning("romm_meta: search failed for %r: %s", query, exc)
        return []


def fetch_and_cache(rom_id: int, conn, user_id: str) -> dict | None:
    """Fetch metadata for rom_id and store in per-user DB cache. Returns cached row or None."""
    meta = fetch_rom_metadata(rom_id)
    if meta:
        database.upsert_romm_game_cache(conn, user_id, rom_id, meta["name"], meta["icon_url"])
    return meta


def warm_cache(conn, user_id: str) -> None:
    """Background: fetch metadata for every title in this user's romm_title_map not yet cached.

    Invariant: strictly per-user_id execution context. Must never access or mutate any
    global RomM cache structure. Credentials are captured at call time so the background
    thread has explicit per-user creds — thread-locals are NOT inherited by spawned threads.
    """
    # Capture caller-thread creds NOW, before the new thread starts.
    host = _effective_host()
    api_key = _effective_key()

    def _run():
        # Establish per-user creds explicitly in this thread.
        set_request_creds(host, api_key)
        title_map = database.get_romm_title_map(conn, user_id)
        if not title_map:
            return
        for entry in title_map:
            title_id = entry["title_id"]
            rom_id = entry["rom_id"]
            cached = database.get_romm_game_cache(conn, user_id, rom_id)
            if cached and cached.get("name"):
                log.debug("romm_meta: cache hit for rom_id=%d (%s)", rom_id, title_id)
                continue
            meta = fetch_rom_metadata(rom_id)
            if meta:
                database.upsert_romm_game_cache(
                    conn, user_id, rom_id, meta["name"], meta["icon_url"]
                )
                log.info(
                    "romm_meta: cached rom_id=%d → %r for title %s", rom_id, meta["name"], title_id
                )
            time.sleep(random.uniform(0.2, 0.8))

    threading.Thread(target=_run, daemon=True, name="romm-meta-warm").start()


def warm_cache_all(conn) -> None:
    """Startup warm: iterate all RomM-enabled users and warm each user's cache."""
    for user in database.get_romm_users(conn):
        uid = user["user_id"]
        host = database.get_user_config(conn, uid, "romm_host") or ROMM_HOST
        key = database.get_user_config(conn, uid, "romm_api_key") or ROMM_API_KEY
        if host and key:
            set_request_creds(host, key)
            warm_cache(conn, uid)


def resolve_name(title_id: str, conn, user_id: str) -> str | None:
    """Return RomM name for title_id if mapped and cached for this user, else None."""
    rom_id = database.get_romm_rom_id(conn, user_id, title_id)
    if rom_id is None:
        return None
    cached = database.get_romm_game_cache(conn, user_id, rom_id)
    if cached:
        return cached.get("name")
    meta = fetch_and_cache(rom_id, conn, user_id)
    return meta["name"] if meta else None


def resolve_icon(title_id: str, conn, user_id: str) -> str | None:
    """Return RomM icon_url for title_id if mapped and cached for this user, else None."""
    rom_id = database.get_romm_rom_id(conn, user_id, title_id)
    if rom_id is None:
        return None
    cached = database.get_romm_game_cache(conn, user_id, rom_id)
    if cached:
        return cached.get("icon_url")
    meta = fetch_and_cache(rom_id, conn, user_id)
    return meta["icon_url"] if meta else None


def list_saves_for_rom(rom_id: int, device_id: str) -> list:
    """GET /saves?rom_id=&device_id= — returns only saves tagged to this device_id."""
    if not _effective_host() or not _effective_key():
        return []
    try:
        import urllib.parse

        qs = urllib.parse.urlencode({"rom_id": rom_id, "device_id": device_id})
        req = urllib.request.Request(f"{_effective_host()}/api/saves?{qs}", headers=_auth_headers())
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except Exception as exc:
        log.warning("romm_meta: list_saves failed rom_id=%d: %s", rom_id, exc)
        return []


def _probe_required_scopes() -> tuple[str, str]:
    """Verify the configured RomM token holds the read scopes OmniSave needs.

    Returns ("ok", "") on success or (status, detail) on the first missing scope / error.
    """
    host = _effective_host()
    probes = (
        ("/api/roms?limit=1", "roms.read"),
        ("/api/platforms", "platforms.read"),
        ("/api/saves?rom_id=0", "assets.read"),
    )
    for path, scope_name in probes:
        try:
            req = urllib.request.Request(f"{host}{path}", headers=_auth_headers())
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                return "auth_failed", "HTTP 401 — invalid or expired RomM API token"
            if exc.code == 403:
                return "auth_failed", f"HTTP 403 — token missing {scope_name} scope"
            return "bad_response", f"HTTP {exc.code}"
        except OSError as exc:
            return "network_error", str(exc)
        except Exception as exc:
            return "unknown", str(exc)
    return "ok", ""


def _probe_scoped_token() -> tuple[dict | None, str, str]:
    """Verify a RomM token that returned 403 on /api/users/me (missing me.read).

    RomM 5.x client tokens are scope-gated. If the token holds roms.read,
    platforms.read, and assets.read, save sync still works without me.read;
    otherwise report the specific missing scope instead of falling through to 404.
    """
    status, detail = _probe_required_scopes()
    if status != "ok":
        return None, status, detail
    return {"id": None, "username": "RomM (scoped token)"}, "ok", ""


def fetch_current_user() -> tuple[dict | None, str, str]:
    """Fetch the RomM username for the configured API key. Tries known endpoint variants.

    Returns (user_dict, status, detail) where status is one of:
    "ok" | "auth_failed" | "network_error" | "bad_response" | "unknown"
    and detail is a short machine-readable string (e.g. "HTTP 403").
    """
    host = _effective_host()
    if not host or not _effective_key():
        return None, "unknown", "no credentials"
    last_status, last_detail = "unknown", ""
    for path in ("/api/users/me", "/api/me", "/api/auth/me"):
        try:
            req = urllib.request.Request(
                f"{host}{path}",
                headers=_auth_headers(),
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())
            username = data.get("username") or data.get("name") or data.get("login")
            if username:
                scope_status, scope_detail = _probe_required_scopes()
                if scope_status != "ok":
                    return None, scope_status, scope_detail
                return {"id": data.get("id"), "username": username}, "ok", ""
            last_status, last_detail = "bad_response", "no username field in response"
        except urllib.error.HTTPError as exc:
            detail = f"HTTP {exc.code}"
            log.warning("romm_meta: fetch_current_user %s failed: %s", path, detail)
            if exc.code == 401:
                return None, "auth_failed", "HTTP 401 — invalid or expired RomM API token"
            if exc.code == 403:
                return _probe_scoped_token()
            last_status, last_detail = "bad_response", detail
        except OSError as exc:
            log.warning("romm_meta: fetch_current_user %s failed: %s", path, exc)
            return None, "network_error", str(exc)
        except Exception as exc:
            log.warning("romm_meta: fetch_current_user %s failed: %s", path, exc)
            last_status, last_detail = "unknown", str(exc)
    return None, last_status, last_detail


def refresh_username_cache(conn, user_id: str, host: str = "", key: str = "") -> None:
    """Fetch the RomM username for the user's API key and store in user_config.

    host/key must be passed explicitly when called from a spawned thread because
    threading.local() values are not inherited by child threads.
    """
    prev_host = getattr(_request_local, "host", None)
    prev_key = getattr(_request_local, "api_key", None)
    try:
        if host and key:
            set_request_creds(host, key)
        user, status, detail = fetch_current_user()
        database.set_user_config(conn, user_id, "romm_username", user["username"] if user else "")
        database.set_user_config(conn, user_id, "romm_connect_status", status)
        database.set_user_config(conn, user_id, "romm_connect_detail", detail)
        log.info(
            "romm_meta: cached romm_username=%r status=%s for user=%s",
            user["username"] if user else None,
            status,
            user_id,
        )
    finally:
        _request_local.host = prev_host
        _request_local.api_key = prev_key


def list_all_saves_for_rom(rom_id: int) -> list:
    """GET /api/saves?rom_id= — all saves regardless of originating device.

    Used by the pull loop so saves from Argosy, muOS, web player, etc. are all
    captured. Dedup is handled by romm_save_sync, not by filtering here.
    Never use the negotiate protocol (/api/sync/negotiate) — OmniSave owns conflict resolution.
    """
    _request_local.last_list_saves_error_code = None
    _request_local.last_list_saves_ok = False
    if not _effective_host() or not _effective_key():
        return []
    try:
        qs = urllib.parse.urlencode({"rom_id": rom_id})
        req = urllib.request.Request(f"{_effective_host()}/api/saves?{qs}", headers=_auth_headers())
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        # RomM 4.9+ may return {"items": [...], "total": N}; 5.x returns a flat list
        items = data if isinstance(data, list) else data.get("items", [])
        _request_local.last_list_saves_ok = True
        log.debug("romm_meta: list_all_saves_for_rom rom_id=%d count=%d", rom_id, len(items))
        return items
    except urllib.error.HTTPError as exc:
        _request_local.last_list_saves_error_code = exc.code
        log.warning("romm_meta: list_all_saves failed rom_id=%d: %s", rom_id, exc)
        return []
    except Exception as exc:
        log.warning("romm_meta: list_all_saves failed rom_id=%d: %s", rom_id, exc)
        return []


def download_save_content(save_id: int) -> bytes | None:
    """GET /saves/{id}/content — returns raw binary or None on failure."""
    _request_local.last_download_error_code = None
    if not _effective_host() or not _effective_key():
        return None
    try:
        req = urllib.request.Request(
            f"{_effective_host()}/api/saves/{save_id}/content", headers=_auth_headers()
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        _request_local.last_download_error_code = exc.code
        log.warning("romm_meta: download_save failed save_id=%d: %s", save_id, exc)
        return None
    except Exception as exc:
        log.warning("romm_meta: download_save failed save_id=%d: %s", save_id, exc)
        return None


def upload_save(
    rom_id: int,
    snapshot_path: pathlib.Path,
    device_id: str = "",
    filename: str = "omnisave-latest.zip",
    autocleanup_limit: int = 10,
) -> tuple[dict | None, str | None]:
    """POST /api/saves — multipart streaming upload. Returns (save_dict, None) or (None, error_str)."""
    if not _effective_host() or not _effective_key():
        return None, "romm not configured"
    try:
        boundary = "omnisave-boundary"
        part_header = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="saveFile"; filename="{filename}"\r\n'
            f"Content-Type: application/zip\r\n\r\n"
        ).encode()
        part_footer = f"\r\n--{boundary}--\r\n".encode()

        file_size = snapshot_path.stat().st_size
        content_length = len(part_header) + file_size + len(part_footer)

        parsed = urllib.parse.urlparse(_effective_host())
        scheme = parsed.scheme
        host = parsed.hostname
        port = parsed.port or (443 if scheme == "https" else 80)
        base_path = parsed.path.rstrip("/")
        req_path = (
            f"{base_path}/api/saves"
            f"?rom_id={rom_id}"
            f"&slot=autosave"
            f"&autocleanup=true"
            f"&autocleanup_limit={autocleanup_limit}"
        )
        # 1 second per 512KB, floor 2 min — conservative for slow uplinks
        timeout = max(120, file_size // (512 * 1024))

        if scheme == "https":
            conn = http.client.HTTPSConnection(
                host, port, timeout=timeout, context=ssl.create_default_context()
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)

        t0 = time.monotonic()
        try:
            conn.putrequest("POST", req_path)
            for k, v in {
                **_auth_headers(),
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(content_length),
            }.items():
                conn.putheader(k, v)
            conn.endheaders()
            conn.send(part_header)
            with snapshot_path.open("rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    conn.send(chunk)
            conn.send(part_footer)
            resp = conn.getresponse()
            resp_body = resp.read().decode("utf-8", errors="replace")
        finally:
            conn.close()

        latency_ms = int((time.monotonic() - t0) * 1000)
        if resp.status not in (200, 201):
            err = f"HTTP {resp.status}: {resp_body[:500]}"
            log.warning("romm_meta: upload_save HTTP error rom_id=%d: %s", rom_id, err)
            return None, err
        log.debug(
            "romm_meta: upload_save ok rom_id=%d status=%d latency=%dms",
            rom_id,
            resp.status,
            latency_ms,
        )
        return json.loads(resp_body), None
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        log.warning("romm_meta: upload_save failed rom_id=%d: %s", rom_id, err)
        return None, err


def ping(host: str = "") -> bool:
    """Health signal: GET /api/heartbeat (unauthenticated). True on HTTP 200. Never raises."""
    effective = normalize_host(host) if host else _effective_host()
    if not effective:
        return False
    try:
        req = urllib.request.Request(
            f"{effective}/api/heartbeat",
            headers={"User-Agent": "OmniSave/1.0"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status == 200
    except Exception:
        return False


def try_auto_match(title_id: str, user_id: str) -> None:
    """Auto-map title_id to a RomM ROM for one user. Never raises. Opens its own DB connection.

    Uses thread-local creds if already set (romm_worker context); otherwise looks up
    per-user creds from DB (background threads spawned by try_auto_match_async, where
    thread-locals are not inherited).
    """
    if not _db_path:
        return
    try:
        import titledb as tdb

        # Resolve creds: prefer thread-local (already set by caller), fall back to DB.
        host = _effective_host()
        key = _effective_key()
        if not host or not key:
            _creds_conn = database.open_db(_db_path)
            try:
                host = database.get_user_config(_creds_conn, user_id, "romm_host") or ROMM_HOST
                key = database.get_user_config(_creds_conn, user_id, "romm_api_key") or ROMM_API_KEY
            finally:
                _creds_conn.close()
        if not host or not key:
            return
        set_request_creds(host, key)

        conn = database.open_db(_db_path)
        try:
            if database.get_romm_rom_id(conn, user_id, title_id) is not None:
                return
            name = tdb.resolve_game_name(title_id)
            if not name:
                log.debug("romm_meta: auto-match skipped title=%s (no titledb name)", title_id)
                import romm_index as _ri

                _ri.request_index_refresh()
                return
            results = search_roms(name, limit=5)
            if len(results) != 1:
                log.debug(
                    "romm_meta: auto-match skipped title=%s name=%r results=%d",
                    title_id,
                    name,
                    len(results),
                )
                import romm_index as _ri

                _ri.request_index_refresh()
                return
            rom = results[0]
            database.upsert_romm_title_map(conn, user_id, title_id, rom["id"])
            database.upsert_romm_game_cache(conn, user_id, rom["id"], rom["name"], rom["icon_url"])
            log.info(
                "romm_meta: auto-matched title=%s → rom_id=%d name=%r user=%s",
                title_id,
                rom["id"],
                rom["name"],
                user_id,
            )
        finally:
            conn.close()
        import romm_vsc

        romm_vsc.push_head_async(title_id)
    except Exception as exc:
        log.warning("romm_meta: auto-match error for title=%s user=%s: %s", title_id, user_id, exc)


def try_auto_match_async(title_id: str, user_id: str | None = None) -> None:
    """Fire-and-forget daemon thread. If user_id is None, runs for all RomM-enabled users."""
    if not _db_path:
        return
    if user_id is None:
        # Called from processing pipeline without user context — match for all enabled users.
        conn = database.open_db(_db_path)
        try:
            users = database.get_romm_users(conn)
        finally:
            conn.close()
        for u in users:
            try_auto_match_async(title_id, u["user_id"])
        return
    key = f"{user_id}:{title_id}"
    with _in_flight_lock:
        if key in _in_flight:
            return
        _in_flight.add(key)

    def _run():
        try:
            try_auto_match(title_id, user_id)
        finally:
            with _in_flight_lock:
                _in_flight.discard(key)

    threading.Thread(target=_run, daemon=True, name=f"romm-automatch-{title_id[:8]}").start()


def auto_match_in_flight(user_id: str, title_id: str) -> bool:
    with _in_flight_lock:
        return f"{user_id}:{title_id}" in _in_flight

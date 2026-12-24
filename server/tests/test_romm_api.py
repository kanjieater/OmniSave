"""
RomM Metadata API tests — /api/v1/romm/*
"""

import threading

import pytest
from fastapi.testclient import TestClient

import database as db
import romm_api
import romm_meta
import romm_vsc
from helpers import get_uid, login_admin, auth_header
from main import app

TITLE_A = "0100F2C0115B6000"
TITLE_A_LOWER = "0100f2c0115b6000"
TITLE_B = "01007EF00011E000"
ROM_ID = 42


@pytest.fixture()
def client(conn, monkeypatch, tmp_path):
    import sync_api
    import sync_deliver_api
    import ui_api

    staging = tmp_path / "staging"
    archive = tmp_path / "archive"
    staging.mkdir()
    archive.mkdir()

    sync_api.init(conn, staging, archive)
    sync_deliver_api.init(conn, staging, archive)
    ui_api.init(conn, archive)
    romm_api.init(conn)
    return TestClient(app)


@pytest.fixture()
def token(client):
    return login_admin(client)


def _auth(token):
    return auth_header(token)


# ── Search ────────────────────────────────────────────────────────────────────


def test_search_no_romm_host(client, token, monkeypatch):
    monkeypatch.setattr(romm_meta, "ROMM_HOST", "")
    resp = client.get("/api/v1/romm/search?q=Zelda", headers=_auth(token))
    assert resp.status_code == 503


def test_search_returns_results(client, token, monkeypatch):
    monkeypatch.setattr(romm_meta, "ROMM_HOST", "http://romm.local")
    monkeypatch.setattr(romm_meta, "ROMM_API_KEY", "key")
    monkeypatch.setattr(
        romm_meta,
        "search_roms",
        lambda q, limit=10: [{"id": 1, "name": "Zelda", "icon_url": None}],
    )
    resp = client.get("/api/v1/romm/search?q=Zelda", headers=_auth(token))
    assert resp.status_code == 200
    assert len(resp.json()["results"]) == 1
    assert resp.json()["results"][0]["name"] == "Zelda"


def test_search_missing_query(client, token, monkeypatch):
    monkeypatch.setattr(romm_meta, "ROMM_HOST", "http://romm.local")
    resp = client.get("/api/v1/romm/search", headers=_auth(token))
    assert resp.status_code == 400


# ── List mappings ─────────────────────────────────────────────────────────────


def test_list_mappings_empty(client, token):
    resp = client.get("/api/v1/romm/titles", headers=_auth(token))
    assert resp.status_code == 200
    assert resp.json()["mappings"] == []


def test_list_mappings_with_entries(client, conn, token, monkeypatch):
    monkeypatch.setattr(romm_meta, "fetch_and_cache", lambda rom_id, c, u: None)
    client.put(
        f"/api/v1/romm/titles/{TITLE_A}/mapping",
        json={"rom_id": ROM_ID},
        headers=_auth(token),
    )
    db.upsert_romm_game_cache(conn, get_uid(conn, "admin"), ROM_ID, "Pokémon Scarlet", "http://icon")

    resp = client.get("/api/v1/romm/titles", headers=_auth(token))
    assert resp.status_code == 200
    mappings = resp.json()["mappings"]
    assert len(mappings) == 1
    assert mappings[0]["title_id"] == TITLE_A
    assert mappings[0]["rom_id"] == ROM_ID
    assert mappings[0]["name"] == "Pokémon Scarlet"


# ── Resolve ───────────────────────────────────────────────────────────────────


def test_resolve_not_mapped_titledb_fallback(client, token, monkeypatch):
    import titledb
    monkeypatch.setattr(titledb, "resolve_game_name", lambda tid: "Fallback Game")
    monkeypatch.setattr(titledb, "get_icon_url", lambda tid: None)
    resp = client.get(f"/api/v1/romm/titles/{TITLE_A}", headers=_auth(token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["name_source"] == "titledb"
    assert data["display_name"] == "Fallback Game"
    assert data["rom_id"] is None


def test_resolve_romm_cached(client, conn, token, monkeypatch):
    monkeypatch.setattr(romm_meta, "fetch_and_cache", lambda rom_id, c, u: None)
    client.put(
        f"/api/v1/romm/titles/{TITLE_A}/mapping",
        json={"rom_id": ROM_ID},
        headers=_auth(token),
    )
    db.upsert_romm_game_cache(conn, get_uid(conn, "admin"), ROM_ID, "Pokémon Scarlet", "http://icon")

    resp = client.get(f"/api/v1/romm/titles/{TITLE_A}", headers=_auth(token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["name_source"] == "romm"
    assert data["display_name"] == "Pokémon Scarlet"
    assert data["rom_id"] == ROM_ID
    assert data["cache_pending"] is False


def test_resolve_cache_pending(client, token, monkeypatch):
    monkeypatch.setattr(romm_meta, "fetch_and_cache", lambda rom_id, c, u: None)
    client.put(
        f"/api/v1/romm/titles/{TITLE_A}/mapping",
        json={"rom_id": ROM_ID},
        headers=_auth(token),
    )
    resp = client.get(f"/api/v1/romm/titles/{TITLE_A}", headers=_auth(token))
    assert resp.status_code == 200
    assert resp.json()["cache_pending"] is True
    assert resp.json()["rom_id"] == ROM_ID
    assert resp.json()["romm_name"] is None


# ── PUT mapping ───────────────────────────────────────────────────────────────


def test_put_mapping_triggers_background_cache(client, token, monkeypatch):
    called = []
    monkeypatch.setattr(
        romm_meta, "fetch_and_cache", lambda rom_id, c, u: called.append(rom_id)
    )
    resp = client.put(
        f"/api/v1/romm/titles/{TITLE_A}/mapping",
        json={"rom_id": ROM_ID},
        headers=_auth(token),
    )
    assert resp.status_code == 200
    assert ROM_ID in called


def test_put_mapping_syncs_romm_catalog(client, conn, token, monkeypatch):
    """PUT mapping adds the title to device_installed_games for the RomM device."""
    import romm_vsc as _romm_vsc
    monkeypatch.setattr(romm_meta, "fetch_and_cache", lambda rom_id, c, u: None)
    monkeypatch.setattr(_romm_vsc, "push_head_async", lambda tid: None)
    romm_device_id = _romm_vsc.get_user_romm_device_id(conn, get_uid(conn, "admin"))

    client.put(
        f"/api/v1/romm/titles/{TITLE_A}/mapping",
        json={"rom_id": ROM_ID},
        headers=_auth(token),
    )

    members = db.get_catalog_members(conn, TITLE_A, "other-device")
    assert romm_device_id in members


def test_delete_mapping_removes_from_romm_catalog(client, conn, token, monkeypatch):
    """DELETE mapping removes the title from device_installed_games for the RomM device."""
    import romm_vsc as _romm_vsc
    monkeypatch.setattr(romm_meta, "fetch_and_cache", lambda rom_id, c, u: None)
    monkeypatch.setattr(_romm_vsc, "push_head_async", lambda tid: None)
    romm_device_id = _romm_vsc.get_user_romm_device_id(conn, get_uid(conn, "admin"))

    client.put(
        f"/api/v1/romm/titles/{TITLE_A}/mapping",
        json={"rom_id": ROM_ID},
        headers=_auth(token),
    )
    client.delete(f"/api/v1/romm/titles/{TITLE_A}/mapping", headers=_auth(token))

    members = db.get_catalog_members(conn, TITLE_A, "other-device")
    assert romm_device_id not in members


def test_put_mapping_invalid_rom_id(client, token):
    resp = client.put(
        f"/api/v1/romm/titles/{TITLE_A}/mapping",
        json={"rom_id": 0},
        headers=_auth(token),
    )
    assert resp.status_code == 400


def test_put_mapping_triggers_push_head(client, token, monkeypatch):
    push_calls: list[str] = []
    monkeypatch.setattr(romm_meta, "fetch_and_cache", lambda rom_id, c, u: None)
    monkeypatch.setattr(romm_vsc, "push_head_async", lambda tid: push_calls.append(tid))
    client.put(
        f"/api/v1/romm/titles/{TITLE_A}/mapping",
        json={"rom_id": ROM_ID},
        headers=_auth(token),
    )
    assert TITLE_A in push_calls


# ── DELETE mapping ────────────────────────────────────────────────────────────


def test_delete_mapping_success(client, token, monkeypatch):
    monkeypatch.setattr(romm_meta, "fetch_and_cache", lambda rom_id, c, u: None)
    client.put(
        f"/api/v1/romm/titles/{TITLE_A}/mapping",
        json={"rom_id": ROM_ID},
        headers=_auth(token),
    )
    resp = client.delete(f"/api/v1/romm/titles/{TITLE_A}/mapping", headers=_auth(token))
    assert resp.status_code == 200
    assert resp.json()["ok"] is True

    resolve = client.get(f"/api/v1/romm/titles/{TITLE_A}", headers=_auth(token))
    assert resolve.json()["rom_id"] is None


def test_delete_mapping_idempotent(client, token):
    resp = client.delete(f"/api/v1/romm/titles/{TITLE_A}/mapping", headers=_auth(token))
    assert resp.status_code == 200


# ── Cache warm ────────────────────────────────────────────────────────────────


def test_cache_warm(client, token, monkeypatch):
    warmed = []
    monkeypatch.setattr(romm_meta, "ROMM_HOST", "http://romm.local")
    monkeypatch.setattr(romm_meta, "ROMM_API_KEY", "key")
    monkeypatch.setattr(romm_meta, "warm_cache", lambda conn, u: warmed.append(True))
    resp = client.post("/api/v1/romm/cache/warm", headers=_auth(token))
    assert resp.status_code == 202
    assert warmed


# ── Case normalization ────────────────────────────────────────────────────────


def test_title_id_case_normalization(client, conn, token, monkeypatch):
    monkeypatch.setattr(romm_meta, "fetch_and_cache", lambda rom_id, c, u: None)
    # PUT with lowercase
    resp = client.put(
        f"/api/v1/romm/titles/{TITLE_A_LOWER}/mapping",
        json={"rom_id": ROM_ID},
        headers=_auth(token),
    )
    assert resp.status_code == 200

    admin_uid = get_uid(conn, "admin")
    db.upsert_romm_game_cache(conn, admin_uid, ROM_ID, "Test Game", None)

    # GET with uppercase — must resolve the same mapping
    resp = client.get(f"/api/v1/romm/titles/{TITLE_A}", headers=_auth(token))
    assert resp.status_code == 200
    assert resp.json()["rom_id"] == ROM_ID
    assert resp.json()["romm_name"] == "Test Game"

    # DB stores uppercase canonical form
    assert db.get_romm_rom_id(conn, admin_uid, TITLE_A) == ROM_ID
    assert db.get_romm_rom_id(conn, admin_uid, TITLE_A_LOWER) == ROM_ID


# ── DB helper edge cases ──────────────────────────────────────────────────────


def test_upsert_romm_game_cache_truncates_long_name(conn):
    long_name = "A" * 600
    db.upsert_romm_game_cache(conn, "admin", 99, long_name, None)
    cached = db.get_romm_game_cache(conn, "admin", 99)
    assert len(cached["name"]) == 512


def test_upsert_romm_game_cache_rejects_long_icon_url(conn):
    long_url = "http://example.com/" + "x" * 2048
    db.upsert_romm_game_cache(conn, "admin", 99, "Name", long_url)
    cached = db.get_romm_game_cache(conn, "admin", 99)
    assert cached["icon_url"] is None


def test_labels_set_and_get(conn):
    db.set_label(conn, "game", TITLE_A, "My Custom Name")
    assert db.get_label(conn, "game", TITLE_A) == "My Custom Name"


def test_labels_delete(conn):
    db.set_label(conn, "game", TITLE_A, "My Custom Name")
    db.delete_label(conn, "game", TITLE_A)
    assert db.get_label(conn, "game", TITLE_A) is None


# ── Auto-match ────────────────────────────────────────────────────────────────


def _auto_setup(monkeypatch, tmp_path):
    monkeypatch.setattr(romm_meta, "ROMM_HOST", "http://romm.local")
    monkeypatch.setattr(romm_meta, "ROMM_API_KEY", "key")
    monkeypatch.setattr(romm_meta, "_db_path", tmp_path / "test.db")


def test_auto_match_maps_single_result(conn, tmp_path, monkeypatch):
    _auto_setup(monkeypatch, tmp_path)
    import titledb
    monkeypatch.setattr(titledb, "resolve_game_name", lambda tid: "Zelda Tears")
    monkeypatch.setattr(
        romm_meta, "search_roms",
        lambda q, limit=10: [{"id": 7, "name": "Zelda Tears", "icon_url": None}],
    )
    romm_meta.try_auto_match(TITLE_A, "admin")
    assert db.get_romm_rom_id(conn, "admin", TITLE_A) == 7
    assert db.get_romm_game_cache(conn, "admin", 7)["name"] == "Zelda Tears"


def test_auto_match_skips_ambiguous(conn, tmp_path, monkeypatch):
    _auto_setup(monkeypatch, tmp_path)
    import titledb
    monkeypatch.setattr(titledb, "resolve_game_name", lambda tid: "Mario")
    monkeypatch.setattr(
        romm_meta, "search_roms",
        lambda q, limit=10: [
            {"id": 1, "name": "Mario 1", "icon_url": None},
            {"id": 2, "name": "Mario 2", "icon_url": None},
        ],
    )
    romm_meta.try_auto_match(TITLE_A, "admin")
    assert db.get_romm_rom_id(conn, "admin", TITLE_A) is None


def test_auto_match_skips_no_name(conn, tmp_path, monkeypatch):
    _auto_setup(monkeypatch, tmp_path)
    import titledb
    monkeypatch.setattr(titledb, "resolve_game_name", lambda tid: None)
    romm_meta.try_auto_match(TITLE_A, "admin")
    assert db.get_romm_rom_id(conn, "admin", TITLE_A) is None


def test_auto_match_skips_already_mapped(conn, tmp_path, monkeypatch):
    _auto_setup(monkeypatch, tmp_path)
    db.upsert_romm_title_map(conn, "admin", TITLE_A, 99)
    called = []
    monkeypatch.setattr(romm_meta, "search_roms", lambda q, limit=10: called.append(q) or [])
    romm_meta.try_auto_match(TITLE_A, "admin")
    assert not called


def test_auto_match_skips_no_romm_host(conn, monkeypatch):
    monkeypatch.setattr(romm_meta, "ROMM_HOST", "")
    romm_meta.try_auto_match(TITLE_A, "admin")
    assert db.get_romm_rom_id(conn, "admin", TITLE_A) is None


def test_auto_match_inflight_guard(tmp_path, monkeypatch):
    _auto_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(romm_meta, "_in_flight", {TITLE_A})
    called = []
    import titledb
    monkeypatch.setattr(titledb, "resolve_game_name", lambda tid: called.append(tid) or "Game")
    romm_meta.try_auto_match_async(TITLE_A, "admin")
    assert not called


def test_auto_match_exception_swallowed(tmp_path, monkeypatch):
    _auto_setup(monkeypatch, tmp_path)

    def _boom(path):
        raise RuntimeError("db exploded")

    monkeypatch.setattr(db, "open_db", _boom)
    romm_meta.try_auto_match(TITLE_A, "admin")  # must not raise


def test_auto_match_async_fires(tmp_path, monkeypatch):
    monkeypatch.setattr(romm_meta, "_db_path", tmp_path / "test.db")
    fired = threading.Event()
    monkeypatch.setattr(romm_meta, "try_auto_match", lambda tid, u: fired.set())
    romm_meta.try_auto_match_async(TITLE_A, "admin")
    assert fired.wait(timeout=2)
    assert TITLE_A not in romm_meta._in_flight


# ── Auth required ─────────────────────────────────────────────────────────────


def test_romm_endpoints_require_auth(client):
    endpoints = [
        ("GET", "/api/v1/romm/search?q=test"),
        ("GET", "/api/v1/romm/titles"),
        ("GET", f"/api/v1/romm/titles/{TITLE_A}"),
    ]
    for method, path in endpoints:
        resp = client.request(method, path)
        assert resp.status_code == 401, f"{method} {path} expected 401, got {resp.status_code}"


# ── VSC sync controls ─────────────────────────────────────────────────────────


def test_sync_push_returns_202(client, token):
    resp = client.post("/api/v1/romm/sync/push", headers=_auth(token))
    assert resp.status_code == 202
    assert resp.json()["ok"] is True


def test_sync_pull_not_initialized_returns_503(client, token):
    # romm_api.init was called without staging/archive in the fixture
    resp = client.post("/api/v1/romm/sync/pull", headers=_auth(token))
    assert resp.status_code == 503


def test_sync_pull_returns_202(conn, monkeypatch, tmp_path):
    import romm_vsc
    import sync_api
    import sync_deliver_api
    import ui_api

    staging = tmp_path / "staging"
    archive = tmp_path / "archive"
    staging.mkdir()
    archive.mkdir()

    sync_api.init(conn, staging, archive)
    sync_deliver_api.init(conn, staging, archive)
    ui_api.init(conn, archive)
    romm_api.init(conn, staging, archive)

    pulled = []
    monkeypatch.setattr(romm_vsc, "pull", lambda s, a: pulled.append(True))

    c = TestClient(app)
    token = login_admin(c)
    resp = c.post("/api/v1/romm/sync/pull", headers=_auth(token))
    assert resp.status_code == 202
    assert resp.json()["ok"] is True


# ── romm_index._base_title_id ─────────────────────────────────────────────────


def test_base_title_id_from_fs_name():
    from romm_index import _base_title_id

    detail = {"fs_name": "Owlboy [0100E570094E8000][v0].xci", "files": []}
    assert _base_title_id(detail) == "0100E570094E8000"


def test_base_title_id_from_files_list():
    from romm_index import _base_title_id

    detail = {"fs_name": "", "files": [{"file_name": "Owlboy [0100E570094E8000][v0].xci"}]}
    assert _base_title_id(detail) == "0100E570094E8000"


def test_base_title_id_ignores_update_ids():
    from romm_index import _base_title_id

    # Update title IDs end in 800, not 000 — should be ignored
    detail = {"fs_name": "Owlboy [0100E570094E8800][v1].xci", "files": []}
    assert _base_title_id(detail) is None


def test_base_title_id_no_bracket_id():
    from romm_index import _base_title_id

    detail = {"fs_name": "Owlboy.xci", "files": []}
    assert _base_title_id(detail) is None


# ── fetch_current_user classification ─────────────────────────────────────────


def _make_http_error(code: int):
    import urllib.error
    import urllib.request
    return urllib.error.HTTPError(url="http://x", code=code, msg="err", hdrs=None, fp=None)  # type: ignore[arg-type]


def test_fetch_current_user_auth_failed_403(monkeypatch):
    monkeypatch.setattr(romm_meta, "_effective_host", lambda: "http://romm.local")
    monkeypatch.setattr(romm_meta, "_effective_key", lambda: "badkey")
    monkeypatch.setattr(romm_meta, "_auth_headers", lambda: {})

    def _fail(*a, **kw):
        raise _make_http_error(403)

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _fail)

    user, status, detail = romm_meta.fetch_current_user()
    assert user is None
    assert status == "auth_failed"
    assert "403" in detail


def test_fetch_current_user_network_error(monkeypatch):
    monkeypatch.setattr(romm_meta, "_effective_host", lambda: "http://romm.local")
    monkeypatch.setattr(romm_meta, "_effective_key", lambda: "key")
    monkeypatch.setattr(romm_meta, "_auth_headers", lambda: {})

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: (_ for _ in ()).throw(OSError("connection refused")))

    user, status, detail = romm_meta.fetch_current_user()
    assert user is None
    assert status == "network_error"


def test_fetch_current_user_success(monkeypatch):
    import io
    import json as _json
    monkeypatch.setattr(romm_meta, "_effective_host", lambda: "http://romm.local")
    monkeypatch.setattr(romm_meta, "_effective_key", lambda: "key")
    monkeypatch.setattr(romm_meta, "_auth_headers", lambda: {})

    class _FakeResp:
        status = 200
        def read(self): return _json.dumps({"id": 1, "username": "alice"}).encode()
        def __enter__(self): return self
        def __exit__(self, *a): pass

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: _FakeResp())

    user, status, detail = romm_meta.fetch_current_user()
    assert user == {"id": 1, "username": "alice"}
    assert status == "ok"
    assert detail == ""


def test_trigger_scan_fires_maybe_run_index(client, monkeypatch):
    """POST /scan must call both request_index_refresh and maybe_run_index."""
    import romm_index as _romm_index
    called = []
    monkeypatch.setattr(_romm_index, "request_index_refresh", lambda: called.append("refresh"))
    monkeypatch.setattr(_romm_index, "maybe_run_index", lambda: called.append("run"))
    token = login_admin(client)
    r = client.post("/api/v1/romm/scan", headers=_auth(token))
    assert r.status_code == 202
    assert called == ["refresh", "run"]


def test_put_mapping_remaps_rom_id_atomically(client, conn, monkeypatch):
    """Re-mapping the same rom_id to a different title_id replaces the old mapping.

    Regression: romm_title_map has UNIQUE(username,rom_id). Before the fix, upserting
    rom_id=X for title_B while title_A→rom_id=X already existed raised IntegrityError
    (silently dropped by INSERT OR REPLACE on the title_id key), leaving the old mapping
    intact and the new one never written."""
    monkeypatch.setattr(romm_meta, "fetch_and_cache", lambda *a, **kw: None)
    monkeypatch.setattr(romm_vsc, "push_head_async", lambda *a: None)

    token = login_admin(client)
    # Map TITLE_A → ROM_ID
    r = client.put(
        f"/api/v1/romm/titles/{TITLE_A}/mapping",
        json={"rom_id": ROM_ID},
        headers=_auth(token),
    )
    assert r.status_code == 200

    # Re-map same ROM_ID to TITLE_B — must succeed and move the mapping
    r = client.put(
        f"/api/v1/romm/titles/{TITLE_B}/mapping",
        json={"rom_id": ROM_ID},
        headers=_auth(token),
    )
    assert r.status_code == 200

    mappings = db.get_romm_title_map(conn, get_uid(conn, "admin"))
    mapped_titles = {m["title_id"] for m in mappings}
    assert TITLE_B.upper() in mapped_titles, "new title must be mapped"
    assert TITLE_A.upper() not in mapped_titles, "old title must be unmapped"


# ── Host normalization & RomM 5.5.x scoped auth/platform discovery ───────────


def test_normalize_host_strips_api_suffix_and_adds_scheme():
    assert romm_meta.normalize_host("") == ""
    assert romm_meta.normalize_host("  ") == ""
    assert romm_meta.normalize_host("192.168.0.164:8077/api") == "http://192.168.0.164:8077"
    assert romm_meta.normalize_host("http://192.168.0.164:8077/api/") == "http://192.168.0.164:8077"
    assert romm_meta.normalize_host("https://romm.example.com/API/") == "https://romm.example.com"
    assert romm_meta.normalize_host("https://example.com/romm/api") == "https://example.com/romm"
    assert romm_meta.normalize_host("https://romm.example.com/") == "https://romm.example.com"


def test_fetch_current_user_401_does_not_fall_through_to_404(monkeypatch):
    """401 on /api/users/me must return auth_failed immediately, not be masked as 404."""
    monkeypatch.setattr(romm_meta, "_effective_host", lambda: "http://romm.local")
    monkeypatch.setattr(romm_meta, "_effective_key", lambda: "badkey")
    monkeypatch.setattr(romm_meta, "_auth_headers", lambda: {})

    called_urls: list[str] = []

    def _urlopen(req, timeout=None):
        called_urls.append(req.full_url)
        if req.full_url.endswith("/api/users/me"):
            raise _make_http_error(401)
        raise _make_http_error(404)

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)

    user, status, detail = romm_meta.fetch_current_user()
    assert user is None
    assert status == "auth_failed"
    assert "401" in detail
    assert len(called_urls) == 1


def test_fetch_current_user_403_scoped_token_succeeds_when_roms_and_saves_allowed(monkeypatch):
    """RomM 5.x token missing me.read (403 on /api/users/me) still connects if roms.read + assets.read work."""
    monkeypatch.setattr(romm_meta, "_effective_host", lambda: "http://romm.local")
    monkeypatch.setattr(romm_meta, "_effective_key", lambda: "scoped")
    monkeypatch.setattr(romm_meta, "_auth_headers", lambda: {})

    class _OkResp:
        def __init__(self, body: bytes):
            self._body = body

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def _urlopen(req, timeout=None):
        if "/api/users/me" in req.full_url:
            raise _make_http_error(403)
        if "/api/roms?limit=1" in req.full_url:
            return _OkResp(b'{"items": []}')
        if "/api/platforms" in req.full_url:
            return _OkResp(b"[]")
        if "/api/saves?rom_id=0" in req.full_url:
            return _OkResp(b"[]")
        raise _make_http_error(404)

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)

    user, status, detail = romm_meta.fetch_current_user()
    assert status == "ok"
    assert detail == ""
    assert user is not None and user["username"]


def test_fetch_current_user_403_reports_missing_assets_scope(monkeypatch):
    """403 on /api/users/me + 200 on /api/roms + 403 on /api/saves -> auth_failed naming assets.read."""
    monkeypatch.setattr(romm_meta, "_effective_host", lambda: "http://romm.local")
    monkeypatch.setattr(romm_meta, "_effective_key", lambda: "scoped")
    monkeypatch.setattr(romm_meta, "_auth_headers", lambda: {})

    class _OkResp:
        def read(self):
            return b'{"items": []}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def _urlopen(req, timeout=None):
        if "/api/users/me" in req.full_url:
            raise _make_http_error(403)
        if "/api/roms?limit=1" in req.full_url:
            return _OkResp()
        if "/api/platforms" in req.full_url:
            return _OkResp()
        if "/api/saves?rom_id=0" in req.full_url:
            raise _make_http_error(403)
        raise _make_http_error(404)

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)

    user, status, detail = romm_meta.fetch_current_user()
    assert user is None
    assert status == "auth_failed"
    assert "assets.read" in detail


def test_get_switch_platform_ids_discovers_and_caches(monkeypatch):
    import json as _json
    import urllib.request

    romm_meta.clear_platform_cache()
    monkeypatch.setattr(romm_meta, "ROMM_HOST", "http://romm-plat.local")
    monkeypatch.setattr(romm_meta, "ROMM_API_KEY", "key")

    calls = []

    class _Resp:
        def read(self):
            return _json.dumps([
                {"id": 5, "slug": "gba", "name": "Game Boy Advance"},
                {"id": 42, "slug": "switch", "fs_slug": "Switch", "name": "Nintendo Switch"},
                {"id": 99, "slug": "switch-2", "fs_slug": "Switch2", "name": "Nintendo Switch 2"},
            ]).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: calls.append(req.full_url) or _Resp())

    assert romm_meta.get_switch_platform_ids() == [42]
    assert romm_meta.get_switch_platform_ids() == [42]  # cached
    assert len(calls) == 1
    romm_meta.clear_platform_cache("http://romm-plat.local")


def test_search_roms_uses_platform_ids_and_discovered_id(monkeypatch):
    import json as _json
    import urllib.request

    romm_meta.clear_platform_cache()
    monkeypatch.setattr(romm_meta, "ROMM_HOST", "http://romm-search.local")
    monkeypatch.setattr(romm_meta, "ROMM_API_KEY", "key")
    monkeypatch.setattr(romm_meta, "get_switch_platform_ids", lambda: [42])

    captured_urls: list[str] = []

    class _Resp:
        def read(self):
            return _json.dumps({"items": [{"id": 7, "name": "Zelda", "url_cover": "/c.jpg"}]}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=None: captured_urls.append(req.full_url) or _Resp(),
    )

    results = romm_meta.search_roms("Zelda", limit=5)
    assert len(results) == 1
    assert "platform_ids=42" in captured_urls[0]
    assert "platform_id=" not in captured_urls[0]
    assert "with_provider_metadata=false" in captured_urls[0]


def test_delete_romm_device_disables_romm_and_cancels_pending_outbounds(client, conn, token, tmp_path):
    """Removing RomM as a client via DELETE /devices/{id} must disable RomM,
    clear its catalog, and cancel pending outbounds so uploads stop immediately."""
    admin_uid = get_uid(conn, "admin")
    romm_dev = f"romm:{admin_uid}"
    db.set_user_config(conn, admin_uid, "romm_host", "http://romm.local")
    db.set_user_config(conn, admin_uid, "romm_api_key", "key")
    db.set_user_config(conn, admin_uid, "romm_enabled", "1")
    db.set_user_config(conn, admin_uid, "romm_source_id", romm_dev)
    db.upsert_virtual_device(conn, romm_dev, "RomM", "romm-vsc", client_type="romm", owner_user_id=admin_uid)
    db.upsert_romm_title_map(conn, admin_uid, TITLE_A, ROM_ID)
    db.sync_romm_catalog_to_device(conn, admin_uid, romm_dev)
    conn.execute(
        "INSERT INTO sync_transactions"
        " (transaction_id,title_id,source_device_id,direction,state,"
        "  snapshot_sequence,target_device_id,owner_user_id,created_at,updated_at)"
        " VALUES ('out-1',?,'switch-1','outbound','READY_FOR_RESTORE',1,?,?,datetime('now'),datetime('now'))",
        (TITLE_A, romm_dev, admin_uid),
    )
    conn.commit()

    resp = client.delete(f"/api/v1/ui/devices/{romm_dev}", headers=_auth(token))
    assert resp.status_code == 204
    assert db.get_user_config(conn, admin_uid, "romm_enabled") == "0"
    assert db.get_romm_users(conn) == []
    assert db.get_pending_outbound(conn, romm_dev) == []
    assert db.get_catalog_members(conn, TITLE_A, "switch-1") == []
    state = conn.execute(
        "SELECT state FROM sync_transactions WHERE transaction_id='out-1'"
    ).fetchone()["state"]
    assert state == "SUPERSEDED"


def test_put_romm_settings_normalizes_host_and_reenables_after_delete(client, conn, token, monkeypatch):
    """Updating credentials after RomM was deleted/disabled normalizes /api host and re-enables RomM."""
    admin_uid = get_uid(conn, "admin")
    romm_dev = f"romm:{admin_uid}"
    db.set_user_config(conn, admin_uid, "romm_enabled", "0")
    db.set_user_config(conn, admin_uid, "romm_source_id", romm_dev)
    db.upsert_virtual_device(conn, romm_dev, "RomM", "romm-vsc", client_type="romm", owner_user_id=admin_uid)
    db.soft_delete_device(conn, romm_dev)
    conn.commit()

    monkeypatch.setattr(romm_meta, "fetch_current_user", lambda: ({"id": 1, "username": "majima"}, "ok", ""))
    import romm_index as _ri
    monkeypatch.setattr(_ri, "maybe_run_index", lambda: None)

    resp = client.put(
        "/api/v1/ui/settings/romm",
        json={"host": "192.168.0.164:8077/api", "api_key": "rmm_valid"},
        headers=_auth(token),
    )
    assert resp.status_code == 200
    assert resp.json()["romm_connect_status"] == "ok"
    assert db.get_user_config(conn, admin_uid, "romm_host") == "http://192.168.0.164:8077"
    assert db.get_user_config(conn, admin_uid, "romm_enabled") == "1"
    dev = conn.execute("SELECT deleted_at FROM devices WHERE device_id=?", (romm_dev,)).fetchone()
    assert dev["deleted_at"] is None


def test_put_romm_settings_disable_cancels_pending_outbounds(client, conn, token):
    """Disabling RomM via settings cancels pending outbounds and removes its catalog."""
    admin_uid = get_uid(conn, "admin")
    romm_dev = f"romm:{admin_uid}"
    db.set_user_config(conn, admin_uid, "romm_enabled", "1")
    db.set_user_config(conn, admin_uid, "romm_source_id", romm_dev)
    db.upsert_virtual_device(conn, romm_dev, "RomM", "romm-vsc", client_type="romm", owner_user_id=admin_uid)
    db.upsert_romm_title_map(conn, admin_uid, TITLE_A, ROM_ID)
    db.sync_romm_catalog_to_device(conn, admin_uid, romm_dev)
    conn.execute(
        "INSERT INTO sync_transactions"
        " (transaction_id,title_id,source_device_id,direction,state,"
        "  snapshot_sequence,target_device_id,owner_user_id,created_at,updated_at)"
        " VALUES ('out-dis',?,'switch-1','outbound','READY_FOR_RESTORE',1,?,?,datetime('now'),datetime('now'))",
        (TITLE_A, romm_dev, admin_uid),
    )
    conn.commit()

    resp = client.put("/api/v1/ui/settings/romm", json={"enabled": False}, headers=_auth(token))
    assert resp.status_code == 200
    assert db.get_pending_outbound(conn, romm_dev) == []
    assert db.get_catalog_members(conn, TITLE_A, "switch-1") == []


def test_put_romm_settings_source_id_change_retires_old_device_and_outbounds(client, conn, token):
    """Changing source_id retires old RomM device, clears its catalog, and cancels its pending outbounds."""
    admin_uid = get_uid(conn, "admin")
    old_dev = f"romm:{admin_uid}"
    new_dev = "romm:custom-source"
    db.set_user_config(conn, admin_uid, "romm_enabled", "1")
    db.set_user_config(conn, admin_uid, "romm_source_id", old_dev)
    db.upsert_virtual_device(conn, old_dev, "RomM", "romm-vsc", client_type="romm", owner_user_id=admin_uid)
    db.upsert_romm_title_map(conn, admin_uid, TITLE_A, ROM_ID)
    db.sync_romm_catalog_to_device(conn, admin_uid, old_dev)
    conn.execute(
        "INSERT INTO sync_transactions"
        " (transaction_id,title_id,source_device_id,direction,state,"
        "  snapshot_sequence,target_device_id,owner_user_id,created_at,updated_at)"
        " VALUES ('out-old',?,'switch-1','outbound','READY_FOR_RESTORE',1,?,?,datetime('now'),datetime('now'))",
        (TITLE_A, old_dev, admin_uid),
    )
    conn.commit()

    resp = client.put("/api/v1/ui/settings/romm", json={"source_id": new_dev}, headers=_auth(token))
    assert resp.status_code == 200
    assert db.get_pending_outbound(conn, old_dev) == []
    old_row = conn.execute("SELECT deleted_at FROM devices WHERE device_id=?", (old_dev,)).fetchone()
    assert old_row["deleted_at"] is not None


def test_romm_meta_scope_probes_and_platform_discovery_edge_cases(monkeypatch):
    """Cover _probe_required_scopes, get_switch_platform_ids edge cases, and auth-gen TOCTOU."""
    import json as _json
    import urllib.error
    import urllib.request

    romm_meta.clear_platform_cache()
    romm_meta.clear_request_creds()
    monkeypatch.setattr(romm_meta, "ROMM_HOST", "")
    monkeypatch.setattr(romm_meta, "ROMM_API_KEY", "")
    assert romm_meta.get_switch_platform_ids() is None

    monkeypatch.setattr(romm_meta, "ROMM_HOST", "http://romm-edge.local")
    monkeypatch.setattr(romm_meta, "ROMM_API_KEY", "key")

    class _Resp:
        def __init__(self, body: bytes):
            self._b = body

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    # Malformed platform entry skipped, non-list returns None
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=None: _Resp(_json.dumps(["bad", {"id": "nope"}, {"id": 7, "slug": "switch"}]).encode()),
    )
    assert romm_meta.get_switch_platform_ids() == [7]
    romm_meta.clear_platform_cache("http://romm-edge.local")

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: _Resp(b'{"not":"list"}'))
    assert romm_meta.get_switch_platform_ids() is None

    # HTTP 401 re-raised only when raise_on_auth_error=True
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=None: (_ for _ in ()).throw(_make_http_error(401)),
    )
    assert romm_meta.get_switch_platform_ids(raise_on_auth_error=False) is None
    with pytest.raises(urllib.error.HTTPError):
        romm_meta.get_switch_platform_ids(raise_on_auth_error=True)

    # Generic exception returns None
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: (_ for _ in ()).throw(RuntimeError("boom")))
    assert romm_meta.get_switch_platform_ids() is None

    # _probe_required_scopes branches: 401, 500 bad_response, OSError network_error, generic Exception unknown
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: (_ for _ in ()).throw(_make_http_error(401)))
    assert romm_meta._probe_required_scopes()[0] == "auth_failed"

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: (_ for _ in ()).throw(_make_http_error(500)))
    assert romm_meta._probe_required_scopes() == ("bad_response", "HTTP 500")

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: (_ for _ in ()).throw(OSError("down")))
    assert romm_meta._probe_required_scopes()[0] == "network_error"

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: (_ for _ in ()).throw(ValueError("bad")))
    assert romm_meta._probe_required_scopes()[0] == "unknown"

    # 200 on /api/users/me + 403 on /api/platforms -> auth_failed naming platforms.read
    def _me_ok_plat_403(req, timeout=None):
        if "/api/users/me" in req.full_url:
            return _Resp(b'{"id":1,"username":"alice"}')
        if "/api/roms?limit=1" in req.full_url:
            return _Resp(b'{"items":[]}')
        if "/api/platforms" in req.full_url:
            raise _make_http_error(403)
        return _Resp(b"[]")

    monkeypatch.setattr(urllib.request, "urlopen", _me_ok_plat_403)
    user, status, detail = romm_meta.fetch_current_user()
    assert user is None and status == "auth_failed" and "platforms.read" in detail


def test_startup_reconciles_deleted_romm_devices_and_settings_reflects_disabled(client, conn, token, tmp_path):
    """Upgrading from v1.5.1 with a soft-deleted RomM device cleans outbounds/catalog and disables RomM."""
    import startup

    admin_uid = get_uid(conn, "admin")
    romm_dev = f"romm:{admin_uid}"
    db.set_user_config(conn, admin_uid, "romm_host", "http://romm.local")
    db.set_user_config(conn, admin_uid, "romm_api_key", "key")
    db.set_user_config(conn, admin_uid, "romm_enabled", "1")
    db.set_user_config(conn, admin_uid, "romm_source_id", romm_dev)
    db.upsert_virtual_device(conn, romm_dev, "RomM", "romm-vsc", client_type="romm", owner_user_id=admin_uid)
    db.upsert_romm_title_map(conn, admin_uid, TITLE_A, ROM_ID)
    db.sync_romm_catalog_to_device(conn, admin_uid, romm_dev)
    conn.execute(
        "INSERT INTO sync_transactions"
        " (transaction_id,title_id,source_device_id,direction,state,"
        "  snapshot_sequence,target_device_id,owner_user_id,created_at,updated_at)"
        " VALUES ('out-v151',?,'switch-1','outbound','FAILED',1,?,?,datetime('now'),datetime('now'))",
        (TITLE_A, romm_dev, admin_uid),
    )
    db.soft_delete_device(conn, romm_dev)
    conn.commit()

    # Even BEFORE startup runs, GET /settings/romm sees deleted_at and reports enabled=False
    r_before = client.get("/api/v1/ui/settings/romm", headers=_auth(token))
    assert r_before.status_code == 200
    assert r_before.json()["enabled"] is False

    startup._reconcile_deleted_romm_devices(conn)
    assert db.get_user_config(conn, admin_uid, "romm_enabled") == "0"
    state = conn.execute("SELECT state FROM sync_transactions WHERE transaction_id='out-v151'").fetchone()["state"]
    assert state == "SUPERSEDED"
    cat = conn.execute("SELECT COUNT(*) FROM device_installed_games WHERE device_id=?", (romm_dev,)).fetchone()[0]
    assert cat == 0


def test_put_romm_settings_auth_failed_disables_and_toggle_on_reverifies(client, conn, token, monkeypatch):
    """auth_failed on credential save disables RomM and cancels outbounds;
    toggling enabled=True after runtime auth_failed re-verifies credentials."""
    admin_uid = get_uid(conn, "admin")
    romm_dev = f"romm:{admin_uid}"
    db.set_user_config(conn, admin_uid, "romm_host", "http://romm.local")
    db.set_user_config(conn, admin_uid, "romm_api_key", "old-key")
    db.set_user_config(conn, admin_uid, "romm_enabled", "1")
    db.set_user_config(conn, admin_uid, "romm_source_id", romm_dev)
    db.upsert_virtual_device(conn, romm_dev, "RomM", "romm-vsc", client_type="romm", owner_user_id=admin_uid)
    conn.execute(
        "INSERT INTO sync_transactions"
        " (transaction_id,title_id,source_device_id,direction,state,"
        "  snapshot_sequence,target_device_id,owner_user_id,created_at,updated_at)"
        " VALUES ('out-auth',?,'switch-1','outbound','READY_FOR_RESTORE',1,?,?,datetime('now'),datetime('now'))",
        (TITLE_A, romm_dev, admin_uid),
    )
    conn.commit()

    # 1. Updating to bad api_key -> auth_failed -> disables RomM & supersedes pending outbound
    monkeypatch.setattr(romm_meta, "fetch_current_user", lambda: (None, "auth_failed", "HTTP 401"))
    r = client.put("/api/v1/ui/settings/romm", json={"api_key": "bad-key"}, headers=_auth(token))
    assert r.status_code == 200
    assert r.json()["romm_connect_status"] == "auth_failed"
    assert db.get_user_config(conn, admin_uid, "romm_enabled") == "0"
    assert db.get_pending_outbound(conn, romm_dev) == []

    # 2. Toggling enabled=True while status is auth_failed re-verifies; still bad -> stays disabled
    r2 = client.put("/api/v1/ui/settings/romm", json={"enabled": True}, headers=_auth(token))
    assert r2.status_code == 200
    assert r2.json()["romm_connect_status"] == "auth_failed"
    assert db.get_user_config(conn, admin_uid, "romm_enabled") == "0"

    # 3. Once RomM key works again, toggling enabled=True re-verifies and succeeds
    monkeypatch.setattr(romm_meta, "fetch_current_user", lambda: ({"id": 1, "username": "alice"}, "ok", ""))
    import romm_index as _ri
    monkeypatch.setattr(_ri, "maybe_run_index", lambda: None)
    r3 = client.put("/api/v1/ui/settings/romm", json={"enabled": True}, headers=_auth(token))
    assert r3.status_code == 200
    assert r3.json()["romm_connect_status"] == "ok"
    assert db.get_user_config(conn, admin_uid, "romm_enabled") == "1"

    # 4. Changing source_id while enabled syncs catalog onto new device immediately
    db.upsert_romm_title_map(conn, admin_uid, TITLE_A, ROM_ID)
    conn.commit()
    r4 = client.put("/api/v1/ui/settings/romm", json={"source_id": "romm:renamed"}, headers=_auth(token))
    assert r4.status_code == 200
    cnt = conn.execute("SELECT COUNT(*) FROM device_installed_games WHERE device_id='romm:renamed'").fetchone()[0]
    assert cnt == 1

    # 5. Deleting a RETIRED RomM device must NOT disable the active RomM device
    r5 = client.delete(f"/api/v1/ui/devices/{romm_dev}", headers=_auth(token))
    assert r5.status_code == 204
    assert db.get_user_config(conn, admin_uid, "romm_enabled") == "1"


def test_romm_api_clears_request_creds_after_put_mapping_and_cache_warm(client, conn, token, monkeypatch):
    """Thread-local RomM creds must never leak across FastAPI requests."""
    admin_uid = get_uid(conn, "admin")
    db.set_user_config(conn, admin_uid, "romm_host", "http://user-a.local")
    db.set_user_config(conn, admin_uid, "romm_api_key", "secret-a")
    conn.commit()

    monkeypatch.setattr(romm_meta, "fetch_and_cache", lambda *a, **kw: None)
    monkeypatch.setattr(romm_meta, "warm_cache", lambda *a, **kw: None)
    monkeypatch.setattr(romm_vsc, "push_head_async", lambda *a: None)

    r1 = client.put(f"/api/v1/romm/titles/{TITLE_A}/mapping", json={"rom_id": ROM_ID}, headers=_auth(token))
    assert r1.status_code == 200
    assert getattr(romm_meta._request_local, "api_key", None) is None

    r2 = client.post("/api/v1/romm/cache/warm", headers=_auth(token))
    assert r2.status_code == 202
    assert getattr(romm_meta._request_local, "api_key", None) is None


def test_search_roms_returns_empty_on_confirmed_zero_switch_platforms(monkeypatch):
    """search_roms returns [] immediately when get_switch_platform_ids() == [] (no fallback to 21)."""
    import urllib.request

    monkeypatch.setattr(romm_meta, "ROMM_HOST", "http://romm-nosw.local")
    monkeypatch.setattr(romm_meta, "ROMM_API_KEY", "key")
    monkeypatch.setattr(romm_meta, "get_switch_platform_ids", lambda: [])
    called = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: called.append(1))
    assert romm_meta.search_roms("Zelda") == []
    assert not called


def test_put_romm_settings_enable_clears_backoff_and_verifies_before_spawning_index(
    client, conn, token, monkeypatch
):
    """PUT /settings/romm {enabled: true} must clear auth backoff and verify credentials
    BEFORE setting romm_enabled='1', un-deleting device, or calling maybe_run_index."""
    import romm_index as _ri

    admin_uid = get_uid(conn, "admin")
    romm_dev = f"romm:{admin_uid}"
    db.set_user_config(conn, admin_uid, "romm_host", "http://romm.local")
    db.set_user_config(conn, admin_uid, "romm_api_key", "key")
    db.set_user_config(conn, admin_uid, "romm_enabled", "0")
    db.set_user_config(conn, admin_uid, "romm_source_id", romm_dev)
    db.upsert_virtual_device(conn, romm_dev, "RomM", "romm-vsc", client_type="romm", owner_user_id=admin_uid)
    db.soft_delete_device(conn, romm_dev)
    romm_meta.record_auth_failure(conn, admin_uid, "HTTP 401")
    conn.commit()

    index_calls = []
    monkeypatch.setattr(_ri, "maybe_run_index", lambda: index_calls.append(romm_meta.is_auth_backed_off(admin_uid)))

    # 1. Network error on enable -> must NOT enable device or spawn index
    monkeypatch.setattr(romm_meta, "fetch_current_user", lambda: (None, "network_error", "timeout"))
    r1 = client.put("/api/v1/ui/settings/romm", json={"enabled": True}, headers=_auth(token))
    assert r1.status_code == 200
    assert r1.json()["romm_connect_status"] == "network_error"
    assert db.get_user_config(conn, admin_uid, "romm_enabled") == "0"
    assert not index_calls

    # 2. Valid creds on retry -> clears backoff FIRST, verifies, enables, then runs index
    romm_meta.record_auth_failure(conn, admin_uid, "HTTP 401")
    conn.commit()
    monkeypatch.setattr(romm_meta, "fetch_current_user", lambda: ({"id": 1, "username": "alice"}, "ok", ""))
    r2 = client.put("/api/v1/ui/settings/romm", json={"enabled": True}, headers=_auth(token))
    assert r2.status_code == 200
    assert r2.json()["romm_connect_status"] == "ok"
    assert db.get_user_config(conn, admin_uid, "romm_enabled") == "1"
    assert index_calls == [False]  # backoff was already cleared before maybe_run_index ran!

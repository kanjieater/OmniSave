"""RomM Virtual Sync Client — bidirectional save exchange between OmniSave and RomM.

Architecture invariants
-----------------------
* Switches never know RomM exists. All data flows through OmniSave's transaction
  pipeline; RomM is a transport endpoint, not a sync authority.
* OmniSave NEVER uses RomM's /api/sync/negotiate protocol — that would delegate
  conflict authority to RomM. Only the save CRUD API is used:
      POST /api/saves, GET /api/saves?rom_id=, GET /api/saves/{id}/content

Loop-prevention invariant
-------------------------
Every successful RomM upload MUST atomically write BOTH:
    romm_save_sync(direction='outbound', transaction_id=txn)
    romm_save_sync(direction='inbound',  transaction_id=NULL)   ← loop guard
in a single commit before calling complete_outbound().
Without the inbound record the pull cycle will re-import the same save,
creating the OmniSave → RomM → OmniSave → … loop.
"""

import io
import logging
import lzma
import pathlib
import re
import struct
import threading
import time
import zipfile
import zlib

import database as db
import romm_meta
import titledb

log = logging.getLogger(__name__)

_MIN_SYNTH_SAVE_SIZE = 4 * 1024 * 1024  # 4 MiB floor for synthesized Switch save_data_size
_MAX_HORIZON_SAVE_SIZE = (
    4 * 1024 * 1024 * 1024
)  # 4 GiB upper sanity bound for Switch save_data_size
_HORIZON_SIZE_ALIGN = 0x4000  # 16 KiB Horizon OS save alignment
_SAVE_SIZE_ALIGN = 1024 * 1024  # 1 MiB alignment for synthesized sizes
_MAX_ZIP_PATH_LEN = 767  # Horizon OS FS_MAX_PATH - 2
_MAX_ZIP32_ENTRIES = 65535
_MAX_ZIP32_SIZE = 0xFFFFFFFF


def _is_safe_archive_path(name: str) -> bool:
    if not name or len(name.encode("utf-8")) > _MAX_ZIP_PATH_LEN:
        return False
    if "\x00" in name or "\\" in name or name.startswith("/") or name.endswith("/"):
        return False
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    return True


def _is_sane_horizon_save_size(sz: int, min_bytes: int) -> bool:
    return (
        sz >= max(min_bytes, _HORIZON_SIZE_ALIGN)
        and sz <= _MAX_HORIZON_SAVE_SIZE
        and sz % _HORIZON_SIZE_ALIGN == 0
    )


def _is_switch_compliant_layout(
    raw_bytes: bytes, file_entries: list[tuple[zipfile.ZipInfo, str]]
) -> bool:
    """Verify raw_bytes matches OmniSaveSwitch's exact non-ZIP64, sorted, LFH==CDH, exact-EOCD layout."""
    n = len(raw_bytes)
    if n < 30 or n >= _MAX_ZIP32_SIZE:
        return False
    if not raw_bytes.startswith(b"PK\x03\x04") or raw_bytes[-30:-26] != b"PK\x05\x06":
        return False
    names = [rel.encode("utf-8") for _, rel in file_entries]
    if names != sorted(names):
        return False
    off = 0
    for info, rel in file_entries:
        if off != info.header_offset or off + 30 > n:
            return False
        if raw_bytes[off : off + 4] != b"PK\x03\x04":
            return False
        lf_flags, lf_method = struct.unpack_from("<HH", raw_bytes, off + 6)
        lf_crc, lf_csz, lf_usz, lf_nlen, lf_xlen = struct.unpack_from("<IIIHH", raw_bytes, off + 14)
        if (
            lf_flags != info.flag_bits
            or lf_method != 0
            or lf_crc != info.CRC
            or lf_csz != info.file_size
            or lf_usz != info.file_size
        ):
            return False
        name_bytes = rel.encode("utf-8")
        if lf_nlen != len(name_bytes) or raw_bytes[off + 30 : off + 30 + lf_nlen] != name_bytes:
            return False
        off += 30 + lf_nlen + lf_xlen + lf_usz
    cd_start = off
    eocd_off = n - 30
    disk_num, cd_disk, disk_ents, total_ents, cd_sz, cd_off, cmt_len = struct.unpack_from(
        "<HHHHIIH", raw_bytes, eocd_off + 4
    )
    return (
        disk_num == 0
        and cd_disk == 0
        and disk_ents == len(file_entries)
        and total_ents == len(file_entries)
        and cd_off == cd_start
        and cd_sz == eocd_off - cd_start
        and cmt_len == 8
    )


def _normalize_zip_for_switch(raw_bytes: bytes) -> bytes | None:
    """Validate and normalize a RomM save ZIP into Switch-compatible ZIP_STORED format.

    OmniSaveSwitch strictly requires:
      - Uncompressed entries (ZIP_STORED, method 0), no encryption, no data descriptors, no ZIP64.
      - Safe, unique relative file paths sorted by UTF-8 bytes (matches pack_save/zip_fingerprint).
      - At least one regular file entry.
      - A sane 8-byte little-endian save_data_size EOCD comment for first-time save creation.

    Returns raw_bytes untouched when already compliant (preserving SHA-256 dedup),
    re-packed bytes when conversion is needed, or None if the archive is invalid/unsupported.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zin:
            infos = zin.infolist()
            file_entries: list[tuple[zipfile.ZipInfo, str]] = []
            seen_paths: set[str] = set()
            needs_repack = False
            total_uncompressed = 0

            for info in infos:
                if info.flag_bits & 0x0001:  # encrypted
                    return None
                if info.is_dir():
                    needs_repack = True
                    continue
                rel = info.filename
                while rel.startswith("./"):
                    rel = rel[2:]
                    needs_repack = True
                if not _is_safe_archive_path(rel) or rel in seen_paths:
                    return None
                seen_paths.add(rel)
                if info.file_size >= _MAX_ZIP32_SIZE:
                    return None
                if info.compress_type != zipfile.ZIP_STORED or (info.flag_bits & ~0x0800):
                    needs_repack = True
                total_uncompressed += info.file_size
                file_entries.append((info, rel))

            if (
                not file_entries
                or len(file_entries) > _MAX_ZIP32_ENTRIES
                or total_uncompressed >= _MAX_ZIP32_SIZE
            ):
                return None

            comment = zin.comment
            has_valid_comment = len(comment) == 8 and _is_sane_horizon_save_size(
                struct.unpack("<Q", comment)[0], total_uncompressed
            )
            if not has_valid_comment:
                needs_repack = True
                est = max(
                    _MIN_SYNTH_SAVE_SIZE,
                    ((total_uncompressed * 2 + _SAVE_SIZE_ALIGN - 1) // _SAVE_SIZE_ALIGN)
                    * _SAVE_SIZE_ALIGN,
                )
                if est > _MAX_HORIZON_SAVE_SIZE:
                    return None
                comment = struct.pack("<Q", est)

            if not needs_repack and _is_switch_compliant_layout(raw_bytes, file_entries):
                # Verify CRCs even on fast-path so corrupted ZIPs never become HEAD.
                for info, _ in file_entries:
                    zin.read(info)
                return raw_bytes

            file_entries.sort(key=lambda pair: pair[1].encode("utf-8"))
            out = io.BytesIO()
            with zipfile.ZipFile(
                out, "w", compression=zipfile.ZIP_STORED, allowZip64=False
            ) as zout:
                for info, rel in file_entries:
                    zout.writestr(rel, zin.read(info))
                zout.comment = comment
            repacked = out.getvalue()
            return repacked if len(repacked) < _MAX_ZIP32_SIZE else None
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        lzma.LZMAError,
        struct.error,
        EOFError,
        RuntimeError,
        OSError,
        ValueError,
    ):
        return None


# ── Device ID ─────────────────────────────────────────────────────────────────


def get_user_romm_device_id(conn, user_id: str) -> str:
    """Return the stable virtual device_id for this user's RomM VSC."""
    return db.get_user_config(conn, user_id, "romm_source_id") or f"romm:{user_id}"


# ── Per-user credential loader ─────────────────────────────────────────────────


def _load_user_creds(conn, user_id: str) -> bool:
    """Set thread-local RomM creds for user_id. Returns False if not configured/enabled/active."""
    if db.get_user_config(conn, user_id, "romm_enabled") == "0":
        return False
    device_id = get_user_romm_device_id(conn, user_id)
    dev_row = conn.execute(
        "SELECT deleted_at FROM devices WHERE device_id=?", (device_id,)
    ).fetchone()
    if dev_row and dev_row["deleted_at"] is not None:
        return False
    host = db.get_user_config(conn, user_id, "romm_host") or ""
    key = db.get_user_config(conn, user_id, "romm_api_key") or ""
    if not host or not key:
        return False
    romm_meta.set_request_creds(host, key)
    return True


# ── Push (OmniSave → RomM) ────────────────────────────────────────────────────

_UNSAFE_FILENAME_RE = re.compile(r'[/\\:*?"<>|\x00-\x1f]')


def _romm_filename(title_id: str, conn, user_id: str = "", rom_id: int | None = None) -> str:
    if rom_id is not None and user_id:
        cached = db.get_romm_game_cache(conn, user_id, rom_id)
        if not (cached and cached.get("name")):
            meta = romm_meta.fetch_rom_metadata(rom_id)
            if meta and meta.get("name"):
                db.upsert_romm_game_cache(conn, user_id, rom_id, meta["name"], meta.get("icon_url"))
                cached = {"name": meta["name"]}
        if cached and cached.get("name"):
            safe = _UNSAFE_FILENAME_RE.sub("", cached["name"]).strip()[:120]
            if safe:
                return f"{safe}.zip"
    # No RomM mapping — use official titledb name only, never the user's display label
    name = titledb.resolve_game_name(title_id)
    if not name:
        return "omnisave-latest.zip"
    safe = _UNSAFE_FILENAME_RE.sub("", name).strip()[:120]
    return f"{safe}.zip" if safe else "omnisave-latest.zip"


def stamp_device_head(conn, *, title_id: str, user_id: str, snapshot_sequence: int) -> None:
    """Stamp device_title_head for this user's RomM VSC device.

    Required after every successful RomM delivery. Monotonic — never regresses.
    """
    db.upsert_device_title_head(
        conn, title_id, get_user_romm_device_id(conn, user_id), snapshot_sequence
    )


def record_romm_delivery(
    conn, *, user_id: str, rom_id: int, romm_save_id: int, transaction_id: "str | None"
) -> None:
    """Write romm_save_sync outbound record + inbound loop guard.

    Required after every successful RomM delivery. Idempotent — INSERT OR IGNORE.
    transaction_id is the inbound txn for push() path, outbound txn for worker path.
    """
    db.record_romm_sync(conn, user_id, rom_id, romm_save_id, "outbound", transaction_id)
    db.record_romm_sync(conn, user_id, rom_id, romm_save_id, "inbound", None)


def push(title_id: str, transaction_id: str, archive_path: str, user_id: str) -> None:
    """Upload save.zip for title_id to the given user's RomM. Best-effort; never raises."""
    if not romm_meta._db_path:
        return
    try:
        conn = db.open_db(romm_meta._db_path)
        try:
            if not _load_user_creds(conn, user_id):
                return
            rom_id = db.get_romm_rom_id(conn, user_id, title_id)
            if rom_id is None:
                return
            existing = conn.execute(
                "SELECT 1 FROM romm_save_sync WHERE user_id=? AND direction='outbound' AND transaction_id=?",
                (user_id, transaction_id),
            ).fetchone()
            if existing:
                return
            device_id = db.get_user_config(conn, user_id, "romm_device_id") or ""
            filename = _romm_filename(title_id, conn, user_id, rom_id)
            result, _ = romm_meta.upload_save(
                rom_id, pathlib.Path(archive_path), device_id, filename=filename
            )
            if result is None:
                return
            romm_save_id = result["id"]
            seq_row = conn.execute(
                "SELECT snapshot_sequence FROM sync_transactions WHERE transaction_id=?",
                (transaction_id,),
            ).fetchone()
            stamp_device_head(
                conn,
                title_id=title_id,
                user_id=user_id,
                snapshot_sequence=seq_row["snapshot_sequence"],
            )
            record_romm_delivery(
                conn,
                user_id=user_id,
                rom_id=rom_id,
                romm_save_id=romm_save_id,
                transaction_id=transaction_id,
            )
            conn.commit()
            log.info(
                "romm_vsc: pushed title=%s txn=%s → romm_save_id=%d user=%s",
                title_id,
                transaction_id[:8],
                romm_save_id,
                user_id,
            )
        finally:
            conn.close()
    except Exception as exc:
        log.warning("romm_vsc: push error title=%s user=%s: %s", title_id, user_id, exc)


def push_async(title_id: str, transaction_id: str, archive_path: str, user_id: str) -> None:
    threading.Thread(
        target=push,
        args=(title_id, transaction_id, archive_path, user_id),
        daemon=True,
        name=f"romm-push-{transaction_id[:8]}",
    ).start()


# ── Pull (RomM → OmniSave) ────────────────────────────────────────────────────


def _pull_for_user(staging_dir, archive_dir, user_id: str) -> None:
    """Ingest new RomM saves for a single user. Best-effort; never raises."""
    try:
        import processing

        conn = db.open_db(romm_meta._db_path)
        try:
            if not _load_user_creds(conn, user_id):
                return
            if romm_meta.is_auth_backed_off(user_id):
                return
            auth_gen = romm_meta.get_auth_generation(user_id)
            source_device_id = get_user_romm_device_id(conn, user_id)
            title_map = db.get_romm_title_map(conn, user_id)
            had_success = False
            for entry in title_map:
                title_id = entry["title_id"]
                rom_id = entry["rom_id"]
                romm_meta._request_local.last_list_saves_error_code = None
                romm_meta._request_local.last_list_saves_ok = True
                saves = romm_meta.list_all_saves_for_rom(rom_id)
                err_code = getattr(romm_meta._request_local, "last_list_saves_error_code", None)
                if err_code in (401, 403):
                    log.warning(
                        "romm_vsc: auth error (HTTP %d) while listing saves — aborting pull cycle user=%s",
                        err_code,
                        user_id,
                    )
                    romm_meta.record_auth_failure(
                        conn,
                        user_id,
                        f"HTTP {err_code} — check RomM API key",
                        expected_gen=auth_gen,
                    )
                    conn.commit()
                    return
                if not getattr(romm_meta._request_local, "last_list_saves_ok", True):
                    continue
                had_success = True
                if not entry["pull_initialized"]:
                    # First observation for this ROM: establish baseline.
                    # Mark all existing saves as already-seen without ingesting.
                    # Mirrors Switch behavior — existing saves don't retroactively sync.
                    baselined = 0
                    for save in saves:
                        if save.get("missing_from_fs"):
                            continue
                        ext = (save.get("file_extension") or "").lower()
                        fname = (save.get("file_name") or "").lower()
                        if ext != "zip" and not fname.endswith(".zip"):
                            continue
                        db.record_romm_sync(conn, user_id, rom_id, save["id"], "inbound", None)
                        baselined += 1
                    db.mark_romm_pull_initialized(conn, user_id, rom_id)
                    conn.commit()
                    log.info(
                        "romm_vsc: rom_id=%d baselined %d existing save(s) — future saves will sync, user=%s",
                        rom_id,
                        baselined,
                        user_id,
                    )
                    continue
                for save in saves:
                    save_id = save["id"]
                    if save.get("missing_from_fs"):
                        log.debug(
                            "romm_vsc: skip missing_from_fs save_id=%d title=%s", save_id, title_id
                        )
                        continue
                    ext = (save.get("file_extension") or "").lower()
                    fname = (save.get("file_name") or "").lower()
                    if ext != "zip" and not fname.endswith(".zip"):
                        log.debug("romm_vsc: skip non-zip save_id=%d title=%s", save_id, title_id)
                        continue
                    if db.has_romm_sync(conn, user_id, rom_id, save_id, "inbound"):
                        continue
                    # Skip if no real (non-romm, non-deleted) Switch owned by this user has this title.
                    # Without this guard, ingest fans out only to romm:user → push-back loop.
                    # Don't write a romm_save_sync record here — the check is re-evaluated
                    # each cycle so it unblocks automatically when a Switch installs the game.
                    has_real_device = conn.execute(
                        "SELECT 1 FROM device_installed_games dig"
                        " LEFT JOIN devices d ON d.device_id = dig.device_id"
                        " WHERE dig.title_id=? AND dig.device_id != ?"
                        " AND dig.device_id NOT LIKE 'romm:%'"
                        " AND (d.device_id IS NULL OR ("
                        "   d.deleted_at IS NULL"
                        "   AND (d.client_type IS NULL OR d.client_type != 'romm')"
                        "   AND (d.owner_user_id IS NULL OR d.owner_user_id = ?)"
                        " )) LIMIT 1",
                        (title_id, source_device_id, user_id),
                    ).fetchone()
                    if not has_real_device:
                        log.info(
                            "romm_vsc: skip inbound save_id=%d title=%s — no Switch installed, user=%s",
                            save_id,
                            title_id,
                            user_id,
                        )
                        continue
                    romm_meta._request_local.last_download_error_code = None
                    content = romm_meta.download_save_content(save_id)
                    dl_err = getattr(romm_meta._request_local, "last_download_error_code", None)
                    if dl_err in (401, 403):
                        log.warning(
                            "romm_vsc: auth error (HTTP %d) while downloading save_id=%d — aborting pull user=%s",
                            dl_err,
                            save_id,
                            user_id,
                        )
                        romm_meta.record_auth_failure(
                            conn,
                            user_id,
                            f"HTTP {dl_err} — check RomM API key",
                            expected_gen=auth_gen,
                        )
                        conn.commit()
                        return
                    if content is None:
                        continue
                    normalized = _normalize_zip_for_switch(content)
                    if normalized is None:
                        log.warning(
                            "romm_vsc: skip invalid/unsupported save ZIP save_id=%d title=%s",
                            save_id,
                            title_id,
                        )
                        continue
                    txn_id = processing.ingest_direct(
                        title_id,
                        source_device_id,
                        normalized,
                        staging_dir,
                        archive_dir,
                        conn,
                        owner_user_id=user_id,
                    )
                    if txn_id:
                        db.record_romm_sync(conn, user_id, rom_id, save_id, "inbound", txn_id)
                        db.log_event(
                            conn,
                            "ROMM_PULL_IMPORTED",
                            f"save_id={save_id} title={title_id} txn={txn_id[:8]}",
                            title_id=title_id,
                            transaction_id=txn_id,
                        )
                        log.info(
                            "romm_vsc: ingested save_id=%d title=%s → txn=%s user=%s",
                            save_id,
                            title_id,
                            txn_id[:8],
                            user_id,
                        )
                    time.sleep(0.1)
            if had_success:
                romm_meta.record_auth_success(conn, user_id, expected_gen=auth_gen)
                conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        log.warning("romm_vsc: pull error user=%s: %s", user_id, exc)


def pull(staging_dir, archive_dir) -> None:
    """Poll RomM for all enabled users and ingest new saves. Best-effort; never raises."""
    if not romm_meta._db_path:
        return
    try:
        conn = db.open_db(romm_meta._db_path)
        try:
            users = db.get_romm_users(conn)
        finally:
            conn.close()
        for user in users:
            _pull_for_user(staging_dir, archive_dir, user["user_id"])
    except Exception as exc:
        log.warning("romm_vsc: pull error: %s", exc)


def push_head(title_id: str, user_id: str) -> None:
    """Push current HEAD READY_FOR_RESTORE snapshot for title_id to one user's RomM."""
    if not romm_meta._db_path:
        return
    try:
        conn = db.open_db(romm_meta._db_path)
        try:
            row = conn.execute(
                "SELECT transaction_id, snapshot_path FROM sync_transactions"
                " WHERE title_id=? AND direction='inbound' AND state='READY_FOR_RESTORE'"
                " AND has_conflict=0 ORDER BY snapshot_sequence DESC LIMIT 1",
                (title_id.upper(),),
            ).fetchone()
        finally:
            conn.close()
        if not row or not row["snapshot_path"]:
            return
        push(title_id, row["transaction_id"], row["snapshot_path"], user_id)
    except Exception as exc:
        log.warning("romm_vsc: push_head error title=%s user=%s: %s", title_id, user_id, exc)


def _push_head_all_users(title_id: str) -> None:
    try:
        conn = db.open_db(romm_meta._db_path)
        try:
            users = db.get_romm_users(conn)
        finally:
            conn.close()
        for user in users:
            push_head(title_id, user["user_id"])
    except Exception as exc:
        log.warning("romm_vsc: push_head_all_users error title=%s: %s", title_id, exc)


def push_head_async(title_id: str) -> None:
    """Fire-and-forget: push HEAD snapshot for title_id to all enabled users' RomM."""
    if not romm_meta._db_path:
        return
    threading.Thread(
        target=_push_head_all_users,
        args=(title_id,),
        daemon=True,
        name=f"romm-push-head-{title_id[:8]}",
    ).start()


def start_pull_loop(staging_dir, archive_dir, interval_sec: int = 900) -> None:
    """Start a daemon thread that pulls from all users' RomM every interval_sec seconds."""

    def _loop():
        while True:
            try:
                pull(staging_dir, archive_dir)
            except Exception:
                log.exception("romm_vsc: pull loop iteration failed")
            time.sleep(interval_sec)

    threading.Thread(target=_loop, daemon=True, name="romm-vsc-pull").start()

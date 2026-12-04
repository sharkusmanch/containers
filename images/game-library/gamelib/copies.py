"""Storage for one copy, shared by imported and manually recorded entries."""
import json
import sqlite3

from .mapping import Copy

FORMATS = ("digital", "disc", "disc-to-digital", "cartridge", "rom", "unknown")
STATUSES = ("owned", "subscription", "no_longer_have", "unconfirmed")


def copy_id(source_id: str, key: str, format_: str) -> str:
    return f"{source_id}/{key}#{format_}"


def store_copy(conn: sqlite3.Connection, source_id: str, key: str, copy: Copy) -> str:
    cid = copy_id(source_id, key, copy.format)
    conn.execute(
        "INSERT INTO copy (copy_id, source_id, source_key, format, status, status_detail, storefront, "
        "platforms, platform_families, platform_basis, evidence, acquired_at, gone_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL) ON CONFLICT(copy_id) DO UPDATE SET "
        "status=excluded.status, status_detail=excluded.status_detail, storefront=excluded.storefront, "
        "platforms=excluded.platforms, platform_families=excluded.platform_families, "
        "platform_basis=excluded.platform_basis, evidence=excluded.evidence, "
        "acquired_at=excluded.acquired_at, gone_at=NULL",
        (cid, source_id, key, copy.format, copy.status, copy.status_detail or "", copy.storefront or "",
         json.dumps(list(copy.platforms)), json.dumps(list(copy.platform_families)),
         copy.platform_basis, copy.evidence, copy.acquired_at))
    return cid
